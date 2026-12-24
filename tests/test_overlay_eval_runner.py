import importlib.util
import json
import subprocess
import sys
import threading
import types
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


def test_sdk_hooks_overlapping_same_tool_pairing(tmp_path: Path) -> None:
    recorder = SubagentTraceRecorder(
        trace_path=tmp_path / "overlap.jsonl",
        run_id="run-overlap",
        arm_label="arm-a",
        trial_id=1,
        expected_model="pro",
    )
    hooks = recorder.create_sdk_hooks()
    before = hooks["before_tool_call"]
    after = hooks["after_tool_call"]

    before(
        {
            "id": "c1",
            "name": "view_file",
            "agent_id": "a1",
            "resolved_model": "pro",
            "args": {"AbsolutePath": "/ws/one.py"},
        }
    )
    before(
        {
            "id": "c2",
            "name": "view_file",
            "agent_id": "a2",
            "resolved_model": "flash",
            "args": {"AbsolutePath": "/ws/two.py"},
        }
    )
    res_c2 = after({"id": "c2", "name": "view_file", "output": "ok2"})
    res_c1 = after({"id": "c1", "name": "view_file", "output": "ok1"})

    assert res_c2.agent_id == "a2"
    assert res_c2.resolved_model == "flash"
    assert res_c2.files_opened == ["/ws/two.py"]
    assert res_c2.arguments == {"AbsolutePath": "/ws/two.py"}
    assert res_c1.agent_id == "a1"
    assert res_c1.resolved_model == "pro"
    assert res_c1.files_opened == ["/ws/one.py"]

    tc1 = SimpleNamespace(name="read_file", agent_id="obj-1", args={"path": "/ws/first.py"})
    tc2 = SimpleNamespace(name="read_file", agent_id="obj-2", args={"path": "/ws/second.py"})
    before(tc1)
    before(tc2)
    res_tc2 = after(SimpleNamespace(call=tc2, output="ok2"))
    res_tc1 = after(tc1, result="ok1")

    assert res_tc2.agent_id == "obj-2"
    assert res_tc2.files_opened == ["/ws/second.py"]
    assert res_tc1.agent_id == "obj-1"
    assert res_tc1.files_opened == ["/ws/first.py"]

    before("view_file", agent_id="worker-1", args={"AbsolutePath": "/ws/w1.py"})
    before("view_file", agent_id="worker-2", args={"AbsolutePath": "/ws/w2.py"})
    res_w2 = after("view_file", agent_id="worker-2")
    res_w1 = after("view_file", agent_id="worker-1")
    assert res_w2.agent_id == "worker-2"
    assert res_w2.files_opened == ["/ws/w2.py"]
    assert res_w1.agent_id == "worker-1"
    assert res_w1.files_opened == ["/ws/w1.py"]

    before(
        {
            "id": "still-open",
            "name": "view_file",
            "agent_id": "a-open",
            "args": {"AbsolutePath": "/ws/open.py"},
        }
    )
    res_unknown = after({"id": "unknown-id", "name": "view_file", "output": "late"})
    res_open = after({"id": "still-open", "name": "view_file", "output": "done"})
    assert res_unknown.files_opened == []
    assert res_open.agent_id == "a-open"
    assert res_open.files_opened == ["/ws/open.py"]


def test_verify_constant_model_routing_relative_and_dotdot_contamination(tmp_path: Path) -> None:
    cells_dir = tmp_path / "cells"
    ws_ctrl = cells_dir / "ctrl"
    ws_sibling = cells_dir / "sibling-treat"
    ws_ctrl.mkdir(parents=True)
    ws_sibling.mkdir(parents=True)

    def _ev(opened: list[str]) -> ToolTraceEvent:
        return ToolTraceEvent(
            ts="2026-12-10T22:00:00Z",
            run_id="run-1",
            arm_label="ctrl",
            trial_id=1,
            agent_id="root",
            parent_agent_id=None,
            depth=0,
            role="root",
            configured_model="pro",
            resolved_model="pro",
            event_kind="tool_call",
            tool_name="view_file",
            arguments={"AbsolutePath": opened[0]},
            status="ok",
            duration_ms=1.0,
            files_opened=opened,
        )

    rel_escape = verify_constant_model_routing(
        [_ev(["../sibling-treat/skills/notes/SKILL.md"])],
        expected_model="pro",
        forbidden_paths=(str(ws_sibling), ".git"),
        workspace_dir=ws_ctrl,
    )
    assert rel_escape["ok"] is False
    assert len(rel_escape["contamination_hits"]) == 1

    abs_dotdot = verify_constant_model_routing(
        [_ev([f"{ws_ctrl}/../sibling-treat/notes.md"])],
        expected_model="pro",
        forbidden_paths=(str(ws_sibling),),
        workspace_dir=ws_ctrl,
    )
    assert abs_dotdot["ok"] is False
    assert len(abs_dotdot["contamination_hits"]) == 1

    git_dotdot = verify_constant_model_routing(
        [_ev(["./sub/../.git/HEAD"])],
        expected_model="pro",
        forbidden_paths=(".git",),
        workspace_dir=ws_ctrl,
    )
    assert git_dotdot["ok"] is False
    assert len(git_dotdot["contamination_hits"]) == 1

    prefix_neighbor = verify_constant_model_routing(
        [_ev([str(cells_dir / "sibling-treat-other" / "README.md")])],
        expected_model="pro",
        forbidden_paths=(str(ws_sibling), ".git"),
        workspace_dir=ws_ctrl,
    )
    assert prefix_neighbor["ok"] is True
    assert prefix_neighbor["contamination_hits"] == []

    standalone_rel = verify_constant_model_routing(
        [_ev(["../sibling-treat/a.py"])],
        expected_model="pro",
        forbidden_paths=("../sibling-treat",),
    )
    assert standalone_rel["ok"] is False
    assert len(standalone_rel["contamination_hits"]) == 1

    standalone_escaped_back = verify_constant_model_routing(
        [_ev(["/ws/skills/../README.md"])],
        expected_model="pro",
        forbidden_paths=("/ws/skills",),
    )
    assert standalone_escaped_back["ok"] is True
    assert standalone_escaped_back["contamination_hits"] == []


def test_verify_constant_model_routing_rejects_ambiguous_or_outside_overlay(tmp_path: Path) -> None:
    ws = tmp_path / "cell-ws"
    other_ws = tmp_path / "other-ws"
    ws.mkdir()
    other_ws.mkdir()

    def _ev(opened: str) -> list[ToolTraceEvent]:
        return [
            ToolTraceEvent(
                ts="2026-12-10T22:00:00Z",
                run_id="run-1",
                arm_label="treat",
                trial_id=1,
                agent_id="root",
                parent_agent_id=None,
                depth=0,
                role="root",
                configured_model="pro",
                resolved_model="pro",
                event_kind="tool_call",
                tool_name="view_file",
                arguments={"AbsolutePath": opened},
                status="ok",
                duration_ms=1.0,
                files_opened=[opened],
            )
        ]

    for bad_path in (
        "SKILL.md",
        "~/.gemini/skills/desk-notes/SKILL.md",
        str(other_ws / "skills" / "desk-notes" / "SKILL.md"),
        str(ws / "vendor" / "skills" / "desk-notes" / "SKILL.md"),
    ):
        report = verify_constant_model_routing(
            _ev(bad_path),
            expected_model="pro",
            overlay_paths=("skills/desk-notes/SKILL.md",),
            workspace_dir=ws,
        )
        assert report["overlay_opened"] is False, bad_path
        assert report["ok"] is False, bad_path

    for good_path in (
        "skills/desk-notes/SKILL.md",
        "./skills/sub/../desk-notes/SKILL.md",
        str(ws / "skills" / "desk-notes" / "SKILL.md"),
    ):
        report = verify_constant_model_routing(
            _ev(good_path),
            expected_model="pro",
            overlay_paths=("skills/desk-notes/SKILL.md",),
            workspace_dir=ws,
        )
        assert report["overlay_opened"] is True, good_path
        assert report["ok"] is True, good_path

    for bad_standalone in ("SKILL.md", "my_skills/desk-notes/SKILL.md"):
        report = verify_constant_model_routing(
            _ev(bad_standalone),
            expected_model="pro",
            overlay_paths=("skills/desk-notes/SKILL.md",),
        )
        assert report["overlay_opened"] is False, bad_standalone
        assert report["ok"] is False, bad_standalone


