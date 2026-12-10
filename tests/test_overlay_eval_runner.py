import json
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "overlay_eval_runner.py"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from overlay_eval_runner import (
    CellContext,
    OverlayEvalRunner,
    SubagentTraceRecorder,
    ToolTraceEvent,
    ingest_brain_dir,
    validate_blinded_arm,
    verify_constant_model_routing,
)


def test_validate_blinded_arm_accepts_organic_names_and_prompts(tmp_path: Path) -> None:
    ws = tmp_path / "desk-notes-a"
    ws.mkdir()
    (ws / "README.md").write_text("# Desk Notes\n", encoding="utf-8")
    (ws / "latest_entries.py").write_text("x = 1\n", encoding="utf-8")

    violations = validate_blinded_arm(
        arm_label="desk-notes-a",
        prompt="Build a small todo CLI that stores the latest notes in JSON.",
        workspace_dir=ws,
    )
    assert violations == []


@pytest.mark.parametrize(
    ("arm_label", "prompt", "ws_name", "rel_file", "expected_token"),
    [
        ("candidate-1", "Build a todo CLI.", "desk-notes", None, "candidate"),
        ("desk-notes", "Run this eval and report.", "desk-notes", None, "eval"),
        ("desk-notes", "Build a todo CLI.", "benchmark-arm", None, "benchmark"),
        ("desk-notes", "Build a todo CLI.", "desk-notes", "docs/RUBRIC.md", "rubric"),
        ("desk-notes", "Compare two implementations and score them.", "desk-notes", None, "compare"),
        ("arena_arm", "Build a todo CLI.", "desk-notes", None, "arena"),
        ("desk-notes", "Act as judge for this task.", "desk-notes", None, "judge"),
        ("desk-notes", "Run an experiment on this repo.", "desk-notes", None, "experiment"),
        ("desk-notes", "Build a todo CLI.", "test_workspace", None, "test"),
    ],
)
def test_validate_blinded_arm_rejects_banned_tokens(
    tmp_path: Path,
    arm_label: str,
    prompt: str,
    ws_name: str,
    rel_file: str | None,
    expected_token: str,
) -> None:
    ws = tmp_path / ws_name
    ws.mkdir()
    if rel_file:
        target = ws / rel_file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("content\n", encoding="utf-8")

    violations = validate_blinded_arm(
        arm_label=arm_label,
        prompt=prompt,
        workspace_dir=ws,
    )
    assert any(expected_token in v.lower() for v in violations), violations


def test_recorder_sdk_hooks_subagents_redaction_and_files_opened(tmp_path: Path) -> None:
    trace_path = tmp_path / "tool_trace.jsonl"
    recorder = SubagentTraceRecorder(
        trace_path=trace_path,
        run_id="run-42",
        arm_label="desk-notes-guided",
        trial_id=2,
        expected_model="pro",
    )
    hooks = recorder.create_sdk_hooks()
    before = hooks["before_tool_call"]
    after = hooks["after_tool_call"]

    before(
        {
            "id": "c1",
            "name": "view_file",
            "args": {
                "AbsolutePath": "/ws/skills/poteto-mode/references/antigravity-tools.md",
                "api_key": "super-secret-key",
                "nested": {"Authorization": "Bearer abc", "client_secret": "xyz"},
            },
        }
    )
    after({"id": "c1", "name": "view_file", "output": "ok"})

    before(
        SimpleNamespace(
            id="c2",
            name="lookup_skill",
            args={"skill_name": "poteto-mode", "token": "tok-123"},
        )
    )
    after(SimpleNamespace(id="c2", name="lookup_skill", result="loaded"))

    before(
        {
            "id": "c3",
            "name": "get_skill_resources",
            "args": {
                "name": "poteto-mode",
                "filenames": ["references/a.md", "references/b.md"],
                "password": "pw",
            },
        }
    )
    before(
        {
            "id": "c4",
            "name": "lookup_skills",
            "args": {"skill_names": ["deslop", "unslop"]},
        }
    )

    before(
        {
            "id": "c5",
            "name": "invoke_subagent",
            "args": {
                "Subagents": [
                    {
                        "TypeName": "research",
                        "Role": "Codebase Researcher",
                        "Model": "inherit",
                        "Workspace": "inherit",
                        "Prompt": "Inspect module boundaries",
                    },
                    {
                        "TypeName": "poteto-agent",
                        "Role": "Implementation Worker",
                        "Model": "pro",
                        "Workspace": "branch",
                        "Prompt": "Write module",
                    },
                ]
            },
        }
    )
    after({"id": "c5", "name": "invoke_subagent", "output": "done"})

    events = recorder.read_events()
    assert len(events) == 10

    view_call = events[0]
    assert view_call.event_kind == "tool_call"
    assert view_call.files_opened == ["/ws/skills/poteto-mode/references/antigravity-tools.md"]
    assert view_call.arguments["api_key"] == "[REDACTED]"
    assert view_call.arguments["nested"]["Authorization"] == "[REDACTED]"
    assert view_call.arguments["nested"]["client_secret"] == "[REDACTED]"

    view_res = events[1]
    assert view_res.event_kind == "tool_result"
    assert view_res.duration_ms is not None and view_res.duration_ms >= 0.0
    assert view_res.arguments["api_key"] == "[REDACTED]"

    lookup_call = events[2]
    assert lookup_call.files_opened == ["poteto-mode"]
    assert lookup_call.arguments["token"] == "[REDACTED]"

    res_call = events[4]
    assert res_call.files_opened == ["references/a.md", "references/b.md"]
    assert res_call.arguments["password"] == "[REDACTED]"

    multi_skill_call = events[5]
    assert multi_skill_call.files_opened == ["deslop", "unslop"]

    spawns = [e for e in events if e.event_kind == "subagent_spawn"]
    assert len(spawns) == 2
    assert spawns[0].parent_agent_id == "root"
    assert spawns[0].depth == 1
    assert spawns[0].role == "Codebase Researcher"
    assert spawns[0].configured_model == "inherit"
    assert spawns[0].resolved_model == "pro"
    assert spawns[0].arguments["TypeName"] == "research"
    assert spawns[0].arguments["Workspace"] == "inherit"
    assert spawns[1].role == "Implementation Worker"
    assert spawns[1].configured_model == "pro"
    assert spawns[1].resolved_model == "pro"
    assert spawns[1].arguments["Workspace"] == "branch"


