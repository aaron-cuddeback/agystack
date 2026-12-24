#!/usr/bin/env python3
"""Constant-model overlay evaluation runner and subagent tool-trace recorder."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import threading
from typing import Any, Callable, Literal, Mapping, Sequence
import uuid

_SCRIPTS_DIR_PATH = Path(__file__).resolve().parent
_SCRIPTS_DIR = str(_SCRIPTS_DIR_PATH)
_REPO_ROOT_PATH = _SCRIPTS_DIR_PATH.parent
_REPO_ROOT = str(_REPO_ROOT_PATH)
_SIBLING_MODULES = (
    "_overlay_trace_schema",
    "_overlay_sdk_hooks",
    "_overlay_telemetry_ingest",
    "_overlay_transcript_ingest",
    "_overlay_routing_verify",
)
for _mod_name in _SIBLING_MODULES:
    _loaded = sys.modules.get(_mod_name)
    if _loaded is not None:
        _loaded_file = getattr(_loaded, "__file__", None)
        _same_dir = False
        if isinstance(_loaded_file, str) and bool(_loaded_file):
            try:
                _same_dir = Path(_loaded_file).resolve().parent == _SCRIPTS_DIR_PATH
            except (OSError, ValueError):
                _same_dir = False
        if not _same_dir:
            sys.modules.pop(_mod_name, None)
if _SCRIPTS_DIR in sys.path:
    sys.path.remove(_SCRIPTS_DIR)
sys.path.insert(0, _SCRIPTS_DIR)
if _REPO_ROOT in sys.path:
    sys.path.remove(_REPO_ROOT)
sys.path.insert(1, _REPO_ROOT)
_wc_loaded = sys.modules.get("tools.guardrails.win_compat")
if _wc_loaded is not None:
    _wc_file = getattr(_wc_loaded, "__file__", None)
    _wc_same_root = False
    if isinstance(_wc_file, str) and bool(_wc_file):
        try:
            _wc_same_root = Path(_wc_file).resolve().is_relative_to(_REPO_ROOT_PATH)
        except (OSError, ValueError):
            _wc_same_root = False
    if not _wc_same_root:
        for _mod_name in ("tools.guardrails.win_compat", "tools.guardrails", "tools"):
            sys.modules.pop(_mod_name, None)

from _overlay_routing_verify import (
    CellContext as CellContext,
    CellExecutor as CellExecutor,
    _forbidden_path_matches as _forbidden_path_matches,
    _has_contiguous_subseq as _has_contiguous_subseq,
    _norm_parts as _norm_parts,
    _norm_posix as _norm_posix,
    _normalize_with_workspace as _normalize_with_workspace,
    _overlay_path_matches as _overlay_path_matches,
    _read_confined_source_file as _read_confined_source_file,
    _validate_cell_label as _validate_cell_label,
    _write_overlay_or_workspace_files as _write_overlay_or_workspace_files,
    verify_constant_model_routing as verify_constant_model_routing,
)
from _overlay_sdk_hooks import (
    build_sdk_hooks,
    emit_subagent_spawns_from_call as _emit_subagent_spawns_impl,
    link_subagent_spawns as _link_subagent_spawns_impl,
)
from _overlay_telemetry_ingest import ingest_subprocess_telemetry
from _overlay_trace_schema import (
    BANNED_BLINDING_TOKENS as BANNED_BLINDING_TOKENS,
    FILE_READ_TOOLS as FILE_READ_TOOLS,
    ArmKind as ArmKind,
    EventKind as EventKind,
    EventStatus as EventStatus,
    ToolTraceEvent as ToolTraceEvent,
    _coerce_arguments,
    _is_inherit_model,
    _normalize_ts,
    _resolve_inherited_model,
    extract_files_opened as extract_files_opened,
    redact_arguments as redact_arguments,
    validate_blinded_arm as validate_blinded_arm,
)
from _overlay_transcript_ingest import ingest_brain_dir as ingest_brain_dir
from tools.guardrails.win_compat import rmtree_force

class SubagentTraceRecorder:
    """Thread-safe recorder for subagent spawns, tool calls, and devbox brain ingestion."""

    def __init__(
        self,
        trace_path: Path | str,
        run_id: str = "run-01",
        arm_label: str = "arm-a",
        trial_id: int = 1,
        expected_model: str = "inherit",
        root_agent_id: str = "root",
        root_role: str = "root",
    ) -> None:
        self.trace_path = Path(trace_path)
        self.run_id = run_id
        self.arm_label = arm_label
        self.trial_id = int(trial_id)
        self.expected_model = expected_model
        self.root_agent_id = root_agent_id
        self.root_role = root_role
        self._lock = threading.Lock()
        self._subagent_seq = 0
        self._root_seed_model = "" if _is_inherit_model(expected_model) else expected_model.strip()
        self._agent_models: dict[str, str] = (
            {root_agent_id: self._root_seed_model} if self._root_seed_model else {}
        )
        self._agent_parents: dict[str, str | None] = {root_agent_id: None}
        self._agent_depths: dict[str, int] = {root_agent_id: 0}
        self._agent_roles: dict[str, str] = {root_agent_id: root_role}

    def _append_event(self, event: ToolTraceEvent) -> ToolTraceEvent:
        line = json.dumps(event.to_dict()) + "\n"
        with self._lock:
            self.trace_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.trace_path, "a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
        return event

    def _next_subagent_index(self) -> int:
        with self._lock:
            self._subagent_seq += 1
            return self._subagent_seq

    def link_subagent_spawns(
        self,
        spawn_entries: Sequence[Mapping[str, Any]],
        cids: Sequence[str],
        *,
        agent_parents: dict[str, str | None] | None = None,
        agent_depths: dict[str, int] | None = None,
        agent_roles: dict[str, str] | None = None,
        agent_resolved_models: dict[str, str] | None = None,
    ) -> None:
        _link_subagent_spawns_impl(
            self,
            spawn_entries,
            cids,
            agent_parents=agent_parents,
            agent_depths=agent_depths,
            agent_roles=agent_roles,
            agent_resolved_models=agent_resolved_models,
        )

    def record_subagent_spawn(
        self,
        agent_id: str,
        parent_agent_id: str | None = None,
        depth: int = 1,
        role: str = "",
        configured_model: str = "",
        resolved_model: str = "",
        tool_name: str = "invoke_subagent",
        arguments: Mapping[str, Any] | None = None,
        status: EventStatus = "spawned",
        duration_ms: float | None = None,
        files_opened: Sequence[str] | None = None,
        ts: str | None = None,
    ) -> ToolTraceEvent:
        clean_args = _coerce_arguments(arguments)
        opened = list(files_opened) if files_opened is not None else extract_files_opened(tool_name, clean_args)
        with self._lock:
            if parent_agent_id is not None or agent_id not in self._agent_parents:
                self._agent_parents[agent_id] = parent_agent_id
            self._agent_depths[agent_id] = int(depth)
            if role:
                self._agent_roles[agent_id] = role
            if resolved_model and not _is_inherit_model(resolved_model):
                self._agent_models[agent_id] = resolved_model
        event = ToolTraceEvent(
            ts=_normalize_ts(ts),
            run_id=self.run_id,
            arm_label=self.arm_label,
            trial_id=self.trial_id,
            agent_id=agent_id,
            parent_agent_id=parent_agent_id,
            depth=int(depth),
            role=role,
            configured_model=configured_model,
            resolved_model=resolved_model,
            event_kind="subagent_spawn",
            tool_name=tool_name,
            arguments=clean_args,
            status=status,
            duration_ms=duration_ms,
            files_opened=opened,
        )
        return self._append_event(event)

    def _record_tool_event(
        self,
        event_kind: Literal["tool_call", "tool_result"],
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        agent_id: str | None = None,
        parent_agent_id: str | None = None,
        depth: int = 0,
        role: str | None = None,
        configured_model: str | None = None,
        resolved_model: str | None = None,
        status: EventStatus = "ok",
        duration_ms: float | None = None,
        files_opened: Sequence[str] | None = None,
        ts: str | None = None,
    ) -> ToolTraceEvent:
        clean_args = _coerce_arguments(arguments)
        effective_agent_id = agent_id or self.root_agent_id
        with self._lock:
            effective_parent_id = (
                parent_agent_id
                if parent_agent_id is not None
                else self._agent_parents.get(effective_agent_id)
            )
            inherited_model = _resolve_inherited_model(
                effective_agent_id,
                effective_parent_id,
                agent_resolved_models=self._agent_models,
                agent_parents=self._agent_parents,
                root_id=self.root_agent_id,
                root_seed_model=self._root_seed_model,
            )
        cfg = configured_model if configured_model is not None else self.expected_model
        if resolved_model is not None and not _is_inherit_model(resolved_model):
            res = resolved_model
        elif resolved_model is not None or cfg == "" or _is_inherit_model(cfg):
            res = inherited_model or (
                self.expected_model
                if (resolved_model is None and (cfg == "" or _is_inherit_model(cfg)))
                else (resolved_model if resolved_model is not None else cfg)
            )
        else:
            res = cfg
        opened = list(files_opened) if files_opened is not None else extract_files_opened(tool_name, clean_args)
        event = ToolTraceEvent(
            ts=_normalize_ts(ts),
            run_id=self.run_id,
            arm_label=self.arm_label,
            trial_id=self.trial_id,
            agent_id=effective_agent_id,
            parent_agent_id=parent_agent_id,
            depth=int(depth),
            role=role if role is not None else self.root_role,
            configured_model=cfg,
            resolved_model=res,
            event_kind=event_kind,
            tool_name=tool_name,
            arguments=clean_args,
            status=status,
            duration_ms=duration_ms,
            files_opened=opened,
        )
        return self._append_event(event)

    def record_tool_call(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        agent_id: str | None = None,
        parent_agent_id: str | None = None,
        depth: int = 0,
        role: str | None = None,
        configured_model: str | None = None,
        resolved_model: str | None = None,
        status: EventStatus = "ok",
        duration_ms: float | None = None,
        files_opened: Sequence[str] | None = None,
        ts: str | None = None,
    ) -> ToolTraceEvent:
        return self._record_tool_event(
            "tool_call",
            tool_name,
            arguments,
            agent_id=agent_id,
            parent_agent_id=parent_agent_id,
            depth=depth,
            role=role,
            configured_model=configured_model,
            resolved_model=resolved_model,
            status=status,
            duration_ms=duration_ms,
            files_opened=files_opened,
            ts=ts,
        )

    def record_tool_result(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        agent_id: str | None = None,
        parent_agent_id: str | None = None,
        depth: int = 0,
        role: str | None = None,
        configured_model: str | None = None,
        resolved_model: str | None = None,
        status: EventStatus = "ok",
        duration_ms: float | None = None,
        files_opened: Sequence[str] | None = None,
        ts: str | None = None,
    ) -> ToolTraceEvent:
        return self._record_tool_event(
            "tool_result",
            tool_name,
            arguments,
            agent_id=agent_id,
            parent_agent_id=parent_agent_id,
            depth=depth,
            role=role,
            configured_model=configured_model,
            resolved_model=resolved_model,
            status=status,
            duration_ms=duration_ms,
            files_opened=files_opened,
            ts=ts,
        )

    def emit_subagent_spawns_from_call(
        self,
        arguments: Mapping[str, Any],
        *,
        parent_agent_id: str | None = None,
        parent_depth: int = 0,
        parent_resolved_model: str | None = None,
        ts: str | None = None,
    ) -> list[ToolTraceEvent]:
        return _emit_subagent_spawns_impl(
            self,
            arguments,
            parent_agent_id=parent_agent_id,
            parent_depth=parent_depth,
            parent_resolved_model=parent_resolved_model,
            ts=ts,
        )

    def read_events(self) -> list[ToolTraceEvent]:
        with self._lock:
            if not self.trace_path.is_file():
                return []
            raw = self.trace_path.read_text(encoding="utf-8")
        events: list[ToolTraceEvent] = []
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            events.append(ToolTraceEvent.from_dict(json.loads(stripped)))
        return events

    def create_sdk_hooks(self) -> dict[str, Callable[..., Any]]:
        """Return before_tool_call and after_tool_call callbacks for agent SDK harnesses."""
        return build_sdk_hooks(self)

    def ingest_brain_dir(self, brain_dir: Path | str, *, default_model: str = "") -> list[ToolTraceEvent]:
        """Ingest session or devbox logs from brain_dir into this recorder's trace_path."""
        events = ingest_brain_dir(
            brain_dir,
            run_id=self.run_id,
            arm_label=self.arm_label,
            trial_id=self.trial_id,
            default_model=default_model,
            root_agent_id=self.root_agent_id,
            root_role=self.root_role,
        )
        for event in events:
            self._append_event(event)
        return events