def test_subprocess_telemetry_missing_or_wrong_model_fails_closed(tmp_path: Path) -> None:
    empty_report = verify_constant_model_routing([], expected_model="pro")
    assert empty_report["ok"] is False
    assert empty_report["model_mismatches"][0]["effective_model"].startswith("unverified:")

    unverified_spawn = ToolTraceEvent(
        ts="2026-12-10T22:00:00Z",
        run_id="run-1",
        arm_label="arm-a",
        trial_id=1,
        agent_id="sub-1",
        parent_agent_id="root",
        depth=1,
        role="worker",
        configured_model="",
        resolved_model="",
        event_kind="subagent_spawn",
        tool_name="invoke_subagent",
        arguments={},
        status="spawned",
        duration_ms=None,
        files_opened=[],
    )
    spawn_report = verify_constant_model_routing([unverified_spawn], expected_model="pro")
    assert spawn_report["ok"] is False
    assert spawn_report["model_mismatches"][0]["effective_model"] == "unverified:subagent_spawn"

    missing_model_script = tmp_path / "emit_no_model.py"
    missing_model_script.write_text(
        "\n".join(
            [
                "import json",
                "print('[TELEMETRY] ' + json.dumps({'event': 'tool_call', 'tool_name': 'view_file', 'args': {'AbsolutePath': 'README.md'}}))",
                "print('[TELEMETRY] ' + json.dumps({'event': 'tool_result', 'tool_name': 'view_file', 'success': True}))",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    spec_base = {
        "run_id": "telemetry-fail-closed",
        "constant_model": "pro",
        "trials": 1,
        "tasks": [{"id": "t1", "prompt": "Check readme.", "workspace_files": {"README.md": "# Hi\n"}}],
        "arms": [{"label": "ctrl", "kind": "control", "overlay_files": {}}],
    }

    runner = OverlayEvalRunner()
    summary_missing = runner.run_matrix(
        spec_base,
        tmp_path / "out_missing",
        executor_cmd=f"{sys.executable} {missing_model_script}",
    )
    assert summary_missing["model_routing_ok"] is False
    assert summary_missing["adherent_cells"] == 0
    cell_verif = summary_missing["cells"][0]["verification"]
    assert cell_verif["ok"] is False
    assert any(m["effective_model"].startswith("unverified:") for m in cell_verif["model_mismatches"])

    wrong_model_script = tmp_path / "emit_wrong_model.py"
    wrong_model_script.write_text(
        "\n".join(
            [
                "import json",
                "print('[TELEMETRY] ' + json.dumps({'event': 'tool_call', 'tool_name': 'view_file', 'args': {'AbsolutePath': 'README.md'}, 'model': 'flash'}))",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    summary_wrong = runner.run_matrix(
        spec_base,
        tmp_path / "out_wrong",
        executor_cmd=f"{sys.executable} {wrong_model_script}",
    )
    assert summary_wrong["model_routing_ok"] is False
    assert summary_wrong["adherent_cells"] == 0
    assert summary_wrong["cells"][0]["verification"]["model_mismatches"][0]["effective_model"] == "flash"


def test_ingest_brain_dir_tsv_model_hint_ignores_prose(tmp_path: Path) -> None:
    brain_dir = tmp_path / "brain-tsv-prose"
    brain_dir.mkdir()
    (brain_dir / "decisions.tsv").write_text(
        "\n".join(
            [
                "ts\tphase\tdecision\twhy\tevidence\tresult",
                "2026-12-10T21:40:10Z\texplore\tSpawned researcher\tmodel: problem statement check\tagent-a1\tok",
                "2026-12-10T21:40:12Z\texplore\tSpawned researcher (provide context)\tCheck files\tagent-a2\tok",
                "2026-12-10T21:40:14Z\tdelegate\tDelegated to process queue\tHandle backlog\tagent-a3\tok",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    events = ingest_brain_dir(brain_dir, default_model="flash")
    assert len(events) == 3
    assert all(ev.resolved_model == "flash" for ev in events)
    report = verify_constant_model_routing(events, expected_model="flash")
    assert report["ok"] is True

    explicit_dir = tmp_path / "brain-tsv-explicit"
    explicit_dir.mkdir()
    (explicit_dir / "decisions.tsv").write_text(
        "\n".join(
            [
                "ts\tphase\tdecision\twhy\tevidence\tresult",
                "2026-12-10T21:41:00Z\texplore\tSpawned reviewer (gemini-4-carbon-high to flash)\tCheck diff\tagent-b1\tok",
                "2026-12-10T21:41:02Z\texplore\tSpawned worker (model: 'flash_lite')\tQuick check\tagent-b2\tok",
                "2026-12-10T21:41:04Z\texplore\tSpawned helper (inherit)\tUse default\tagent-b3\tok",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    explicit_events = ingest_brain_dir(explicit_dir, default_model="pro")
    assert [ev.resolved_model for ev in explicit_events] == ["flash", "flash_lite", "pro"]


def test_ingest_and_cli_extract_trace_fail_on_missing_non_dir_or_empty_brain_dir(tmp_path: Path) -> None:
    missing_dir = tmp_path / "does-not-exist"
    with pytest.raises(FileNotFoundError):
        ingest_brain_dir(missing_dir)

    not_a_dir = tmp_path / "not_a_dir.txt"
    not_a_dir.write_text("hello\n", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        ingest_brain_dir(not_a_dir)

    out_trace = tmp_path / "out.jsonl"
    missing_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "extract-trace",
            "--brain-dir",
            str(missing_dir),
            "--out",
            str(out_trace),
            "--expect-model",
            "pro",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_proc.returncode == 2
    assert missing_proc.stderr.strip() != ""
    assert not out_trace.exists()

    file_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "extract-trace",
            "--brain-dir",
            str(not_a_dir),
            "--out",
            str(out_trace),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert file_proc.returncode == 2
    assert file_proc.stderr.strip() != ""

    empty_dir = tmp_path / "empty_brain"
    empty_dir.mkdir()
    empty_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "extract-trace",
            "--brain-dir",
            str(empty_dir),
            "--out",
            str(out_trace),
            "--expect-model",
            "pro",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert empty_proc.returncode == 1
    assert json.loads(empty_proc.stdout)["ok"] is False


def test_runner_matrix_catches_dotdot_contamination_and_bare_overlay_suffix(tmp_path: Path) -> None:
    spec = {
        "run_id": "matrix-path-checks",
        "constant_model": "pro",
        "trials": 1,
        "tasks": [
            {
                "id": "notes",
                "prompt": "Build a small todo CLI.",
                "workspace_files": {"README.md": "# Notes\n", "SKILL.md": "# Unrelated\n"},
            }
        ],
        "arms": [
            {"label": "ctrl", "kind": "control", "overlay_files": {}},
            {
                "label": "treat",
                "kind": "treatment",
                "overlay_files": {"skills/desk-notes/SKILL.md": "# Real Overlay\n"},
            },
        ],
    }

    def bad_executor(cell: CellContext) -> bool:
        hooks = cell.recorder.create_sdk_hooks()
        before = hooks["before_tool_call"]
        if cell.arm_kind == "control":
            sibling = [p for p in cell.forbidden_paths if "treat" in p][0]
            rel_escape = f"../../{Path(sibling).parent.name}/{Path(sibling).name}/skills/desk-notes/SKILL.md"
            before({"id": "1", "name": "view_file", "args": {"AbsolutePath": rel_escape}})
        else:
            before({"id": "1", "name": "view_file", "args": {"AbsolutePath": "SKILL.md"}})
        return True

    summary = OverlayEvalRunner().run_matrix(spec, tmp_path / "out", executor=bad_executor)
    assert summary["contamination_free"] is False
    assert summary["adherent_cells"] == 0
    assert summary["arms"]["treat"]["overlay_opened_count"] == 0
    assert summary["arms"]["ctrl"]["contamination_count"] == 1


def test_subprocess_telemetry_resolves_explicit_inherit_and_keeps_omitted_unverified(tmp_path: Path) -> None:
    runner = OverlayEvalRunner()
    spec = {
        "run_id": "inherit-subproc",
        "constant_model": "pro",
        "trials": 1,
        "tasks": [{"id": "t1", "prompt": "Check readme.", "workspace_files": {"README.md": "# Hi\n"}}],
        "arms": [{"label": "ctrl", "kind": "control", "overlay_files": {}}],
    }

    inherit_ok_script = tmp_path / "emit_inherit_ok.py"
    inherit_ok_script.write_text(
        "\n".join(
            [
                "import json",
                "events = [",
                "    {'event': 'tool_call', 'call_id': 'c1', 'tool_name': 'view_file', 'args': {'AbsolutePath': 'README.md'}, 'model': 'inherit'},",
                "    {'event': 'tool_result', 'call_id': 'c1', 'tool_name': 'view_file', 'model': 'inherit', 'success': True},",
                "    {'event': 'tool_call', 'call_id': 'c2', 'tool_name': 'invoke_subagent', 'args': {'Subagents': [{'TypeName': 'research', 'Role': 'Explorer', 'Model': 'inherit', 'agent_id': 'sub-1'}]}, 'configured_model': 'inherit'},",
                "    {'event': 'tool_call', 'call_id': 'c3', 'agent_id': 'sub-1', 'parent_agent_id': 'root', 'depth': 1, 'role': 'Explorer', 'tool_name': 'grep_search', 'args': {'Query': 'Hi'}, 'model': 'inherit'},",
                "    {'event': 'subagent_spawn', 'agent_id': 'sub-2', 'parent_agent_id': 'sub-1', 'role': 'Helper', 'model': 'auto'},",
                "]",
                "for ev in events:",
                "    print('[TELEMETRY] ' + json.dumps(ev))",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    summary_ok = runner.run_matrix(
        spec,
        tmp_path / "out_ok",
        executor_cmd=f"{sys.executable} {inherit_ok_script}",
    )
    assert summary_ok["model_routing_ok"] is True
    assert summary_ok["adherent_cells"] == 1
    assert summary_ok["cells"][0]["verification"]["model_mismatches"] == []

    trace_ok = [
        ToolTraceEvent.from_dict(json.loads(line))
        for line in Path(summary_ok["cells"][0]["trace_path"]).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert all(ev.resolved_model == "pro" for ev in trace_ok)
    spawns_ok = [ev for ev in trace_ok if ev.event_kind == "subagent_spawn"]
    assert [(s.agent_id, s.configured_model, s.resolved_model) for s in spawns_ok] == [
        ("sub-1", "inherit", "pro"),
        ("sub-2", "auto", "pro"),
    ]

    parent_flash_script = tmp_path / "emit_parent_flash.py"
    parent_flash_script.write_text(
        "\n".join(
            [
                "import json",
                "events = [",
                "    {'event': 'tool_call', 'call_id': 'p1', 'tool_name': 'invoke_subagent', 'args': {'Subagents': [{'TypeName': 'research', 'Role': 'Explorer', 'Model': 'inherit', 'agent_id': 'sub-f'}]}, 'model': 'flash'},",
                "    {'event': 'tool_call', 'call_id': 'p2', 'agent_id': 'sub-f', 'tool_name': 'view_file', 'args': {'AbsolutePath': 'README.md'}, 'model': 'inherit'},",
                "]",
                "for ev in events:",
                "    print('[TELEMETRY] ' + json.dumps(ev))",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    summary_flash = runner.run_matrix(
        spec,
        tmp_path / "out_flash",
        executor_cmd=f"{sys.executable} {parent_flash_script}",
    )
    assert summary_flash["model_routing_ok"] is False
    mismatches_flash = summary_flash["cells"][0]["verification"]["model_mismatches"]
    assert len(mismatches_flash) == 3
    assert all(m["effective_model"] == "flash" for m in mismatches_flash)

    seeded_then_omitted_script = tmp_path / "emit_seeded_then_omitted.py"
    seeded_then_omitted_script.write_text(
        "\n".join(
            [
                "import json",
                "events = [",
                "    {'event': 'tool_call', 'call_id': 'ok1', 'tool_name': 'view_file', 'args': {'AbsolutePath': 'README.md'}, 'model': 'inherit'},",
                "    {'event': 'tool_call', 'call_id': 'bad1', 'tool_name': 'grep_search', 'args': {'Query': 'Hi'}},",
                "]",
                "for ev in events:",
                "    print('[TELEMETRY] ' + json.dumps(ev))",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    summary_omitted = runner.run_matrix(
        spec,
        tmp_path / "out_omitted",
        executor_cmd=f"{sys.executable} {seeded_then_omitted_script}",
    )
    assert summary_omitted["model_routing_ok"] is False
    mismatches_omitted = summary_omitted["cells"][0]["verification"]["model_mismatches"]
    assert len(mismatches_omitted) == 1
    assert mismatches_omitted[0]["effective_model"] == "unverified:tool_call"


def test_subprocess_telemetry_and_ingest_pair_tool_result_models(tmp_path: Path) -> None:
    runner = OverlayEvalRunner()
    spec = {
        "run_id": "pair-result-models",
        "constant_model": "pro",
        "trials": 1,
        "tasks": [{"id": "t1", "prompt": "Check readme.", "workspace_files": {"README.md": "# Hi\n"}}],
        "arms": [{"label": "ctrl", "kind": "control", "overlay_files": {}}],
    }

    pair_ok_script = tmp_path / "emit_pair_ok.py"
    pair_ok_script.write_text(
        "\n".join(
            [
                "import json",
                "events = [",
                "    {'event': 'tool_call', 'call_id': 'tc-1', 'agent_id': 'sub-1', 'parent_agent_id': 'root', 'depth': 1, 'role': 'worker', 'tool_name': 'view_file', 'args': {'AbsolutePath': 'README.md'}, 'model': 'pro'},",
                "    {'event': 'tool_result', 'call_id': 'tc-1', 'tool_name': 'view_file', 'success': True},",
                "    {'event': 'tool_call', 'agent_id': 'root', 'tool_name': 'run_command', 'args': {'CommandLine': 'echo 1'}, 'configured_model': 'inherit', 'resolved_model': 'pro'},",
                "    {'event': 'tool_call', 'agent_id': 'root', 'tool_name': 'run_command', 'args': {'CommandLine': 'echo 2'}, 'model': 'pro'},",
                "    {'event': 'tool_result', 'agent_id': 'root', 'tool_name': 'run_command', 'success': True},",
                "    {'event': 'tool_result', 'agent_id': 'root', 'tool_name': 'run_command', 'success': True},",
                "]",
                "for ev in events:",
                "    print('[TELEMETRY] ' + json.dumps(ev))",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    summary_ok = runner.run_matrix(
        spec,
        tmp_path / "out_pair_ok",
        executor_cmd=f"{sys.executable} {pair_ok_script}",
    )
    assert summary_ok["model_routing_ok"] is True
    assert summary_ok["adherent_cells"] == 1

    trace_ok = [
        ToolTraceEvent.from_dict(json.loads(line))
        for line in Path(summary_ok["cells"][0]["trace_path"]).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    results_ok = [ev for ev in trace_ok if ev.event_kind == "tool_result"]
    assert len(results_ok) == 3
    assert results_ok[0].agent_id == "sub-1"
    assert results_ok[0].parent_agent_id == "root"
    assert results_ok[0].depth == 1
    assert results_ok[0].role == "worker"
    assert results_ok[0].resolved_model == "pro"
    assert results_ok[0].files_opened == ["README.md"]
    assert results_ok[1].arguments == {"CommandLine": "echo 2"}
    assert results_ok[1].resolved_model == "pro"
    assert results_ok[2].arguments == {"CommandLine": "echo 1"}
    assert results_ok[2].configured_model == "inherit"
    assert results_ok[2].resolved_model == "pro"

    pair_flash_script = tmp_path / "emit_pair_flash.py"
    pair_flash_script.write_text(
        "\n".join(
            [
                "import json",
                "events = [",
                "    {'event': 'tool_call', 'call_id': 'tc-f', 'tool_name': 'view_file', 'args': {'AbsolutePath': 'README.md'}, 'model': 'flash'},",
                "    {'event': 'tool_result', 'call_id': 'tc-f', 'tool_name': 'view_file', 'success': True},",
                "]",
                "for ev in events:",
                "    print('[TELEMETRY] ' + json.dumps(ev))",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    summary_flash = runner.run_matrix(
        spec,
        tmp_path / "out_pair_flash",
        executor_cmd=f"{sys.executable} {pair_flash_script}",
    )
    assert summary_flash["model_routing_ok"] is False
    mismatches_flash = summary_flash["cells"][0]["verification"]["model_mismatches"]
    assert len(mismatches_flash) == 2
    assert [m["effective_model"] for m in mismatches_flash] == ["flash", "flash"]

    brain_tasks = tmp_path / "brain_pair_tasks"
    (brain_tasks / ".system_generated" / "tasks").mkdir(parents=True)
    (brain_tasks / ".system_generated" / "tasks" / "task-1.log").write_text(
        "\n".join(
            [
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "t1", "tool_name": "view_file", "args": {"AbsolutePath": "README.md"}, "model": "flash"}',
                '[TELEMETRY] [TASK 1] {"event": "tool_result", "call_id": "t1", "tool_name": "view_file", "success": true}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    task_events = ingest_brain_dir(brain_tasks, default_model="pro")
    task_results = [ev for ev in task_events if ev.event_kind == "tool_result"]
    assert len(task_results) == 1
    assert task_results[0].resolved_model == "flash"

    brain_transcript = tmp_path / "brain_pair_transcript"
    (brain_transcript / ".system_generated" / "logs").mkdir(parents=True)
    (brain_transcript / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-10T22:00:00Z",
                        "model": "flash",
                        "tool_calls": [{"id": "tr1", "name": "view_file", "args": {"AbsolutePath": "README.md"}}],
                    }
                ),
                json.dumps(
                    {
                        "type": "TOOL_RESPONSE",
                        "created_at": "2026-12-10T22:00:01Z",
                        "tool_name": "view_file",
                        "call_id": "tr1",
                        "success": True,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    tr_events = ingest_brain_dir(brain_transcript, default_model="pro")
    tr_results = [ev for ev in tr_events if ev.event_kind == "tool_result"]
    assert len(tr_results) == 1
    assert tr_results[0].resolved_model == "flash"


def test_subprocess_telemetry_subagent_spawn_parent_never_collapses_to_child(tmp_path: Path) -> None:
    runner = OverlayEvalRunner()
    spec = {
        "run_id": "spawn-parent",
        "constant_model": "pro",
        "trials": 1,
        "tasks": [{"id": "t1", "prompt": "Check readme.", "workspace_files": {"README.md": "# Hi\n"}}],
        "arms": [{"label": "ctrl", "kind": "control", "overlay_files": {}}],
    }

    spawn_script = tmp_path / "emit_spawns.py"
    spawn_script.write_text(
        "\n".join(
            [
                "import json",
                "events = [",
                "    {'event': 'subagent_spawn', 'agent_id': 'sub-1', 'role': 'researcher', 'model': 'pro'},",
                "    {'event': 'subagent_spawn', 'agent_id': 'sub-2', 'caller_agent_id': 'sub-1', 'role': 'checker', 'model': 'inherit'},",
                "    {'event': 'subagent_spawn', 'subagent_id': 'sub-3', 'spawner_id': 'sub-2', 'role': 'auditor', 'model': 'inherit'},",
                "    {'event': 'subagent_spawn', 'child_agent_id': 'sub-4', 'agent_id': 'sub-3', 'role': 'leaf', 'model': 'inherit'},",
                "    {'event': 'subagent_spawn', 'agent_id': 'root', 'role': 'root', 'model': 'pro'},",
                "]",
                "for ev in events:",
                "    print('[TELEMETRY] ' + json.dumps(ev))",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    summary = runner.run_matrix(
        spec,
        tmp_path / "out_spawns",
        executor_cmd=f"{sys.executable} {spawn_script}",
    )
    assert summary["model_routing_ok"] is True
    assert summary["adherent_cells"] == 1

    trace = [
        ToolTraceEvent.from_dict(json.loads(line))
        for line in Path(summary["cells"][0]["trace_path"]).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    spawns = [ev for ev in trace if ev.event_kind == "subagent_spawn"]
    assert len(spawns) == 5
    assert all(s.parent_agent_id != s.agent_id for s in spawns)
    assert [(s.agent_id, s.parent_agent_id, s.depth, s.resolved_model) for s in spawns] == [
        ("sub-1", "root", 1, "pro"),
        ("sub-2", "sub-1", 2, "pro"),
        ("sub-3", "sub-2", 3, "pro"),
        ("sub-4", "sub-3", 4, "pro"),
        ("root", None, 0, "pro"),
    ]

    brain_dir = tmp_path / "brain_spawn"
    (brain_dir / ".system_generated" / "tasks").mkdir(parents=True)
    (brain_dir / ".system_generated" / "tasks" / "task-1.log").write_text(
        '[TELEMETRY] [TASK 1] {"event": "subagent_spawn", "agent_id": "sub-1", "role": "worker", "model": "pro"}\n',
        encoding="utf-8",
    )
    brain_events = ingest_brain_dir(brain_dir, default_model="pro")
    brain_spawns = [ev for ev in brain_events if ev.event_kind == "subagent_spawn"]
    assert len(brain_spawns) == 1
    assert brain_spawns[0].agent_id == "sub-1"
    assert brain_spawns[0].parent_agent_id == "root"
    assert brain_spawns[0].parent_agent_id != brain_spawns[0].agent_id


def test_ingest_brain_dir_honors_inherited_resolved_model_without_directory_default_override(
    tmp_path: Path,
) -> None:
    brain_tasks = tmp_path / "brain_inherit_tasks"
    (brain_tasks / ".system_generated" / "tasks").mkdir(parents=True)
    (brain_tasks / ".system_generated" / "tasks" / "task-1.log").write_text(
        "\n".join(
            [
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "c1", "tool_name": "invoke_subagent", "args": {"Subagents": [{"TypeName": "research", "Role": "Explorer", "Model": "flash", "agent_id": "sub-flash"}]}, "model": "pro"}',
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "c2", "agent_id": "sub-flash", "tool_name": "view_file", "args": {"AbsolutePath": "README.md"}, "resolved_model": "inherit"}',
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "c2b", "agent_id": "sub-flash", "tool_name": "read_file", "args": {"path": "app.py"}, "configured_model": "pro", "resolved_model": "inherit"}',
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "c3", "agent_id": "sub-grandchild", "parent_agent_id": "sub-flash", "depth": 2, "tool_name": "grep_search", "args": {"Query": "x"}, "resolved_model": "auto"}',
                '[TELEMETRY] [TASK 1] {"event": "tool_result", "call_id": "c4-unpaired", "agent_id": "sub-grandchild", "parent_agent_id": "sub-flash", "tool_name": "grep_search", "resolved_model": "inherit", "success": true}',
                '[TELEMETRY] [TASK 1] {"event": "subagent_spawn", "agent_id": "sub-child-3", "parent_agent_id": "sub-flash", "role": "auditor", "resolved_model": "auto"}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    events = ingest_brain_dir(brain_tasks, default_model="pro")
    c2 = next(
        e for e in events if e.event_kind == "tool_call" and e.agent_id == "sub-flash" and e.tool_name == "view_file"
    )
    c2b = next(
        e for e in events if e.event_kind == "tool_call" and e.agent_id == "sub-flash" and e.tool_name == "read_file"
    )
    c3 = next(e for e in events if e.event_kind == "tool_call" and e.agent_id == "sub-grandchild")
    c4 = next(e for e in events if e.event_kind == "tool_result" and e.agent_id == "sub-grandchild")
    s3 = next(e for e in events if e.event_kind == "subagent_spawn" and e.agent_id == "sub-child-3")

    assert (c2.configured_model, c2.resolved_model) == ("inherit", "flash")
    assert (c2b.configured_model, c2b.resolved_model) == ("pro", "flash")
    assert (c3.configured_model, c3.resolved_model) == ("auto", "flash")
    assert (c4.configured_model, c4.resolved_model) == ("inherit", "flash")
    assert (s3.configured_model, s3.resolved_model) == ("auto", "flash")

    report = verify_constant_model_routing(events, expected_model="pro")
    assert report["ok"] is False
    assert {m["agent_id"] for m in report["model_mismatches"]} >= {
        "sub-flash",
        "sub-grandchild",
        "sub-child-3",
    }

    brain_tr = tmp_path / "brain_inherit_transcript"
    (brain_tr / ".system_generated" / "logs").mkdir(parents=True)
    (brain_tr / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        json.dumps(
            {
                "type": "SUBAGENT_SPAWN",
                "created_at": "2026-12-10T22:00:00Z",
                "agent_id": "child-tr",
                "role": "worker",
                "configured_model": "pro",
                "resolved_model": "flash",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    child_tr_logs = brain_tr / "subagents" / "child-tr" / ".system_generated" / "logs"
    child_tr_logs.mkdir(parents=True)
    (child_tr_logs / "transcript.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-10T22:00:05Z",
                        "resolved_model": "inherit",
                        "tool_calls": [
                            {
                                "id": "ct1",
                                "name": "view_file",
                                "args": {"AbsolutePath": "README.md"},
                            }
                        ],
                    }
                ),
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-10T22:00:06Z",
                        "configured_model": "pro",
                        "resolved_model": "inherit",
                        "tool_calls": [
                            {
                                "id": "ct2",
                                "name": "read_file",
                                "args": {"path": "app.py"},
                            }
                        ],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    tr_events = ingest_brain_dir(brain_tr, default_model="pro")
    tr_calls = [e for e in tr_events if e.event_kind == "tool_call" and e.agent_id == "child-tr"]
    assert [(e.configured_model, e.resolved_model) for e in tr_calls] == [
        ("inherit", "flash"),
        ("pro", "flash"),
    ]


def test_ingest_and_subprocess_preserve_nested_spawn_parent_without_root_collapse(
    tmp_path: Path,
) -> None:
    brain_root = tmp_path / "brain_nested"
    (brain_root / ".system_generated" / "tasks").mkdir(parents=True)
    (brain_root / ".system_generated" / "tasks" / "task-1.log").write_text(
        '[TELEMETRY] [TASK 1] {"event": "subagent_spawn", "agent_id": "child-1", "role": "planner", "model": "pro"}\n',
        encoding="utf-8",
    )

    child1_dir = brain_root / "subagents" / "child-1"
    (child1_dir / ".system_generated" / "tasks").mkdir(parents=True)
    (child1_dir / ".system_generated" / "tasks" / "task-1.log").write_text(
        "\n".join(
            [
                '[TELEMETRY] [TASK 1] {"event": "subagent_spawn", "agent_id": "child-2", "role": "worker", "model": "flash"}',
                '[TELEMETRY] [TASK 1] {"event": "subagent_spawn", "agent_id": "child-2t", "role": "worker", "model": "flash"}',
                '[TELEMETRY] [TASK 1] {"event": "subagent_spawn", "agent_id": "child-3b", "parent_agent_id": "child-2", "role": "leaf", "model": "inherit"}',
                '[TELEMETRY] [TASK 1] {"event": "subagent_spawn", "agent_id": "child-3b", "parent_agent_id": "child-3b", "role": "leaf", "model": "inherit"}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    child2_dir = child1_dir / "subagents" / "child-2"
    (child2_dir / ".system_generated" / "tasks").mkdir(parents=True)
    (child2_dir / ".system_generated" / "tasks" / "task-1.log").write_text(
        "\n".join(
            [
                '[TELEMETRY] [TASK 1] {"event": "subagent_spawn", "agent_id": "child-2", "role": "worker", "model": "inherit"}',
                '[TELEMETRY] [TASK 1] {"event": "subagent_spawn", "agent_id": "child-3", "parent_agent_id": "child-3", "role": "leaf", "model": "inherit"}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    child2t_dir = child1_dir / "subagents" / "child-2t"
    (child2t_dir / ".system_generated" / "logs").mkdir(parents=True)
    (child2t_dir / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        json.dumps(
            {
                "type": "SUBAGENT_SPAWN",
                "created_at": "2026-12-10T22:02:00Z",
                "agent_id": "child-2t",
                "role": "worker",
                "model": "inherit",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    events = ingest_brain_dir(brain_root, default_model="pro")
    spawns = [e for e in events if e.event_kind == "subagent_spawn"]
    self_child2 = [e for e in spawns if e.agent_id == "child-2"]
    assert len(self_child2) == 2
    assert all(
        (e.parent_agent_id, e.depth, e.resolved_model) == ("child-1", 2, "flash")
        for e in self_child2
    )

    nested_child3 = next(e for e in spawns if e.agent_id == "child-3")
    assert (nested_child3.parent_agent_id, nested_child3.depth, nested_child3.resolved_model) == (
        "child-2",
        3,
        "flash",
    )

    nested_child3b = [e for e in spawns if e.agent_id == "child-3b"]
    assert len(nested_child3b) == 2
    assert all(
        (e.parent_agent_id, e.depth, e.resolved_model) == ("child-2", 3, "flash")
        for e in nested_child3b
    )

    self_child2t = [e for e in spawns if e.agent_id == "child-2t"]
    assert len(self_child2t) == 2
    assert all(
        (e.parent_agent_id, e.depth, e.resolved_model) == ("child-1", 2, "flash")
        for e in self_child2t
    )

    spawn_script = tmp_path / "emit_nested_spawns.py"
    spawn_script.write_text(
        "\n".join(
            [
                "import json",
                "events = [",
                "    {'event': 'subagent_spawn', 'agent_id': 'sub-1', 'role': 'planner', 'model': 'flash'},",
                "    {'event': 'subagent_spawn', 'agent_id': 'sub-2', 'parent_agent_id': 'sub-1', 'role': 'worker', 'model': 'inherit'},",
                "    {'event': 'subagent_spawn', 'agent_id': 'sub-2', 'parent_agent_id': 'sub-2', 'role': 'worker', 'model': 'inherit'},",
                "    {'event': 'subagent_spawn', 'agent_id': 'sub-2', 'role': 'worker', 'model': 'inherit'},",
                "]",
                "for ev in events:",
                "    print('[TELEMETRY] ' + json.dumps(ev))",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    spec = {
        "run_id": "nested-spawn-subproc",
        "constant_model": "pro",
        "trials": 1,
        "tasks": [{"id": "t1", "prompt": "Check readme.", "workspace_files": {"README.md": "# Hi\n"}}],
        "arms": [{"label": "ctrl", "kind": "control", "overlay_files": {}}],
    }
    summary = OverlayEvalRunner().run_matrix(
        spec,
        tmp_path / "out_nested_subproc",
        executor_cmd=f"{sys.executable} {spawn_script}",
    )
    assert summary["model_routing_ok"] is False
    subproc_trace = [
        ToolTraceEvent.from_dict(json.loads(line))
        for line in Path(summary["cells"][0]["trace_path"]).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    subproc_spawns = [e for e in subproc_trace if e.event_kind == "subagent_spawn"]
    assert [(s.agent_id, s.parent_agent_id, s.depth, s.resolved_model) for s in subproc_spawns] == [
        ("sub-1", "root", 1, "flash"),
        ("sub-2", "sub-1", 2, "flash"),
        ("sub-2", "sub-1", 2, "flash"),
        ("sub-2", "sub-1", 2, "flash"),
    ]


def test_ingest_transcript_inherit_uses_earlier_concrete_models_not_directory_default(
    tmp_path: Path,
) -> None:
    brain_dir = tmp_path / "brain_tr_earlier_models"
    logs_dir = brain_dir / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    (logs_dir / "transcript.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-10T22:00:00Z",
                        "model": "flash",
                        "tool_calls": [
                            {"id": "c1", "name": "view_file", "args": {"AbsolutePath": "README.md"}},
                        ],
                    }
                ),
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-10T22:00:01Z",
                        "resolved_model": "inherit",
                        "tool_calls": [
                            {"id": "c2", "name": "read_file", "args": {"path": "app.py"}},
                        ],
                    }
                ),
                json.dumps(
                    {
                        "type": "TOOL_CALL",
                        "created_at": "2026-12-10T22:00:02Z",
                        "call_id": "c3",
                        "tool_name": "grep_search",
                        "args": {"Query": "x"},
                        "model": "auto",
                    }
                ),
                json.dumps(
                    {
                        "type": "TOOL_CALL",
                        "created_at": "2026-12-10T22:00:03Z",
                        "call_id": "c4",
                        "tool_name": "view_file",
                        "args": {"AbsolutePath": "a.py"},
                        "resolved_model": "flash_lite",
                    }
                ),
                json.dumps(
                    {
                        "type": "TOOL_RESPONSE",
                        "created_at": "2026-12-10T22:00:04Z",
                        "call_id": "c5-unpaired",
                        "tool_name": "grep_search",
                        "resolved_model": "inherit",
                        "success": True,
                    }
                ),
                json.dumps(
                    {
                        "type": "SUBAGENT_SPAWN",
                        "created_at": "2026-12-10T22:00:05Z",
                        "agent_id": "sub-tr-1",
                        "role": "worker",
                        "model": "inherit",
                    }
                ),
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-10T22:00:06Z",
                        "model": "inherit",
                        "tool_calls": [
                            {
                                "id": "c6",
                                "name": "view_file",
                                "args": {"AbsolutePath": "b.py"},
                                "model": "pro",
                            },
                            {
                                "id": "c7",
                                "name": "read_file",
                                "args": {"path": "c.py"},
                                "model": "inherit",
                            },
                        ],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    events = ingest_brain_dir(brain_dir, default_model="pro")
    calls = [e for e in events if e.event_kind == "tool_call"]
    assert [(c.tool_name, c.configured_model, c.resolved_model) for c in calls] == [
        ("view_file", "flash", "flash"),
        ("read_file", "inherit", "flash"),
        ("grep_search", "auto", "flash"),
        ("view_file", "pro", "flash_lite"),
        ("view_file", "pro", "pro"),
        ("read_file", "inherit", "pro"),
    ]

    unpaired_res = next(e for e in events if e.event_kind == "tool_result")
    assert (unpaired_res.configured_model, unpaired_res.resolved_model) == ("inherit", "flash_lite")

    spawns = [e for e in events if e.event_kind == "subagent_spawn"]
    assert len(spawns) == 1
    assert (spawns[0].agent_id, spawns[0].configured_model, spawns[0].resolved_model) == (
        "sub-tr-1",
        "inherit",
        "flash_lite",
    )

    brain_text_only = tmp_path / "brain_tr_empty_planner"
    (brain_text_only / ".system_generated" / "logs").mkdir(parents=True)
    (brain_text_only / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "MODEL_RESPONSE",
                        "created_at": "2026-12-10T22:05:00Z",
                        "resolved_model": "flash",
                        "text": "thinking",
                    }
                ),
                json.dumps(
                    {
                        "type": "SUBAGENT_SPAWN",
                        "created_at": "2026-12-10T22:05:01Z",
                        "agent_id": "sub-tr-2",
                        "role": "auditor",
                        "resolved_model": "auto",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    text_events = ingest_brain_dir(brain_text_only, default_model="pro")
    assert [(e.agent_id, e.configured_model, e.resolved_model) for e in text_events] == [
        ("sub-tr-2", "auto", "flash"),
    ]


def test_tool_result_inherit_preserves_paired_call_model_across_all_ingestors(
    tmp_path: Path,
) -> None:
    runner = OverlayEvalRunner()
    spec = {
        "run_id": "result-inherit-pairing",
        "constant_model": "pro",
        "trials": 1,
        "tasks": [{"id": "t1", "prompt": "Check readme.", "workspace_files": {"README.md": "# Hi\n"}}],
        "arms": [{"label": "ctrl", "kind": "control", "overlay_files": {}}],
    }

    subproc_script = tmp_path / "emit_result_inherit.py"
    subproc_script.write_text(
        "\n".join(
            [
                "import json",
                "events = [",
                "    {'event': 'tool_call', 'call_id': 'c1', 'tool_name': 'view_file', 'args': {'AbsolutePath': 'README.md'}, 'model': 'flash'},",
                "    {'event': 'tool_call', 'call_id': 'c2', 'tool_name': 'read_file', 'args': {'path': 'README.md'}, 'model': 'pro'},",
                "    {'event': 'tool_result', 'call_id': 'c1', 'tool_name': 'view_file', 'resolved_model': 'inherit', 'success': True},",
                "    {'event': 'tool_call', 'call_id': 'c3', 'tool_name': 'view_file', 'args': {'AbsolutePath': 'README.md'}, 'model': 'flash'},",
                "    {'event': 'tool_call', 'call_id': 'c4', 'tool_name': 'read_file', 'args': {'path': 'README.md'}, 'model': 'pro'},",
                "    {'event': 'tool_result', 'call_id': 'c3', 'tool_name': 'view_file', 'model': 'auto', 'success': True},",
                "    {'event': 'tool_call', 'call_id': 'c5', 'tool_name': 'view_file', 'args': {'AbsolutePath': 'README.md'}, 'model': 'flash'},",
                "    {'event': 'tool_call', 'call_id': 'c6', 'tool_name': 'read_file', 'args': {'path': 'README.md'}, 'model': 'pro'},",
                "    {'event': 'tool_result', 'call_id': 'c5', 'tool_name': 'view_file', 'configured_model': 'pro', 'resolved_model': 'inherit', 'success': True},",
                "    {'event': 'tool_call', 'call_id': 'c7', 'tool_name': 'view_file', 'args': {'AbsolutePath': 'README.md'}, 'model': 'flash'},",
                "    {'event': 'tool_result', 'call_id': 'c7', 'tool_name': 'view_file', 'resolved_model': 'flash_lite', 'success': True},",
                "]",
                "for ev in events:",
                "    print('[TELEMETRY] ' + json.dumps(ev))",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    summary = runner.run_matrix(
        spec,
        tmp_path / "out_subproc",
        executor_cmd=f"{sys.executable} {subproc_script}",
    )
    assert summary["model_routing_ok"] is False
    subproc_events = [
        ToolTraceEvent.from_dict(json.loads(line))
        for line in Path(summary["cells"][0]["trace_path"]).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    subproc_results = [e for e in subproc_events if e.event_kind == "tool_result"]
    assert [(r.configured_model, r.resolved_model) for r in subproc_results] == [
        ("inherit", "flash"),
        ("auto", "flash"),
        ("pro", "flash"),
        ("", "flash_lite"),
    ]

    brain_tasks = tmp_path / "brain_tasks_result_inherit"
    (brain_tasks / ".system_generated" / "tasks").mkdir(parents=True)
    (brain_tasks / ".system_generated" / "tasks" / "task-1.log").write_text(
        "\n".join(
            [
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "t1", "tool_name": "view_file", "args": {"AbsolutePath": "README.md"}, "model": "flash"}',
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "t2", "tool_name": "read_file", "args": {"path": "README.md"}, "model": "pro"}',
                '[TELEMETRY] [TASK 1] {"event": "tool_result", "call_id": "t1", "tool_name": "view_file", "resolved_model": "inherit", "success": true}',
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "t3", "tool_name": "view_file", "args": {"AbsolutePath": "README.md"}, "model": "flash"}',
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "t4", "tool_name": "read_file", "args": {"path": "README.md"}, "model": "pro"}',
                '[TELEMETRY] [TASK 1] {"event": "tool_result", "call_id": "t3", "tool_name": "view_file", "model": "auto", "success": true}',
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "t5", "tool_name": "view_file", "args": {"AbsolutePath": "README.md"}, "model": "flash"}',
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "t6", "tool_name": "read_file", "args": {"path": "README.md"}, "model": "pro"}',
                '[TELEMETRY] [TASK 1] {"event": "tool_result", "call_id": "t5", "tool_name": "view_file", "configured_model": "pro", "resolved_model": "inherit", "success": true}',
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "t7", "tool_name": "view_file", "args": {"AbsolutePath": "README.md"}, "model": "flash"}',
                '[TELEMETRY] [TASK 1] {"event": "tool_result", "call_id": "t7", "tool_name": "view_file", "resolved_model": "flash_lite", "success": true}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    task_results = [e for e in ingest_brain_dir(brain_tasks, default_model="pro") if e.event_kind == "tool_result"]
    assert [(r.configured_model, r.resolved_model) for r in task_results] == [
        ("inherit", "flash"),
        ("auto", "flash"),
        ("pro", "flash"),
        ("pro", "flash_lite"),
    ]

    brain_tr = tmp_path / "brain_tr_result_inherit"
    (brain_tr / ".system_generated" / "logs").mkdir(parents=True)
    (brain_tr / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"type": "TOOL_CALL", "call_id": "r1", "tool_name": "view_file", "args": {"AbsolutePath": "README.md"}, "model": "flash"}),
                json.dumps({"type": "TOOL_CALL", "call_id": "r2", "tool_name": "read_file", "args": {"path": "README.md"}, "model": "pro"}),
                json.dumps({"type": "TOOL_RESPONSE", "call_id": "r1", "tool_name": "view_file", "resolved_model": "inherit", "success": True}),
                json.dumps({"type": "TOOL_CALL", "call_id": "r3", "tool_name": "view_file", "args": {"AbsolutePath": "README.md"}, "model": "flash"}),
                json.dumps({"type": "TOOL_CALL", "call_id": "r4", "tool_name": "read_file", "args": {"path": "README.md"}, "model": "pro"}),
                json.dumps({"type": "TOOL_RESPONSE", "call_id": "r3", "tool_name": "view_file", "model": "auto", "success": True}),
                json.dumps({"type": "TOOL_CALL", "call_id": "r5", "tool_name": "view_file", "args": {"AbsolutePath": "README.md"}, "model": "flash"}),
                json.dumps({"type": "TOOL_CALL", "call_id": "r6", "tool_name": "read_file", "args": {"path": "README.md"}, "model": "pro"}),
                json.dumps({"type": "TOOL_RESPONSE", "call_id": "r5", "tool_name": "view_file", "configured_model": "pro", "resolved_model": "inherit", "success": True}),
                json.dumps({"type": "TOOL_CALL", "call_id": "r7", "tool_name": "view_file", "args": {"AbsolutePath": "README.md"}, "model": "flash"}),
                json.dumps({"type": "TOOL_RESPONSE", "call_id": "r7", "tool_name": "view_file", "resolved_model": "flash_lite", "success": True}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    tr_results = [e for e in ingest_brain_dir(brain_tr, default_model="pro") if e.event_kind == "tool_result"]
    assert [(r.configured_model, r.resolved_model) for r in tr_results] == [
        ("inherit", "flash"),
        ("auto", "flash"),
        ("pro", "flash"),
        ("pro", "flash_lite"),
    ]


def test_extract_trace_and_ingest_fail_closed_when_models_omitted(tmp_path: Path) -> None:
    brain_tasks = tmp_path / "brain_omitted_tasks"
    (brain_tasks / ".system_generated" / "tasks").mkdir(parents=True)
    (brain_tasks / ".system_generated" / "tasks" / "task-1.log").write_text(
        "\n".join(
            [
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "c1", "tool_name": "view_file", "args": {"AbsolutePath": "README.md"}}',
                '[TELEMETRY] [TASK 1] {"event": "tool_result", "call_id": "c1", "tool_name": "view_file", "success": true}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    out_tasks = tmp_path / "out_tasks.jsonl"
    tasks_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "extract-trace",
            "--brain-dir",
            str(brain_tasks),
            "--out",
            str(out_tasks),
            "--expect-model",
            "pro",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert tasks_proc.returncode == 1
    tasks_report = json.loads(tasks_proc.stdout)
    assert tasks_report["ok"] is False
    assert [m["effective_model"] for m in tasks_report["model_mismatches"]] == [
        "unverified:tool_call",
        "unverified:tool_result",
    ]

    direct_events = ingest_brain_dir(brain_tasks)
    assert [(e.configured_model, e.resolved_model) for e in direct_events] == [("", ""), ("", "")]

    brain_seeded_then_omitted = tmp_path / "brain_seeded_then_omitted"
    (brain_seeded_then_omitted / ".system_generated" / "tasks").mkdir(parents=True)
    (brain_seeded_then_omitted / ".system_generated" / "tasks" / "task-1.log").write_text(
        "\n".join(
            [
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "s1", "tool_name": "view_file", "args": {"AbsolutePath": "README.md"}, "model": "pro"}',
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "s2", "tool_name": "grep_search", "args": {"Query": "x"}}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    out_seeded = tmp_path / "out_seeded.jsonl"
    seeded_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "extract-trace",
            "--brain-dir",
            str(brain_seeded_then_omitted),
            "--out",
            str(out_seeded),
            "--expect-model",
            "pro",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert seeded_proc.returncode == 1
    seeded_report = json.loads(seeded_proc.stdout)
    assert seeded_report["ok"] is False
    assert [m["effective_model"] for m in seeded_report["model_mismatches"]] == ["unverified:tool_call"]

    brain_tr = tmp_path / "brain_omitted_tr"
    (brain_tr / ".system_generated" / "logs").mkdir(parents=True)
    (brain_tr / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-10T22:00:00Z",
                        "tool_calls": [
                            {"id": "tc1", "name": "view_file", "args": {"AbsolutePath": "README.md"}},
                        ],
                    }
                ),
                json.dumps(
                    {
                        "type": "TOOL_RESPONSE",
                        "created_at": "2026-12-10T22:00:01Z",
                        "tool_name": "view_file",
                        "call_id": "tc1",
                        "success": True,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    out_tr = tmp_path / "out_tr.jsonl"
    tr_fail_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "extract-trace",
            "--brain-dir",
            str(brain_tr),
            "--out",
            str(out_tr),
            "--expect-model",
            "pro",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert tr_fail_proc.returncode == 1
    tr_fail_report = json.loads(tr_fail_proc.stdout)
    assert tr_fail_report["ok"] is False
    assert [m["effective_model"] for m in tr_fail_report["model_mismatches"]] == [
        "unverified:tool_call",
        "unverified:tool_result",
    ]

    tr_default_ok_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "extract-trace",
            "--brain-dir",
            str(brain_tr),
            "--out",
            str(out_tr),
            "--expect-model",
            "pro",
            "--default-model",
            "pro",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert tr_default_ok_proc.returncode == 0
    assert json.loads(tr_default_ok_proc.stdout)["ok"] is True

    tr_default_mismatch_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "extract-trace",
            "--brain-dir",
            str(brain_tr),
            "--out",
            str(out_tr),
            "--expect-model",
            "pro",
            "--default-model",
            "flash",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert tr_default_mismatch_proc.returncode == 1
    mismatch_report = json.loads(tr_default_mismatch_proc.stdout)
    assert mismatch_report["ok"] is False
    assert mismatch_report["model_mismatches"][0]["effective_model"] == "flash"


def test_ingest_links_invoke_subagent_result_conversation_ids_to_spawn_models(tmp_path: Path) -> None:
    brain_tr = tmp_path / "brain_tr_result_cids"
    (brain_tr / ".system_generated" / "logs").mkdir(parents=True)
    (brain_tr / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-10T22:00:00Z",
                        "model": "pro",
                        "tool_calls": [
                            {
                                "id": "sub_batch",
                                "name": "invoke_subagent",
                                "args": {
                                    "Subagents": [
                                        {
                                            "TypeName": "research",
                                            "Role": "Explorer",
                                            "Model": "flash",
                                            "Workspace": "inherit",
                                        },
                                        {
                                            "TypeName": "poteto-agent",
                                            "Role": "Worker",
                                            "Model": "inherit",
                                            "Workspace": "inherit",
                                        },
                                    ]
                                },
                            }
                        ],
                    }
                ),
                json.dumps(
                    {
                        "type": "TOOL_RESPONSE",
                        "created_at": "2026-12-10T22:00:02Z",
                        "tool_name": "invoke_subagent",
                        "call_id": "sub_batch",
                        "output": {
                            "subagents": [
                                {"conversationId": "conv-child-flash"},
                                {"conversationId": "conv-child-inherit"},
                            ]
                        },
                        "success": True,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    flash_child_logs = brain_tr / "subagents" / "conv-child-flash" / ".system_generated" / "logs"
    flash_child_logs.mkdir(parents=True)
    (flash_child_logs / "transcript.jsonl").write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-10T22:00:03Z",
                "tool_calls": [{"id": "fc1", "name": "view_file", "args": {"AbsolutePath": "README.md"}}],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    inherit_child_logs = brain_tr / "subagents" / "conv-child-inherit" / ".system_generated" / "logs"
    inherit_child_logs.mkdir(parents=True)
    (inherit_child_logs / "transcript.jsonl").write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-10T22:00:04Z",
                "resolved_model": "inherit",
                "tool_calls": [{"id": "ic1", "name": "read_file", "args": {"path": "app.py"}}],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    unlinked_child_logs = brain_tr / "subagents" / "conv-unlinked" / ".system_generated" / "logs"
    unlinked_child_logs.mkdir(parents=True)
    (unlinked_child_logs / "transcript.jsonl").write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-10T22:00:05Z",
                "tool_calls": [{"id": "uc1", "name": "grep_search", "args": {"Query": "x"}}],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    tr_events = ingest_brain_dir(brain_tr, default_model="")
    flash_calls = [e for e in tr_events if e.event_kind == "tool_call" and e.agent_id == "conv-child-flash"]
    assert len(flash_calls) == 1
    assert (flash_calls[0].role, flash_calls[0].depth, flash_calls[0].resolved_model) == ("Explorer", 1, "flash")

    inherit_calls = [e for e in tr_events if e.event_kind == "tool_call" and e.agent_id == "conv-child-inherit"]
    assert len(inherit_calls) == 1
    assert (inherit_calls[0].role, inherit_calls[0].depth, inherit_calls[0].resolved_model) == ("Worker", 1, "pro")

    unlinked_calls = [e for e in tr_events if e.event_kind == "tool_call" and e.agent_id == "conv-unlinked"]
    assert len(unlinked_calls) == 1
    assert (unlinked_calls[0].configured_model, unlinked_calls[0].resolved_model) == ("", "")

    tr_spawns = [e for e in tr_events if e.event_kind == "subagent_spawn"]
    assert {(s.agent_id, s.role, s.resolved_model) for s in tr_spawns} == {
        ("conv-child-flash", "Explorer", "flash"),
        ("conv-child-inherit", "Worker", "pro"),
    }

    tr_report = verify_constant_model_routing(tr_events, expected_model="pro")
    assert tr_report["ok"] is False
    mismatch_by_agent = {m["agent_id"]: m["effective_model"] for m in tr_report["model_mismatches"]}
    assert mismatch_by_agent["conv-child-flash"] == "flash"
    assert mismatch_by_agent["conv-unlinked"] == "unverified:tool_call"
    assert "conv-child-inherit" not in mismatch_by_agent

    brain_tasks = tmp_path / "brain_tasks_result_cids"
    (brain_tasks / ".system_generated" / "tasks").mkdir(parents=True)
    (brain_tasks / ".system_generated" / "tasks" / "task-1.log").write_text(
        "\n".join(
            [
                '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "t_sub", "tool_name": "invoke_subagent", "args": {"Subagents": [{"TypeName": "research", "Role": "TaskExplorer", "Model": "flash"}]}, "model": "pro"}',
                '[TELEMETRY] [TASK 1] {"event": "tool_result", "call_id": "t_sub", "tool_name": "invoke_subagent", "output": {"conversationId": "task-child-flash"}, "success": true}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    task_child_dir = brain_tasks / "subagents" / "task-child-flash" / ".system_generated" / "tasks"
    task_child_dir.mkdir(parents=True)
    (task_child_dir / "task-1.log").write_text(
        '[TELEMETRY] [TASK 1] {"event": "tool_call", "call_id": "tc_sub", "tool_name": "grep_search", "args": {"Query": "x"}, "resolved_model": "inherit"}\n',
        encoding="utf-8",
    )

    task_events = ingest_brain_dir(brain_tasks, default_model="pro")
    task_child_calls = [e for e in task_events if e.event_kind == "tool_call" and e.agent_id == "task-child-flash"]
    assert len(task_child_calls) == 1
    assert (task_child_calls[0].role, task_child_calls[0].depth, task_child_calls[0].resolved_model) == (
        "TaskExplorer",
        1,
        "flash",
    )
    task_report = verify_constant_model_routing(task_events, expected_model="pro")
    assert task_report["ok"] is False
    assert any(
        m["agent_id"] == "task-child-flash" and m["effective_model"] == "flash"
        for m in task_report["model_mismatches"]
    )

    brain_tr_tc = tmp_path / "brain_tr_tool_call_cids"
    (brain_tr_tc / ".system_generated" / "logs").mkdir(parents=True)
    (brain_tr_tc / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "TOOL_CALL",
                        "call_id": "tc_sub",
                        "tool_name": "invoke_subagent",
                        "model": "pro",
                        "args": {"Subagents": [{"TypeName": "research", "Role": "TCExplorer", "Model": "flash"}]},
                    }
                ),
                json.dumps(
                    {
                        "type": "TOOL_RESPONSE",
                        "call_id": "tc_sub",
                        "tool_name": "invoke_subagent",
                        "output": {"conversationId": "tc-child-flash"},
                        "success": True,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    tc_child_logs = brain_tr_tc / "subagents" / "tc-child-flash" / ".system_generated" / "logs"
    tc_child_logs.mkdir(parents=True)
    (tc_child_logs / "transcript.jsonl").write_text(
        json.dumps(
            {
                "type": "TOOL_CALL",
                "call_id": "tc_leaf",
                "tool_name": "view_file",
                "args": {"AbsolutePath": "README.md"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    tc_events = ingest_brain_dir(brain_tr_tc)
    tc_leaf = next(e for e in tc_events if e.event_kind == "tool_call" and e.agent_id == "tc-child-flash")
    assert (tc_leaf.role, tc_leaf.depth, tc_leaf.resolved_model) == ("TCExplorer", 1, "flash")


def test_sdk_hooks_unkeyed_pairing_is_lifo_and_prefers_root_agent(tmp_path: Path) -> None:
    recorder = SubagentTraceRecorder(
        trace_path=tmp_path / "hooks_lifo.jsonl",
        run_id="run-lifo",
        arm_label="arm-a",
        trial_id=1,
        expected_model="pro",
    )
    hooks = recorder.create_sdk_hooks()
    before = hooks["before_tool_call"]
    after = hooks["after_tool_call"]

    before("view_file", args={"AbsolutePath": "/ws/first.py"}, resolved_model="flash")
    before("view_file", args={"AbsolutePath": "/ws/second.py"}, resolved_model="pro")
    res_latest = after("view_file")
    res_older = after("view_file")
    assert res_latest.files_opened == ["/ws/second.py"]
    assert res_latest.resolved_model == "pro"
    assert res_older.files_opened == ["/ws/first.py"]
    assert res_older.resolved_model == "flash"

    before("read_file", args={"path": "/ws/root.py"}, resolved_model="pro")
    before("read_file", agent_id="sub-1", args={"path": "/ws/sub.py"}, resolved_model="flash")
    res_root = after("read_file")
    res_sub = after("read_file")
    assert res_root.agent_id == "root"
    assert res_root.files_opened == ["/ws/root.py"]
    assert res_root.resolved_model == "pro"
    assert res_sub.agent_id == "sub-1"
    assert res_sub.files_opened == ["/ws/sub.py"]
    assert res_sub.resolved_model == "flash"

    before("grep_search", agent_id="sub-2", args={"Query": "sub"}, resolved_model="flash")
    before("grep_search", args={"Query": "root"}, resolved_model="pro")
    res_root_first = after("grep_search")
    res_sub_second = after("grep_search")
    assert res_root_first.agent_id == "root"
    assert res_root_first.arguments == {"Query": "root"}
    assert res_root_first.resolved_model == "pro"
    assert res_sub_second.agent_id == "sub-2"
    assert res_sub_second.arguments == {"Query": "sub"}
    assert res_sub_second.resolved_model == "flash"


def test_recorder_ingest_brain_dir_and_run_matrix_fail_closed_without_default_model(tmp_path: Path) -> None:
    brain_omitted = tmp_path / "brain_omitted"
    logs_dir = brain_omitted / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    (logs_dir / "transcript.jsonl").write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-10T22:00:00Z",
                "tool_calls": [{"id": "c1", "name": "view_file", "args": {"AbsolutePath": "README.md"}}],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    recorder = SubagentTraceRecorder(
        trace_path=tmp_path / "rec_trace.jsonl",
        run_id="run-rec",
        arm_label="ctrl",
        trial_id=1,
        expected_model="pro",
    )
    omitted_events = recorder.ingest_brain_dir(brain_omitted)
    assert len(omitted_events) == 1
    assert (omitted_events[0].configured_model, omitted_events[0].resolved_model) == ("", "")

    explicit_recorder = SubagentTraceRecorder(
        trace_path=tmp_path / "rec_explicit.jsonl",
        run_id="run-rec",
        arm_label="ctrl",
        trial_id=1,
        expected_model="pro",
    )
    seeded_events = explicit_recorder.ingest_brain_dir(brain_omitted, default_model="pro")
    assert [(e.configured_model, e.resolved_model) for e in seeded_events] == [("pro", "pro")]

    spec = {
        "run_id": "matrix-brain-fail-closed",
        "constant_model": "pro",
        "trials": 1,
        "tasks": [{"id": "t1", "prompt": "Check readme.", "workspace_files": {"README.md": "# Hi\n"}}],
        "arms": [{"label": "ctrl", "kind": "control", "overlay_files": {}}],
    }

    summary_omitted = OverlayEvalRunner().run_matrix(
        spec,
        tmp_path / "out_omitted",
        executor=lambda _cell: {"brain_dir": brain_omitted, "completed": True},
    )
    assert summary_omitted["model_routing_ok"] is False
    assert summary_omitted["adherent_cells"] == 0
    assert summary_omitted["cells"][0]["verification"]["model_mismatches"][0]["effective_model"] == "unverified:tool_call"

    brain_explicit = tmp_path / "brain_explicit"
    (brain_explicit / ".system_generated" / "logs").mkdir(parents=True)
    (brain_explicit / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-10T22:00:00Z",
                "model": "pro",
                "tool_calls": [{"id": "c1", "name": "view_file", "args": {"AbsolutePath": "README.md"}}],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    summary_explicit = OverlayEvalRunner().run_matrix(
        spec,
        tmp_path / "out_explicit",
        executor=lambda _cell: {"brain_dir": brain_explicit, "completed": True},
    )
    assert summary_explicit["model_routing_ok"] is True
    assert summary_explicit["adherent_cells"] == 1


def test_decisions_tsv_agent_id_regex_ignores_english_words(tmp_path: Path) -> None:
    brain_dir = tmp_path / "brain_tsv_words"
    brain_dir.mkdir()
    (brain_dir / "decisions.tsv").write_text(
        "\n".join(
            [
                "ts\tphase\tdecision\twhy\tevidence\tresult",
                "2026-12-10T21:40:10Z\texplore\tSpawned worker (model: pro)\tVerify routing\tChecked subagent conversation and tasks with agentic flow\tok",
                "2026-12-10T21:40:12Z\texplore\tSpawned workers (model: pro)\tRun checks\tsubagent agent-1, sub_worker, conv-01, task-70, 9a31578ff8553999fddd3bf2cd8bfa05\tok",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    events = ingest_brain_dir(brain_dir, default_model="pro")
    spawns = [e for e in events if e.event_kind == "subagent_spawn"]
    assert [s.agent_id for s in spawns] == [
        "root:tsv:1",
        "agent-1",
        "sub_worker",
        "conv-01",
        "task-70",
        "9a31578ff8553999fddd3bf2cd8bfa05",
    ]


def test_tool_result_concrete_model_updates_active_agent_without_older_paired_clobber(
    tmp_path: Path,
) -> None:
    lines = [
        {"event": "tool_call", "call_id": "c1", "tool_name": "view_file", "args": {"AbsolutePath": "README.md"}, "model": "flash"},
        {"event": "tool_call", "call_id": "c2", "tool_name": "read_file", "args": {"path": "README.md"}, "model": "pro"},
        {"event": "tool_result", "call_id": "c1", "tool_name": "view_file", "configured_model": "pro", "resolved_model": "inherit", "success": True},
        {"event": "tool_call", "call_id": "c3", "tool_name": "grep_search", "args": {"Query": "a"}, "model": "inherit"},
        {"event": "tool_result", "call_id": "c2", "tool_name": "read_file", "resolved_model": "flash_lite", "success": True},
        {"event": "tool_call", "call_id": "c4", "tool_name": "grep_search", "args": {"Query": "b"}, "model": "inherit"},
        {"event": "tool_result", "call_id": "c4", "tool_name": "grep_search", "model": "flash", "success": True},
        {"event": "tool_call", "call_id": "c5", "tool_name": "grep_search", "args": {"Query": "c"}, "model": "inherit"},
    ]

    brain_tasks = tmp_path / "brain_tasks_result_updates"
    (brain_tasks / ".system_generated" / "tasks").mkdir(parents=True)
    (brain_tasks / ".system_generated" / "tasks" / "task-1.log").write_text(
        "\n".join("[TELEMETRY] [TASK 1] " + json.dumps(ev) for ev in lines) + "\n",
        encoding="utf-8",
    )
    task_calls = [e for e in ingest_brain_dir(brain_tasks, default_model="pro") if e.event_kind == "tool_call"]
    assert [(c.arguments.get("Query"), c.resolved_model) for c in task_calls[2:]] == [
        ("a", "pro"),
        ("b", "flash_lite"),
        ("c", "flash"),
    ]

    subproc_script = tmp_path / "emit_result_updates.py"
    subproc_script.write_text(
        "import json\n"
        f"for ev in {lines!r}:\n"
        "    print('[TELEMETRY] ' + json.dumps(ev))\n",
        encoding="utf-8",
    )
    spec = {
        "run_id": "result-updates-subproc",
        "constant_model": "pro",
        "trials": 1,
        "tasks": [{"id": "t1", "prompt": "Check readme.", "workspace_files": {"README.md": "# Hi\n"}}],
        "arms": [{"label": "ctrl", "kind": "control", "overlay_files": {}}],
    }
    summary = OverlayEvalRunner().run_matrix(
        spec,
        tmp_path / "out_subproc",
        executor_cmd=f"{sys.executable} {subproc_script}",
    )
    subproc_events = [
        ToolTraceEvent.from_dict(json.loads(line))
        for line in Path(summary["cells"][0]["trace_path"]).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    subproc_calls = [e for e in subproc_events if e.event_kind == "tool_call"]
    assert [(c.arguments.get("Query"), c.resolved_model) for c in subproc_calls[2:]] == [
        ("a", "pro"),
        ("b", "flash_lite"),
        ("c", "flash"),
    ]


def test_extract_child_conversation_ids_ignores_prose_and_prefers_explicit_fields(tmp_path: Path) -> None:
    brain_tr = tmp_path / "brain_prose_ids"
    (brain_tr / ".system_generated" / "logs").mkdir(parents=True)
    mixed_output = (
        "Previously reviewed conversation://stale-url-1.\n"
        + json.dumps(
            {
                "subagents": [
                    {
                        "conversationId": "conv-real-1",
                        "prompt": "Ignore conversation://inside-prompt",
                        "summary": "conversationId: fake-summary",
                    },
                    {
                        "conversationId": "conv-real-2",
                        "error": "Ignore conversation://inside-error",
                    },
                ],
                "message": "See conversation://inside-message",
            },
            indent=2,
        )
    )
    (brain_tr / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-10T22:00:00Z",
                        "model": "pro",
                        "tool_calls": [
                            {
                                "id": "sub_1",
                                "name": "invoke_subagent",
                                "args": {
                                    "Subagents": [
                                        {"TypeName": "research", "Role": "Explorer", "Model": "flash"},
                                        {"TypeName": "poteto-agent", "Role": "Worker", "Model": "pro"},
                                    ]
                                },
                            },
                            {
                                "id": "sub_2",
                                "name": "invoke_subagent",
                                "args": {
                                    "Subagents": [
                                        {"TypeName": "research", "Role": "DirectRole", "Model": "flash"},
                                    ]
                                },
                            },
                            {
                                "id": "sub_3",
                                "name": "invoke_subagent",
                                "args": {
                                    "Subagents": [
                                        {"TypeName": "research", "Role": "UrlFallbackRole", "Model": "flash"},
                                    ]
                                },
                            },
                        ],
                    }
                ),
                json.dumps(
                    {
                        "type": "TOOL_RESPONSE",
                        "created_at": "2026-12-10T22:00:01Z",
                        "tool_name": "invoke_subagent",
                        "call_id": "sub_1",
                        "output": mixed_output,
                        "message": "conversation://top-msg",
                        "error": "conversation://top-err",
                        "summary": "conversationId: fake-top-summary",
                        "success": True,
                    }
                ),
                json.dumps(
                    {
                        "type": "TOOL_RESPONSE",
                        "created_at": "2026-12-10T22:00:02Z",
                        "tool_name": "invoke_subagent",
                        "call_id": "sub_2",
                        "output": {
                            "conversationId": "conv-direct-1",
                            "output": "Prose mentioning conversation://stale-direct",
                            "prompt": "conversationId: fake-direct-prompt",
                        },
                        "success": True,
                    }
                ),
                json.dumps(
                    {
                        "type": "TOOL_RESPONSE",
                        "created_at": "2026-12-10T22:00:03Z",
                        "tool_name": "invoke_subagent",
                        "call_id": "sub_3",
                        "output": "Started child at conversation://conv-url-only",
                        "success": True,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    for cid, tool in (
        ("conv-real-1", "view_file"),
        ("conv-real-2", "read_file"),
        ("conv-direct-1", "grep_search"),
        ("conv-url-only", "view_file"),
    ):
        cdir = brain_tr / "subagents" / cid / ".system_generated" / "logs"
        cdir.mkdir(parents=True)
        (cdir / "transcript.jsonl").write_text(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-10T22:01:00Z",
                    "tool_calls": [{"id": f"call_{cid}", "name": tool, "args": {"path": "README.md", "AbsolutePath": "README.md", "Query": "x"}}],
                }
            )
            + "\n",
            encoding="utf-8",
        )

    events = ingest_brain_dir(brain_tr, default_model="")
    spawns = {e.agent_id: e for e in events if e.event_kind == "subagent_spawn"}
    assert set(spawns) == {"conv-real-1", "conv-real-2", "conv-direct-1", "conv-url-only"}
    assert (spawns["conv-real-1"].role, spawns["conv-real-1"].resolved_model) == ("Explorer", "flash")
    assert (spawns["conv-real-2"].role, spawns["conv-real-2"].resolved_model) == ("Worker", "pro")
    assert (spawns["conv-direct-1"].role, spawns["conv-direct-1"].resolved_model) == ("DirectRole", "flash")
    assert (spawns["conv-url-only"].role, spawns["conv-url-only"].resolved_model) == ("UrlFallbackRole", "flash")

    calls = {e.agent_id: e for e in events if e.event_kind == "tool_call" and e.depth >= 1}
    assert (calls["conv-real-1"].role, calls["conv-real-1"].resolved_model) == ("Explorer", "flash")
    assert (calls["conv-real-2"].role, calls["conv-real-2"].resolved_model) == ("Worker", "pro")
    assert (calls["conv-direct-1"].role, calls["conv-direct-1"].resolved_model) == ("DirectRole", "flash")
    assert (calls["conv-url-only"].role, calls["conv-url-only"].resolved_model) == ("UrlFallbackRole", "flash")


def test_sdk_hooks_extract_model_inherit_and_link_child_spawns(tmp_path: Path) -> None:
    trace_path = tmp_path / "sdk_hooks.jsonl"
    rec = SubagentTraceRecorder(trace_path=trace_path, expected_model="pro")
    hooks = rec.create_sdk_hooks()
    before = hooks["before_tool_call"]
    after = hooks["after_tool_call"]

    call_flash = before({"id": "m1", "name": "view_file", "model": "flash", "args": {"AbsolutePath": "a.py"}})
    res_flash = after({"id": "m1", "name": "view_file", "resolved_model": "inherit", "output": "ok"})
    assert call_flash.configured_model == "flash"
    assert call_flash.resolved_model == "flash"
    assert res_flash.resolved_model == "flash"

    before(
        {
            "id": "sub1",
            "name": "invoke_subagent",
            "model": "pro",
            "args": {"Subagents": [{"TypeName": "research", "Role": "Scout", "Model": "flash"}]},
        }
    )
    after({"id": "sub1", "name": "invoke_subagent", "result": {"conversationId": "conv-hook-1"}})

    child_call = before(
        {
            "id": "c1",
            "name": "read_file",
            "agent_id": "conv-hook-1",
            "model": "inherit",
            "args": {"path": "b.py"},
        }
    )
    assert child_call.parent_agent_id == "root"
    assert child_call.depth == 1
    assert child_call.role == "Scout"
    assert child_call.resolved_model == "flash"

    events = rec.read_events()
    spawns = [e for e in events if e.event_kind == "subagent_spawn"]
    assert [s.agent_id for s in spawns] == ["conv-hook-1"]
    assert verify_constant_model_routing(events, "pro")


def test_run_subprocess_cell_links_invoke_subagent_conversation_id(tmp_path: Path) -> None:
    telemetry_lines = [
        {
            "event": "tool_call",
            "call_id": "sp1",
            "tool_name": "invoke_subagent",
            "model": "pro",
            "args": {"Subagents": [{"TypeName": "research", "Role": "SubWorker", "Model": "flash"}]},
        },
        {
            "event": "tool_result",
            "call_id": "sp1",
            "tool_name": "invoke_subagent",
            "output": {"conversationId": "conv-subproc-9"},
            "success": True,
        },
        {
            "event": "tool_call",
            "call_id": "ch1",
            "agent_id": "conv-subproc-9",
            "tool_name": "view_file",
            "model": "inherit",
            "args": {"AbsolutePath": "README.md"},
        },
    ]
    subproc_script = tmp_path / "emit_linked_subagent.py"
    subproc_script.write_text(
        "import json\n"
        f"for ev in {telemetry_lines!r}:\n"
        "    print('[TELEMETRY] ' + json.dumps(ev))\n",
        encoding="utf-8",
    )
    spec = {
        "run_id": "subproc-link",
        "constant_model": "pro",
        "trials": 1,
        "tasks": [{"id": "t1", "prompt": "Check readme.", "workspace_files": {"README.md": "# Hi\n"}}],
        "arms": [{"label": "ctrl", "kind": "control", "overlay_files": {}}],
    }
    summary = OverlayEvalRunner().run_matrix(
        spec,
        tmp_path / "out_link",
        executor_cmd=f"{sys.executable} {subproc_script}",
    )
    assert summary["model_routing_ok"] is False
    events = [
        ToolTraceEvent.from_dict(json.loads(line))
        for line in Path(summary["cells"][0]["trace_path"]).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    spawns = [e for e in events if e.event_kind == "subagent_spawn"]
    assert [s.agent_id for s in spawns] == ["conv-subproc-9"]
    child_calls = [e for e in events if e.event_kind == "tool_call" and e.agent_id == "conv-subproc-9"]
    assert len(child_calls) == 1
    assert (child_calls[0].parent_agent_id, child_calls[0].depth, child_calls[0].role, child_calls[0].resolved_model) == (
        "root",
        1,
        "SubWorker",
        "flash",
    )


def test_run_matrix_cleans_workspace_on_rerun_and_confines_paths(tmp_path: Path) -> None:
    spec_dir = tmp_path / "spec_dir"
    (spec_dir / "fixtures").mkdir(parents=True)
    (spec_dir / "fixtures" / "overlay.md").write_text("# Fixture Overlay\n", encoding="utf-8")

    spec = {
        "run_id": "clean-rerun",
        "constant_model": "pro",
        "trials": 1,
        "tasks": [
            {
                "id": "t1",
                "prompt": "Check files.",
                "workspace_files": {"literal.txt": "/etc/hosts"},
            }
        ],
        "arms": [
            {
                "label": "treat",
                "kind": "treatment",
                "overlay_files": {"skills/guide/SKILL.md": {"source_path": "fixtures/overlay.md"}},
            }
        ],
    }
    spec_path = spec_dir / "matrix.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    out_dir = tmp_path / "out"

    def noop_exec(cell: CellContext) -> bool:
        (cell.workspace_dir / "stale.txt").write_text("leftover", encoding="utf-8")
        return True

    OverlayEvalRunner().run_matrix(spec_path, out_dir, executor=noop_exec)
    ws = out_dir / "cells" / "treat__t1__r1" / "treat-t1-r1"
    assert (ws / "literal.txt").read_text(encoding="utf-8") == "/etc/hosts"
    assert (ws / "skills" / "guide" / "SKILL.md").read_text(encoding="utf-8") == "# Fixture Overlay\n"
    assert (ws / "stale.txt").is_file()

    def check_clean_exec(cell: CellContext) -> bool:
        assert not (cell.workspace_dir / "stale.txt").exists()
        return True

    OverlayEvalRunner().run_matrix(spec_path, out_dir, executor=check_clean_exec)
    assert not (ws / "stale.txt").exists()

    for bad_label in ("../escape", ".", "bad/name", "bad\\name"):
        bad_spec = {
            "run_id": "bad",
            "constant_model": "pro",
            "trials": 1,
            "tasks": [{"id": "t1", "prompt": "Check."}],
            "arms": [{"label": bad_label, "kind": "control"}],
        }
        with pytest.raises(ValueError):
            OverlayEvalRunner().run_matrix(bad_spec, tmp_path / "out_bad_label", executor=check_clean_exec)

    for bad_task in ("../escape", "..", "a/b"):
        bad_spec = {
            "run_id": "bad",
            "constant_model": "pro",
            "trials": 1,
            "tasks": [{"id": bad_task, "prompt": "Check."}],
            "arms": [{"label": "ctrl", "kind": "control"}],
        }
        with pytest.raises(ValueError):
            OverlayEvalRunner().run_matrix(bad_spec, tmp_path / "out_bad_task", executor=check_clean_exec)

    for bad_src in ({"source_path": "../../etc/hosts"}, "file:///etc/hosts"):
        bad_src_spec = spec_dir / "bad_src.json"
        bad_src_spec.write_text(
            json.dumps(
                {
                    "run_id": "bad-src",
                    "constant_model": "pro",
                    "trials": 1,
                    "tasks": [{"id": "t1", "prompt": "Check.", "workspace_files": {"leak.txt": bad_src}}],
                    "arms": [{"label": "ctrl", "kind": "control"}],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError):
            OverlayEvalRunner().run_matrix(bad_src_spec, tmp_path / "out_bad_src", executor=check_clean_exec)


def test_overlay_eval_runner_evicts_foreign_sibling_and_win_compat_modules() -> None:
    saved_modules = dict(sys.modules)
    saved_path = list(sys.path)
    fake_schema = types.ModuleType("_overlay_trace_schema")
    fake_schema.__file__ = "/tmp/foreign/_overlay_trace_schema.py"
    fake_win_compat = types.ModuleType("tools.guardrails.win_compat")
    fake_win_compat.__file__ = "/tmp/foreign/tools/guardrails/win_compat.py"
    try:
        sys.modules["_overlay_trace_schema"] = fake_schema
        sys.modules["tools.guardrails.win_compat"] = fake_win_compat
        spec = importlib.util.spec_from_file_location("overlay_eval_runner_foreign_test", SCRIPT_PATH)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)

        loaded_schema = sys.modules.get("_overlay_trace_schema")
        loaded_win_compat = sys.modules.get("tools.guardrails.win_compat")
        assert loaded_schema is not None and loaded_schema is not fake_schema
        assert loaded_win_compat is not None and loaded_win_compat is not fake_win_compat
        assert Path(loaded_schema.__file__).resolve() == (REPO_ROOT / "scripts" / "_overlay_trace_schema.py").resolve()
        assert Path(loaded_win_compat.__file__).resolve() == (
            REPO_ROOT / "tools" / "guardrails" / "win_compat.py"
        ).resolve()
    finally:
        sys.modules.clear()
        sys.modules.update(saved_modules)
        sys.path[:] = saved_path