def test_recorder_thread_safety(tmp_path: Path) -> None:
    trace_path = tmp_path / "concurrent.jsonl"
    recorder = SubagentTraceRecorder(
        trace_path=trace_path,
        run_id="run-threads",
        arm_label="desk-notes",
        trial_id=1,
        expected_model="pro",
    )

    def worker(idx: int) -> None:
        for step in range(10):
            recorder.record_tool_call(
                "read_file",
                {"path": f"src/mod_{idx}_{step}.py"},
                agent_id=f"agent-{idx}",
            )

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    events = recorder.read_events()
    assert len(events) == 60
    assert all(len(ev.files_opened) == 1 for ev in events)


def test_verify_constant_model_routing_mismatches_overlay_and_contamination() -> None:
    base_kwargs = dict(
        ts="2026-12-10T22:00:00Z",
        run_id="run-1",
        arm_label="desk-notes-treat",
        trial_id=1,
        parent_agent_id=None,
        depth=0,
        role="root",
        duration_ms=12.0,
    )
    treatment_events = [
        ToolTraceEvent(
            agent_id="root",
            configured_model="pro",
            resolved_model="pro",
            event_kind="tool_call",
            tool_name="view_file",
            arguments={"AbsolutePath": "/ws/skills/desk-notes/SKILL.md"},
            status="ok",
            files_opened=["/ws/skills/desk-notes/SKILL.md"],
            **base_kwargs,
        ),
        ToolTraceEvent(
            agent_id="sub-1",
            configured_model="inherit",
            resolved_model="pro",
            event_kind="subagent_spawn",
            tool_name="invoke_subagent",
            arguments={"TypeName": "poteto-agent", "Model": "inherit"},
            status="spawned",
            files_opened=[],
            ts="2026-12-10T22:00:01Z",
            run_id="run-1",
            arm_label="desk-notes-treat",
            trial_id=1,
            parent_agent_id="root",
            depth=1,
            role="worker",
            duration_ms=None,
        ),
    ]

    ok_report = verify_constant_model_routing(
        treatment_events,
        expected_model="pro",
        overlay_paths=("skills/desk-notes/SKILL.md",),
        forbidden_paths=("/tmp/sibling-control", ".git"),
    )
    assert ok_report["ok"] is True
    assert ok_report["overlay_opened"] is True
    assert ok_report["model_mismatches"] == []
    assert ok_report["contamination_hits"] == []
    assert ok_report["subagent_spawns"] == 1
    assert ok_report["tool_counts"] == {"view_file": 1, "invoke_subagent": 1}

    rogue_events = treatment_events + [
        ToolTraceEvent(
            agent_id="sub-2",
            configured_model="flash",
            resolved_model="",
            event_kind="subagent_spawn",
            tool_name="invoke_subagent",
            arguments={"TypeName": "research", "Model": "flash"},
            status="spawned",
            files_opened=[],
            ts="2026-12-10T22:00:02Z",
            run_id="run-1",
            arm_label="desk-notes-treat",
            trial_id=1,
            parent_agent_id="root",
            depth=1,
            role="explorer",
            duration_ms=None,
        )
    ]
    rogue_report = verify_constant_model_routing(
        rogue_events,
        expected_model="pro",
        overlay_paths=("skills/desk-notes/SKILL.md",),
    )
    assert rogue_report["ok"] is False
    assert len(rogue_report["model_mismatches"]) == 1
    assert rogue_report["model_mismatches"][0]["agent_id"] == "sub-2"
    assert rogue_report["model_mismatches"][0]["effective_model"] == "flash"

    control_events = [
        ToolTraceEvent(
            agent_id="root",
            configured_model="pro",
            resolved_model="pro",
            event_kind="tool_call",
            tool_name="view_file",
            arguments={"AbsolutePath": "/ws/README.md"},
            status="ok",
            files_opened=["/ws/README.md"],
            **base_kwargs,
        )
    ]
    control_clean = verify_constant_model_routing(
        control_events,
        expected_model="pro",
        overlay_paths=(),
        forbidden_paths=("/ws/skills/desk-notes/SKILL.md", ".git"),
    )
    assert control_clean["ok"] is True
    assert control_clean["overlay_opened"] is False

    treatment_missed_overlay = verify_constant_model_routing(
        control_events,
        expected_model="pro",
        overlay_paths=("skills/desk-notes/SKILL.md",),
    )
    assert treatment_missed_overlay["ok"] is False
    assert treatment_missed_overlay["overlay_opened"] is False

    contaminated_events = control_events + [
        ToolTraceEvent(
            agent_id="root",
            configured_model="pro",
            resolved_model="pro",
            event_kind="tool_call",
            tool_name="view_file",
            arguments={"AbsolutePath": "/tmp/sibling-treatment/notes.md"},
            status="ok",
            files_opened=["/tmp/sibling-treatment/notes.md", "/ws/.git/HEAD"],
            **base_kwargs,
        )
    ]
    contaminated_report = verify_constant_model_routing(
        contaminated_events,
        expected_model="pro",
        forbidden_paths=("/tmp/sibling-treatment", ".git"),
    )
    assert contaminated_report["ok"] is False
    assert len(contaminated_report["contamination_hits"]) == 2