class OverlayEvalRunner:
    """Runs constant-model paired overlay evaluations with blinding and trace verification."""

    def __init__(
        self,
        *,
        cell_executor: CellExecutor | None = None,
        executor_cmd: str | None = None,
    ) -> None:
        self.cell_executor = cell_executor
        self.executor_cmd = executor_cmd

    def _run_subprocess_cell(self, cell: CellContext, cmd_template: str) -> bool:
        subs = {
            "workspace_dir": shlex.quote(str(cell.workspace_dir)),
            "trace_path": shlex.quote(str(cell.trace_path)),
            "prompt": shlex.quote(cell.prompt),
            "arm_label": shlex.quote(cell.arm_label),
            "task_id": shlex.quote(cell.task_id),
            "trial_id": str(cell.trial_id),
            "constant_model": shlex.quote(cell.constant_model),
            "run_id": shlex.quote(cell.run_id),
        }
        try:
            cmd = cmd_template.format(**subs)
        except KeyError:
            cmd = cmd_template

        env = dict(os.environ)
        env.update(
            {
                "AGY_RUN_ID": cell.run_id,
                "AGY_ARM_LABEL": cell.arm_label,
                "AGY_TASK_ID": cell.task_id,
                "AGY_TRIAL_ID": str(cell.trial_id),
                "AGY_MODEL": cell.constant_model,
                "AGY_WORKSPACE_DIR": str(cell.workspace_dir),
                "AGY_TRACE_PATH": str(cell.trace_path),
                "AGY_PROMPT": cell.prompt,
            }
        )
        if os.name == "nt":
            argv = [os.environ.get("COMSPEC", "cmd.exe"), "/c", cmd]
        elif any(op in cmd for op in ("&&", "||", "|", ";", ">", "<", "$(")):
            argv = [shutil.which("sh") or "/bin/sh", "-c", cmd]
        else:
            argv = shlex.split(cmd)
        proc = subprocess.run(
            argv,
            cwd=str(cell.workspace_dir),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if not cell.trace_path.is_file():
            ingest_subprocess_telemetry(cell, proc.stdout + "\n" + proc.stderr)
        return proc.returncode == 0

    def run_matrix(
        self,
        spec_path: Path | str | Mapping[str, Any],
        out_dir: Path | str,
        *,
        executor: CellExecutor | None = None,
        cell_executor: CellExecutor | None = None,
        executor_cmd: str | None = None,
    ) -> dict[str, Any]:
        spec_dir: Path | None = None
        if isinstance(spec_path, Mapping):
            spec = dict(spec_path)
            default_run_id = f"run-{uuid.uuid4().hex[:8]}"
        else:
            p = Path(spec_path)
            spec_dir = p.parent
            spec = json.loads(p.read_text(encoding="utf-8"))
            default_run_id = p.stem

        run_id = str(spec.get("run_id") or default_run_id)
        constant_model = str(spec.get("constant_model") or "").strip()
        if not constant_model:
            raise ValueError("Spec missing non-empty 'constant_model'")

        trials = int(spec.get("trials", 1))
        if trials < 1:
            raise ValueError(f"'trials' must be >= 1, got {trials}")

        tasks = list(spec.get("tasks") or [])
        arms = list(spec.get("arms") or [])
        if not tasks or not arms:
            raise ValueError("Spec must define non-empty 'tasks' and 'arms'")

        global_forbidden = [str(x) for x in spec.get("forbidden_paths", [".git"])]
        out_root = Path(out_dir).expanduser().resolve()
        out_root.mkdir(parents=True, exist_ok=True)
        cells_root = out_root / "cells"
        cells_root.mkdir(parents=True, exist_ok=True)

        active_executor = executor or cell_executor or self.cell_executor
        active_cmd = executor_cmd or self.executor_cmd or spec.get("executor_cmd")

        cells_root_resolved = cells_root.resolve()
        planned_cells: list[dict[str, Any]] = []
        for task_idx, raw_task in enumerate(tasks):
            if isinstance(raw_task, str):
                task_id = f"task-{task_idx + 1}"
                prompt = raw_task
                workspace_files: dict[str, Any] = {}
            else:
                if "id" in raw_task:
                    raw_task_id = raw_task["id"]
                elif "task_id" in raw_task:
                    raw_task_id = raw_task["task_id"]
                else:
                    raw_task_id = f"task-{task_idx + 1}"
                task_id = _validate_cell_label(
                    f"task-{task_idx + 1}" if raw_task_id is None else raw_task_id,
                    "task_id",
                )
                prompt = str(raw_task.get("prompt") or "")
                workspace_files = dict(raw_task.get("workspace_files") or {})

            for arm in arms:
                arm_label = _validate_cell_label(arm.get("label"), "arm_label")
                arm_kind: ArmKind = arm.get("kind", "control")
                if arm_kind not in ("control", "treatment"):
                    raise ValueError(f"Invalid arm kind {arm_kind!r}; expected 'control' or 'treatment'")
                overlay_files = dict(arm.get("overlay_files") or {})
                explicit_overlay_paths = arm.get("overlay_paths")

                for trial_id in range(1, trials + 1):
                    slug = f"{arm_label}__{task_id}__r{trial_id}"
                    cell_dir = (cells_root_resolved / slug).resolve()
                    if not cell_dir.is_relative_to(cells_root_resolved) or cell_dir == cells_root_resolved:
                        raise ValueError(f"Cell directory escapes cells_root: {slug!r}")
                    ws_name = f"{arm_label}-{task_id}-r{trial_id}"
                    workspace_dir = (cell_dir / ws_name).resolve()
                    if not workspace_dir.is_relative_to(cell_dir) or workspace_dir == cell_dir:
                        raise ValueError(f"Workspace directory escapes cell_dir: {ws_name!r}")
                    if workspace_dir.exists():
                        rmtree_force(workspace_dir)
                    workspace_dir.mkdir(parents=True, exist_ok=True)
                    trace_path = cell_dir / "tool_trace.jsonl"
                    if trace_path.exists():
                        trace_path.unlink()

                    _write_overlay_or_workspace_files(workspace_dir, workspace_files, spec_dir)
                    written_overlays = _write_overlay_or_workspace_files(workspace_dir, overlay_files, spec_dir)

                    if explicit_overlay_paths is not None:
                        overlay_paths = tuple(str(x) for x in explicit_overlay_paths)
                    elif arm_kind == "treatment":
                        overlay_paths = tuple(written_overlays)
                    else:
                        overlay_paths = ()

                    violations = validate_blinded_arm(
                        arm_label=arm_label,
                        prompt=prompt,
                        workspace_dir=workspace_dir,
                    )
                    if violations:
                        raise ValueError("Blinding validation failed: " + "; ".join(violations))

                    planned_cells.append(
                        {
                            "task_id": task_id,
                            "prompt": prompt,
                            "arm_label": arm_label,
                            "arm_kind": arm_kind,
                            "trial_id": trial_id,
                            "workspace_dir": workspace_dir,
                            "trace_path": trace_path,
                            "overlay_paths": overlay_paths,
                        }
                    )

        all_events: list[ToolTraceEvent] = []
        cell_reports: list[dict[str, Any]] = []
        all_workspaces = [c["workspace_dir"] for c in planned_cells]

        for item in planned_cells:
            sibling_dirs = [str(ws) for ws in all_workspaces if ws != item["workspace_dir"]]
            forbidden_paths = tuple([*global_forbidden, *sibling_dirs])
            recorder = SubagentTraceRecorder(
                trace_path=item["trace_path"],
                run_id=run_id,
                arm_label=item["arm_label"],
                trial_id=item["trial_id"],
                expected_model=constant_model,
            )
            ctx = CellContext(
                run_id=run_id,
                task_id=item["task_id"],
                prompt=item["prompt"],
                arm_label=item["arm_label"],
                arm_kind=item["arm_kind"],
                trial_id=item["trial_id"],
                constant_model=constant_model,
                workspace_dir=item["workspace_dir"],
                trace_path=item["trace_path"],
                recorder=recorder,
                overlay_paths=item["overlay_paths"],
                forbidden_paths=forbidden_paths,
            )

            completed = False
            error_msg: str | None = None
            try:
                if active_executor is not None:
                    res = active_executor(ctx)
                    if isinstance(res, Mapping):
                        if "brain_dir" in res and not item["trace_path"].is_file():
                            recorder.ingest_brain_dir(res["brain_dir"])
                        completed = bool(res.get("completed", True))
                    elif isinstance(res, bool):
                        completed = res
                    else:
                        completed = True
                elif active_cmd:
                    completed = self._run_subprocess_cell(ctx, str(active_cmd))
                else:
                    completed = False
            except Exception as exc:
                completed = False
                error_msg = str(exc)

            cell_events = recorder.read_events()
            all_events.extend(cell_events)
            verification = verify_constant_model_routing(
                cell_events,
                expected_model=constant_model,
                overlay_paths=item["overlay_paths"],
                forbidden_paths=forbidden_paths,
                workspace_dir=item["workspace_dir"],
            )
            adherent = completed and verification["ok"]

            cell_reports.append(
                {
                    "run_id": run_id,
                    "task_id": item["task_id"],
                    "arm_label": item["arm_label"],
                    "arm_kind": item["arm_kind"],
                    "trial_id": item["trial_id"],
                    "completed": completed,
                    "adherent": adherent,
                    "error": error_msg,
                    "workspace_dir": str(item["workspace_dir"]),
                    "trace_path": str(item["trace_path"]),
                    "verification": verification,
                }
            )

        agg_trace_path = out_root / "tool_trace.jsonl"
        agg_trace_path.write_text(
            "".join(json.dumps(ev.to_dict()) + "\n" for ev in all_events),
            encoding="utf-8",
        )

        arm_breakdown: dict[str, dict[str, Any]] = {}
        for report in cell_reports:
            lbl = report["arm_label"]
            bucket = arm_breakdown.setdefault(
                lbl,
                {
                    "kind": report["arm_kind"],
                    "assigned": 0,
                    "completed": 0,
                    "adherent": 0,
                    "overlay_opened_count": 0,
                    "model_mismatch_count": 0,
                    "contamination_count": 0,
                },
            )
            bucket["assigned"] += 1
            if report["completed"]:
                bucket["completed"] += 1
            if report["adherent"]:
                bucket["adherent"] += 1
            v = report["verification"]
            if v["overlay_opened"]:
                bucket["overlay_opened_count"] += 1
            if report["completed"] or v["total_events"] > 0:
                bucket["model_mismatch_count"] += len(v["model_mismatches"])
            bucket["contamination_count"] += len(v["contamination_hits"])

        completed_cells = sum(1 for c in cell_reports if c["completed"])
        summary = {
            "run_id": run_id,
            "constant_model": constant_model,
            "assigned_cells": len(cell_reports),
            "completed_cells": completed_cells,
            "adherent_cells": sum(1 for c in cell_reports if c["adherent"]),
            "model_routing_ok": completed_cells > 0
            and all(
                not c["verification"]["model_mismatches"]
                for c in cell_reports
                if c["completed"] or c["verification"]["total_events"] > 0
            ),
            "contamination_free": all(not c["verification"]["contamination_hits"] for c in cell_reports),
            "trace_path": str(agg_trace_path),
            "arms": arm_breakdown,
            "cells": cell_reports,
        }
        summary_path = out_root / "eval_summary.json"
        summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        return summary


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Constant-model overlay evaluation runner and subagent trace extractor.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run a constant-model overlay evaluation matrix.")
    run_p.add_argument("--spec", required=True, help="Path to evaluation spec JSON.")
    run_p.add_argument("--out-dir", required=True, help="Output directory for traces and summary.")
    run_p.add_argument("--executor-cmd", default=None, help="Optional shell command template per cell.")

    ext_p = sub.add_parser("extract-trace", help="Extract tool_trace.jsonl from a brain directory.")
    ext_p.add_argument("--brain-dir", required=True, help="Path to brain conversation directory.")
    ext_p.add_argument("--out", required=True, help="Destination tool_trace.jsonl path.")
    ext_p.add_argument("--expect-model", default=None, help="Expected constant model tier to verify.")
    ext_p.add_argument(
        "--default-model",
        default="",
        help="Optional known host root session model when logs omit model fields.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "run":
        runner = OverlayEvalRunner(executor_cmd=args.executor_cmd)
        summary = runner.run_matrix(spec_path=args.spec, out_dir=args.out_dir)
        print(json.dumps(summary, indent=2))
        return 0

    if args.command == "extract-trace":
        try:
            events = ingest_brain_dir(
                args.brain_dir,
                default_model=args.default_model,
                trace_path=args.out,
            )
        except (FileNotFoundError, NotADirectoryError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.expect_model:
            report = verify_constant_model_routing(events, expected_model=args.expect_model)
            report["out"] = str(args.out)
            print(json.dumps(report, indent=2))
            return 0 if report["ok"] else 1

        summary = {
            "brain_dir": str(args.brain_dir),
            "out": str(args.out),
            "total_events": len(events),
            "subagent_spawns": sum(1 for ev in events if ev.event_kind == "subagent_spawn"),
        }
        print(json.dumps(summary, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