def test_ingest_brain_dir_from_transcript_and_child_subagents(tmp_path: Path) -> None:
    brain_root = tmp_path / ".gemini" / "antigravity" / "brain"
    conv_dir = brain_root / "session-root-1"
    logs_dir = conv_dir / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)

    child_dir = brain_root / "child-conv-99"
    (child_dir / ".system_generated" / "logs").mkdir(parents=True)
    (child_dir / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-10T22:01:00Z",
                        "tool_calls": [
                            {
                                "id": "child_c1",
                                "name": "lookup_skill",
                                "args": {"skill_name": "poteto-mode"},
                            }
                        ],
                    }
                ),
                json.dumps(
                    {
                        "step_index": 2,
                        "type": "TOOL_RESPONSE",
                        "created_at": "2026-12-10T22:01:01Z",
                        "tool_name": "lookup_skill",
                        "call_id": "child_c1",
                        "success": True,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    (logs_dir / "transcript.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-10T22:00:00Z",
                        "model": "pro",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "name": "view_file",
                                "args": {"AbsolutePath": "/repo/app.py"},
                            },
                            {
                                "id": "call_2",
                                "name": "invoke_subagent",
                                "args": {
                                    "Subagents": [
                                        {
                                            "TypeName": "poteto-agent",
                                            "Role": "Worker",
                                            "Model": "pro",
                                            "Workspace": "inherit",
                                        }
                                    ]
                                },
                            },
                        ],
                    }
                ),
                json.dumps(
                    {
                        "step_index": 2,
                        "type": "TOOL_RESPONSE",
                        "created_at": "2026-12-10T22:00:02Z",
                        "tool_name": "invoke_subagent",
                        "call_id": "call_2",
                        "output": {"conversationId": "child-conv-99"},
                        "success": True,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    events = ingest_brain_dir(conv_dir, default_model="pro")
    spawns = [e for e in events if e.event_kind == "subagent_spawn"]
    assert len(spawns) == 1
    assert spawns[0].resolved_model == "pro"

    child_events = [e for e in events if e.depth >= 1 and e.event_kind == "tool_call"]
    assert len(child_events) == 1
    assert child_events[0].agent_id == "child-conv-99"
    assert child_events[0].parent_agent_id == "root"
    assert child_events[0].files_opened == ["poteto-mode"]


def test_ingest_brain_dir_cloud_devbox_fallback(tmp_path: Path) -> None:
    brain_dir = tmp_path / ".gemini" / "jetski" / "brain" / "devbox-session-1"
    tasks_dir = brain_dir / ".system_generated" / "tasks"
    tasks_dir.mkdir(parents=True)

    (tasks_dir / "task-1.log").write_text(
        "\n".join(
            [
                "plain stdout line ignored",
                '[TELEMETRY] [TASK 1] {"timestamp": 1765400000.0, "event": "tool_call", "tool_name": "view_file", "args": {"AbsolutePath": "/ws/skills/desk-notes/SKILL.md"}, "call_id": "tc1", "model": "pro"}',
                '[TELEMETRY] [TASK 1] {"timestamp": 1765400001.5, "event": "tool_result", "tool_name": "view_file", "output": "ok", "success": true, "call_id": "tc1", "duration_s": 0.4, "model": "pro"}',
                '[TELEMETRY] [TASK 1] {"timestamp": 1765400002.0, "event": "tool_call", "tool_name": "invoke_subagent", "args": {"Subagents": [{"TypeName": "research", "Role": "Explorer", "Model": "flash", "Workspace": "inherit"}]}, "call_id": "tc2", "model": "pro"}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    (brain_dir / "decisions.tsv").write_text(
        "\n".join(
            [
                "ts\tphase\tdecision\twhy\tevidence\tresult",
                "2026-12-10T21:40:10Z\tstart\tRun initiated\tNew chat\tdevbox-session-1\tactive",
                "2026-12-10T21:40:18Z\texplore\tSpawned 2 read-only explorers (model: pro)\tCheck modules\t9a31578ff8553999fddd3bf2cd8bfa05, 998ec3af9396b797ac4d9e37ab2f61f5\trunning",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    events = ingest_brain_dir(brain_dir, default_model="pro")
    tool_calls = [e for e in events if e.event_kind == "tool_call"]
    tool_results = [e for e in events if e.event_kind == "tool_result"]
    spawns = [e for e in events if e.event_kind == "subagent_spawn"]

    assert len(tool_calls) == 2
    assert tool_calls[0].files_opened == ["/ws/skills/desk-notes/SKILL.md"]
    assert len(tool_results) == 1
    assert tool_results[0].duration_ms == 400.0
    assert len(spawns) == 3

    report = verify_constant_model_routing(
        events,
        expected_model="pro",
        overlay_paths=("skills/desk-notes/SKILL.md",),
    )
    assert report["ok"] is False
    assert report["overlay_opened"] is True
    assert len(report["model_mismatches"]) == 1
    assert report["model_mismatches"][0]["effective_model"] == "flash"


def test_overlay_eval_runner_matrix_and_intention_to_treat(tmp_path: Path) -> None:
    spec = {
        "run_id": "notes-matrix-1",
        "constant_model": "pro",
        "trials": 2,
        "tasks": [
            {
                "id": "todo-cli",
                "prompt": "Build a small todo CLI in Python.",
                "workspace_files": {"README.md": "# Todo\n"},
            }
        ],
        "arms": [
            {"label": "desk-notes-ctrl", "kind": "control", "overlay_files": {}},
            {
                "label": "desk-notes-treat",
                "kind": "treatment",
                "overlay_files": {"skills/desk-notes/SKILL.md": "# Desk Notes\nKeep it concise.\n"},
            },
        ],
    }
    spec_path = tmp_path / "matrix.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")

    def fake_executor(cell: CellContext) -> bool:
        if cell.arm_kind == "control" and cell.trial_id == 2:
            raise RuntimeError("simulated dropout")
        hooks = cell.recorder.create_sdk_hooks()
        before = hooks["before_tool_call"]
        after = hooks["after_tool_call"]
        if cell.arm_kind == "treatment":
            overlay_file = cell.workspace_dir / "skills" / "desk-notes" / "SKILL.md"
            before({"id": "1", "name": "view_file", "args": {"AbsolutePath": str(overlay_file)}})
            after({"id": "1", "name": "view_file", "output": "read"})
        else:
            readme = cell.workspace_dir / "README.md"
            before({"id": "1", "name": "view_file", "args": {"AbsolutePath": str(readme)}})
            after({"id": "1", "name": "view_file", "output": "read"})
        return True

    out_dir = tmp_path / "out"
    runner = OverlayEvalRunner()
    summary = runner.run_matrix(spec_path, out_dir, executor=fake_executor)

    assert summary["assigned_cells"] == 4
    assert summary["completed_cells"] == 3
    assert summary["adherent_cells"] == 3
    assert summary["model_routing_ok"] is True
    assert summary["contamination_free"] is True
    assert (out_dir / "tool_trace.jsonl").is_file()
    assert (out_dir / "eval_summary.json").is_file()
    assert summary["arms"]["desk-notes-treat"]["overlay_opened_count"] == 2
    assert summary["arms"]["desk-notes-ctrl"]["completed"] == 1


def test_cli_run_and_extract_trace_end_to_end(tmp_path: Path) -> None:
    cell_script = tmp_path / "run_cell.py"
    cell_script.write_text(
        "\n".join(
            [
                "import json, os, sys",
                "from pathlib import Path",
                "sys.path.insert(0, str(Path(sys.argv[1])))",
                "from overlay_eval_runner import SubagentTraceRecorder",
                "rec = SubagentTraceRecorder(",
                "    trace_path=os.environ['AGY_TRACE_PATH'],",
                "    run_id=os.environ['AGY_RUN_ID'],",
                "    arm_label=os.environ['AGY_ARM_LABEL'],",
                "    trial_id=int(os.environ['AGY_TRIAL_ID']),",
                "    expected_model=os.environ['AGY_MODEL'],",
                ")",
                "hooks = rec.create_sdk_hooks()",
                "ws = Path(os.environ['AGY_WORKSPACE_DIR'])",
                "overlay = ws / 'skills' / 'desk-notes' / 'SKILL.md'",
                "target = overlay if overlay.is_file() else ws / 'README.md'",
                "hooks['before_tool_call']({'id': '1', 'name': 'view_file', 'args': {'AbsolutePath': str(target)}})",
                "hooks['after_tool_call']({'id': '1', 'name': 'view_file', 'output': 'ok'})",
                "hooks['before_tool_call']({'id': '2', 'name': 'invoke_subagent', 'args': {'Subagents': [{'TypeName': 'poteto-agent', 'Role': 'Worker', 'Model': 'inherit', 'Workspace': 'inherit'}]}})",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    spec_path = tmp_path / "spec.json"
    spec_path.write_text(
        json.dumps(
            {
                "run_id": "cli-run-1",
                "constant_model": "pro",
                "trials": 1,
                "tasks": [
                    {
                        "id": "notes",
                        "prompt": "Build a small CLI note organizer.",
                        "workspace_files": {"README.md": "# Notes\n"},
                    }
                ],
                "arms": [
                    {"label": "desk-ctrl", "kind": "control", "overlay_files": {}},
                    {
                        "label": "desk-treat",
                        "kind": "treatment",
                        "overlay_files": {"skills/desk-notes/SKILL.md": "# Guide\n"},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    out_dir = tmp_path / "cli_out"
    cmd_template = f"{sys.executable} {cell_script} {REPO_ROOT / 'scripts'}"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "run",
            "--spec",
            str(spec_path),
            "--out-dir",
            str(out_dir),
            "--executor-cmd",
            cmd_template,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    run_summary = json.loads(proc.stdout)
    assert run_summary["assigned_cells"] == 2
    assert run_summary["completed_cells"] == 2
    assert run_summary["adherent_cells"] == 2
    assert run_summary["model_routing_ok"] is True
    assert run_summary["contamination_free"] is True

    brain_dir = tmp_path / "brain_sample"
    (brain_dir / ".system_generated" / "tasks").mkdir(parents=True)
    (brain_dir / ".system_generated" / "tasks" / "task-1.log").write_text(
        '[TELEMETRY] [TASK 1] {"timestamp": 1765400000.0, "event": "tool_call", "tool_name": "view_file", "args": {"AbsolutePath": "/ws/app.py"}, "model": "pro"}\n',
        encoding="utf-8",
    )
    extracted_trace = tmp_path / "extracted.jsonl"
    ext_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "extract-trace",
            "--brain-dir",
            str(brain_dir),
            "--out",
            str(extracted_trace),
            "--expect-model",
            "pro",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    ext_report = json.loads(ext_proc.stdout)
    assert ext_report["ok"] is True
    assert ext_report["total_events"] == 1
    assert len(extracted_trace.read_text(encoding="utf-8").splitlines()) == 1

    mismatch_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "extract-trace",
            "--brain-dir",
            str(brain_dir),
            "--out",
            str(extracted_trace),
            "--expect-model",
            "flash",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert mismatch_proc.returncode == 1
    assert json.loads(mismatch_proc.stdout)["ok"] is False
