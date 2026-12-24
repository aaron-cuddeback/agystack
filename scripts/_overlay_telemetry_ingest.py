#!/usr/bin/env python3

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Callable, Mapping

from _overlay_trace_schema import (
    _AGENT_ID_TOKEN_RE,
    _TELEMETRY_LINE_RE,
    _TSV_SUBAGENT_DECISION_RE,
    _TSV_SUBAGENT_PHASES,
    EventStatus,
    ToolTraceEvent,
    _InFlightCallTracker,
    _coerce_arguments,
    _extract_child_conversation_ids,
    _extract_raw_model_fields,
    _extract_result_payload,
    _extract_tsv_model_hint,
    _is_inherit_model,
    _normalize_subagent_entries,
    _normalize_ts,
    _paired_result_model,
    _resolve_agent_event_model,
    _resolve_inherited_model,
    _resolve_spawn_lineage,
    extract_files_opened,
)


def ingest_task_logs(
    current_dir: Path,
    *,
    agent_id: str,
    parent_agent_id: str | None,
    depth: int,
    role: str,
    configured_model: str,
    resolved_model: str,
    resolved_run_id: str,
    arm_label: str,
    trial_id: int,
    events: list[ToolTraceEvent],
    record_invoke_subagent_spawns: Callable[..., None],
    link_invoke_subagent_result: Callable[..., None],
    record_explicit_subagent_spawn: Callable[..., None],
) -> None:
    tasks_dir = current_dir / ".system_generated" / "tasks"
    if tasks_dir.is_dir():
        in_flight = _InFlightCallTracker()
        seed_model = "" if (not resolved_model or _is_inherit_model(resolved_model)) else resolved_model
        agent_resolved_models: dict[str, str] = {}
        agent_parents: dict[str, str | None] = {agent_id: parent_agent_id}
        agent_depths: dict[str, int] = {agent_id: depth}
        if parent_agent_id is not None and depth > 0:
            agent_depths[parent_agent_id] = depth - 1

        def _resolve_task_event_model(
            target_id: str,
            parent_id: str | None,
            *,
            cfg_val: str,
            res_val: str,
        ) -> tuple[str, str]:
            return _resolve_agent_event_model(
                target_id,
                parent_id,
                cfg_val=cfg_val,
                res_val=res_val,
                configured_model=configured_model,
                resolved_model=resolved_model,
                agent_resolved_models=agent_resolved_models,
                agent_parents=agent_parents,
                root_id=agent_id,
                root_seed_model=seed_model,
            )

        for log_file in sorted(tasks_dir.glob("task-*.log")):
            task_agent_id = f"{agent_id}:{log_file.stem}" if depth == 0 else agent_id
            for raw_line in log_file.read_text(encoding="utf-8", errors="replace").splitlines():
                m = _TELEMETRY_LINE_RE.search(raw_line.strip())
                if not m:
                    continue
                raw_task_idx, json_str = m.group(1), m.group(2)
                try:
                    payload = json.loads(json_str)
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, Mapping):
                    continue

                ev_type = str(payload.get("event") or payload.get("type") or "").lower()
                ts = _normalize_ts(payload.get("timestamp") or payload.get("ts"))
                has_explicit_agent = payload.get("agent_id") not in (None, "")
                default_agent = (
                    f"{agent_id}:task-{raw_task_idx}"
                    if (depth == 0 and raw_task_idx is not None)
                    else task_agent_id
                )
                ev_agent_id = str(payload["agent_id"]) if has_explicit_agent else default_agent
                if "parent_agent_id" in payload:
                    ev_parent = payload["parent_agent_id"]
                elif ev_agent_id in agent_parents and (has_explicit_agent or ev_agent_id != default_agent):
                    ev_parent = agent_parents[ev_agent_id]
                else:
                    ev_parent = parent_agent_id
                ev_depth = (
                    int(payload["depth"])
                    if "depth" in payload and payload.get("depth") is not None
                    else agent_depths.get(ev_agent_id, depth)
                )
                ev_role = str(
                    payload.get("role")
                    or (role if depth > 0 else (f"task-{raw_task_idx}" if raw_task_idx else role))
                )
                raw_cfg, raw_res = _extract_raw_model_fields(payload)
                args = _coerce_arguments(
                    payload.get("args")
                    if "args" in payload
                    else payload.get("tool_args", payload.get("arguments"))
                )

                if ev_type in ("tool_call",):
                    tool_name = str(payload.get("tool_name") or "tool")
                    call_id = str(payload.get("call_id") or "")
                    ev_parent_str = str(ev_parent) if ev_parent is not None else None
                    ev_cfg, ev_res = _resolve_task_event_model(
                        ev_agent_id,
                        ev_parent_str,
                        cfg_val=raw_cfg,
                        res_val=raw_res,
                    )
                    if ev_parent_str is not None:
                        agent_parents[ev_agent_id] = ev_parent_str
                    elif ev_agent_id not in agent_parents and ev_agent_id != agent_id:
                        agent_parents[ev_agent_id] = agent_id
                    agent_depths[ev_agent_id] = ev_depth
                    if ev_res and not _is_inherit_model(ev_res):
                        agent_resolved_models[ev_agent_id] = ev_res
                    recorded_entry = in_flight.record(
                        call_id=call_id,
                        tool_name=tool_name,
                        agent_id=ev_agent_id,
                        parent_agent_id=ev_parent_str,
                        depth=ev_depth,
                        role=ev_role,
                        configured_model=ev_cfg,
                        resolved_model=ev_res,
                        arguments=args,
                    )
                    events.append(
                        ToolTraceEvent(
                            ts=ts,
                            run_id=resolved_run_id,
                            arm_label=arm_label,
                            trial_id=trial_id,
                            agent_id=ev_agent_id,
                            parent_agent_id=ev_parent_str,
                            depth=ev_depth,
                            role=ev_role,
                            configured_model=ev_cfg,
                            resolved_model=ev_res,
                            event_kind="tool_call",
                            tool_name=tool_name,
                            arguments=args,
                            status="ok",
                            duration_ms=None,
                            files_opened=extract_files_opened(tool_name, args),
                        )
                    )
                    if tool_name == "invoke_subagent":
                        record_invoke_subagent_spawns(
                            recorded_entry,
                            args=args,
                            caller_agent_id=ev_agent_id,
                            caller_depth=ev_depth,
                            caller_res_model=ev_res,
                            ts=ts,
                            parents_map=agent_parents,
                            depths_map=agent_depths,
                            resolved_models_map=agent_resolved_models,
                        )

                elif ev_type in ("tool_result", "tool_response"):
                    raw_tool_name = str(payload.get("tool_name") or "")
                    call_id = str(payload.get("call_id") or "")
                    matched = in_flight.pop_match(
                        call_id=call_id,
                        tool_name=raw_tool_name or "tool",
                        agent_id=ev_agent_id,
                    )
                    tool_name = raw_tool_name or (matched["tool_name"] if matched is not None else "tool")
                    if matched is not None:
                        if not has_explicit_agent:
                            ev_agent_id = matched["agent_id"]
                        if "parent_agent_id" not in payload:
                            ev_parent = matched["parent_agent_id"]
                        if "depth" not in payload or payload.get("depth") is None:
                            ev_depth = matched["depth"]
                        if payload.get("role") in (None, ""):
                            ev_role = matched["role"]
                        if not args:
                            args = matched["arguments"]
                    ev_parent_str = str(ev_parent) if ev_parent is not None else None
                    if not raw_cfg and not raw_res and matched is not None:
                        ev_cfg = matched["configured_model"]
                        ev_res = matched["resolved_model"]
                    elif paired_res := _paired_result_model(matched, raw_cfg, raw_res):
                        ev_cfg = (
                            raw_cfg
                            or (raw_res if _is_inherit_model(raw_res) else "")
                            or configured_model
                        )
                        ev_res = paired_res
                    else:
                        ev_cfg, ev_res = _resolve_task_event_model(
                            ev_agent_id,
                            ev_parent_str,
                            cfg_val=raw_cfg,
                            res_val=raw_res,
                        )
                    if (raw_res and not _is_inherit_model(raw_res)) or (
                        not raw_res and raw_cfg and not _is_inherit_model(raw_cfg)
                    ):
                        agent_resolved_models[ev_agent_id] = ev_res
                    success = payload.get("success", True)
                    dur_ms = payload.get("duration_ms")
                    if dur_ms is None and payload.get("duration_s") is not None:
                        dur_ms = float(payload["duration_s"]) * 1000.0
                    events.append(
                        ToolTraceEvent(
                            ts=ts,
                            run_id=resolved_run_id,
                            arm_label=arm_label,
                            trial_id=trial_id,
                            agent_id=ev_agent_id,
                            parent_agent_id=ev_parent_str,
                            depth=ev_depth,
                            role=ev_role,
                            configured_model=ev_cfg,
                            resolved_model=ev_res,
                            event_kind="tool_result",
                            tool_name=tool_name,
                            arguments=args,
                            status="ok" if bool(success) else "error",
                            duration_ms=float(dur_ms) if dur_ms is not None else None,
                            files_opened=extract_files_opened(tool_name, args),
                        )
                    )
                    if tool_name == "invoke_subagent":
                        link_invoke_subagent_result(
                            matched,
                            payload,
                            parents_map=agent_parents,
                            depths_map=agent_depths,
                            resolved_models_map=agent_resolved_models,
                        )

                elif ev_type == "subagent_spawn":
                    record_explicit_subagent_spawn(
                        payload,
                        ts=ts,
                        raw_cfg=raw_cfg,
                        raw_res=raw_res,
                        default_parent_when_anonymous=default_agent,
                        parents_map=agent_parents,
                        depths_map=agent_depths,
                        resolved_models_map=agent_resolved_models,
                        seed_val=seed_model,
                    )


def ingest_decisions_tsv(
    current_dir: Path,
    *,
    agent_id: str,
    depth: int,
    configured_model: str,
    resolved_model: str,
    resolved_run_id: str,
    arm_label: str,
    trial_id: int,
    events: list[ToolTraceEvent],
    discovered_children: list[str],
    child_spawn_meta: dict[str, dict[str, Any]],
) -> None:
    decisions_path = current_dir / "decisions.tsv"
    if decisions_path.is_file():
        with open(decisions_path, "r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            for row_idx, row in enumerate(reader, start=1):
                phase = str(row.get("phase") or "").strip()
                decision = str(row.get("decision") or "").strip()
                why = str(row.get("why") or "").strip()
                evidence = str(row.get("evidence") or "").strip()
                result = str(row.get("result") or "").strip()
                ts = _normalize_ts(row.get("ts"))

                is_subagent_row = (
                    phase.lower() in _TSV_SUBAGENT_PHASES
                    or bool(_TSV_SUBAGENT_DECISION_RE.search(decision))
                )
                if not is_subagent_row:
                    continue

                model_hint = _extract_tsv_model_hint(f"{decision} {why} {evidence}")
                row_cfg_model = (
                    model_hint
                    if model_hint is not None
                    else ("" if _is_inherit_model(configured_model) else configured_model)
                )
                if not row_cfg_model:
                    row_res_model = ""
                elif _is_inherit_model(row_cfg_model):
                    row_res_model = (
                        resolved_model
                        if resolved_model and not _is_inherit_model(resolved_model)
                        else ""
                    )
                else:
                    row_res_model = row_cfg_model
                row_role = phase or decision[:64] or "subagent"

                ids = _AGENT_ID_TOKEN_RE.findall(evidence)
                if not ids:
                    ids = [f"{agent_id}:tsv:{row_idx}"]

                for child_id in ids:
                    events.append(
                        ToolTraceEvent(
                            ts=ts,
                            run_id=resolved_run_id,
                            arm_label=arm_label,
                            trial_id=trial_id,
                            agent_id=child_id,
                            parent_agent_id=agent_id,
                            depth=depth + 1,
                            role=row_role,
                            configured_model=row_cfg_model,
                            resolved_model=row_res_model,
                            event_kind="subagent_spawn",
                            tool_name="invoke_subagent",
                            arguments={
                                "phase": phase,
                                "decision": decision,
                                "why": why,
                                "evidence": evidence,
                                "result": result,
                            },
                            status="spawned",
                            duration_ms=None,
                            files_opened=[],
                        )
                    )
                    discovered_children.append(child_id)
                    child_spawn_meta[child_id] = {
                        "role": row_role,
                        "configured_model": row_cfg_model,
                        "resolved_model": row_res_model,
                    }


def ingest_subprocess_telemetry(cell: Any, combined_output: str) -> None:
    if not cell.trace_path.is_file():
        root_id = cell.recorder.root_agent_id
        raw_const = (cell.constant_model or cell.recorder.expected_model or "").strip()
        root_seed_model = "" if (not raw_const or _is_inherit_model(raw_const)) else raw_const
        in_flight = _InFlightCallTracker()
        agent_resolved_models: dict[str, str] = {}
        agent_parents: dict[str, str | None] = {root_id: None}
        agent_depths: dict[str, int] = {root_id: 0}
        agent_roles: dict[str, str] = {root_id: cell.recorder.root_role}

        def _resolve_subproc_model(
            target_id: str,
            parent_id: str | None,
            *,
            raw_cfg: str,
            raw_res: str,
        ) -> str:
            if raw_res and not _is_inherit_model(raw_res):
                return raw_res
            if _is_inherit_model(raw_res) or _is_inherit_model(raw_cfg):
                inherited = _resolve_inherited_model(
                    target_id,
                    parent_id,
                    agent_resolved_models=agent_resolved_models,
                    agent_parents=agent_parents,
                    root_id=root_id,
                    root_seed_model=root_seed_model,
                )
                if inherited:
                    return inherited
            if raw_cfg and not _is_inherit_model(raw_cfg):
                return raw_cfg
            return ""

        for line in combined_output.splitlines():
            m = _TELEMETRY_LINE_RE.search(line.strip())
            if not m:
                continue
            raw_task_idx, json_str = m.group(1), m.group(2)
            try:
                payload = json.loads(json_str)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, Mapping):
                continue

            ev_type = str(payload.get("event") or payload.get("type") or "").lower()
            ev_ts = payload.get("timestamp") or payload.get("ts")
            raw_cfg, raw_res = _extract_raw_model_fields(payload)
            raw_args = (
                payload.get("args")
                if "args" in payload
                else payload.get("tool_args", payload.get("arguments"))
            )
            args = _coerce_arguments(raw_args)
            has_explicit_agent = payload.get("agent_id") not in (None, "")
            default_agent = (
                f"{root_id}:task-{raw_task_idx}" if raw_task_idx is not None else root_id
            )
            default_role = f"task-{raw_task_idx}" if raw_task_idx else cell.recorder.root_role

            if ev_type == "tool_call":
                tool_name = str(payload.get("tool_name") or "tool")
                call_id = str(payload.get("call_id") or "")
                ev_agent_id = str(payload["agent_id"]) if has_explicit_agent else default_agent
                ev_parent = (
                    (str(payload["parent_agent_id"]) if payload["parent_agent_id"] is not None else None)
                    if "parent_agent_id" in payload
                    else agent_parents.get(ev_agent_id)
                )
                ev_depth = (
                    int(payload["depth"])
                    if "depth" in payload and payload.get("depth") is not None
                    else agent_depths.get(ev_agent_id, 0)
                )
                ev_role = (
                    str(payload["role"])
                    if payload.get("role") not in (None, "")
                    else agent_roles.get(ev_agent_id, default_role)
                )
                ev_res = _resolve_subproc_model(
                    ev_agent_id,
                    ev_parent,
                    raw_cfg=raw_cfg,
                    raw_res=raw_res,
                )
                if ev_parent is not None:
                    agent_parents[ev_agent_id] = ev_parent
                elif ev_agent_id not in agent_parents:
                    agent_parents[ev_agent_id] = root_id if ev_agent_id != root_id else None
                agent_depths[ev_agent_id] = ev_depth
                agent_roles[ev_agent_id] = ev_role
                if ev_res:
                    agent_resolved_models[ev_agent_id] = ev_res
                ev_cfg = raw_cfg or (raw_res if _is_inherit_model(raw_res) else "")
                recorded = in_flight.record(
                    call_id=call_id,
                    tool_name=tool_name,
                    agent_id=ev_agent_id,
                    parent_agent_id=ev_parent,
                    depth=ev_depth,
                    role=ev_role,
                    configured_model=ev_cfg,
                    resolved_model=ev_res,
                    arguments=args,
                )
                cell.recorder.record_tool_call(
                    tool_name,
                    args,
                    agent_id=ev_agent_id,
                    parent_agent_id=ev_parent,
                    depth=ev_depth,
                    role=ev_role,
                    configured_model=ev_cfg,
                    resolved_model=ev_res,
                    ts=ev_ts,
                )
                if tool_name == "invoke_subagent":
                    spawns = cell.recorder.emit_subagent_spawns_from_call(
                        args,
                        parent_agent_id=ev_agent_id,
                        parent_depth=ev_depth,
                        parent_resolved_model=ev_res,
                        ts=ev_ts,
                    )
                    raw_entries = _normalize_subagent_entries(args)
                    spawn_entries: list[dict[str, Any]] = []
                    for idx, sp in enumerate(spawns):
                        entry_meta = raw_entries[idx] if idx < len(raw_entries) else {}
                        has_explicit_id = bool(
                            entry_meta.get("agent_id")
                            or entry_meta.get("conversation_id")
                            or entry_meta.get("conversationId")
                        )
                        agent_parents[sp.agent_id] = sp.parent_agent_id
                        agent_depths[sp.agent_id] = sp.depth
                        if sp.role:
                            agent_roles[sp.agent_id] = sp.role
                        if sp.resolved_model:
                            agent_resolved_models[sp.agent_id] = sp.resolved_model
                        spawn_entries.append(
                            {
                                "placeholder_agent_id": sp.agent_id,
                                "has_explicit_id": has_explicit_id,
                                "parent_agent_id": sp.parent_agent_id,
                                "depth": sp.depth,
                                "role": sp.role,
                                "configured_model": sp.configured_model,
                                "resolved_model": sp.resolved_model,
                                "ts": sp.ts,
                            }
                        )
                    recorded["spawn_entries"] = spawn_entries
            elif ev_type in ("tool_result", "tool_response"):
                raw_tool_name = str(payload.get("tool_name") or "")
                call_id = str(payload.get("call_id") or "")
                lookup_agent = str(payload["agent_id"]) if has_explicit_agent else default_agent
                matched = in_flight.pop_match(
                    call_id=call_id,
                    tool_name=raw_tool_name or "tool",
                    agent_id=lookup_agent,
                )
                tool_name = raw_tool_name or (matched["tool_name"] if matched is not None else "tool")
                ev_agent_id = (
                    str(payload["agent_id"])
                    if has_explicit_agent
                    else (matched["agent_id"] if matched is not None else lookup_agent)
                )
                ev_parent = (
                    (str(payload["parent_agent_id"]) if payload["parent_agent_id"] is not None else None)
                    if "parent_agent_id" in payload
                    else (matched["parent_agent_id"] if matched is not None else agent_parents.get(ev_agent_id))
                )
                ev_depth = (
                    int(payload["depth"])
                    if "depth" in payload and payload.get("depth") is not None
                    else (matched["depth"] if matched is not None else agent_depths.get(ev_agent_id, 0))
                )
                ev_role = (
                    str(payload["role"])
                    if payload.get("role") not in (None, "")
                    else (matched["role"] if matched is not None else agent_roles.get(ev_agent_id, default_role))
                )
                if not args and matched is not None:
                    args = matched["arguments"]

                if not raw_cfg and not raw_res:
                    ev_cfg = matched["configured_model"] if matched is not None else ""
                    ev_res = matched["resolved_model"] if matched is not None else ""
                else:
                    ev_cfg = raw_cfg or (raw_res if _is_inherit_model(raw_res) else "")
                    ev_res = _paired_result_model(matched, raw_cfg, raw_res) or _resolve_subproc_model(
                        ev_agent_id,
                        ev_parent,
                        raw_cfg=raw_cfg,
                        raw_res=raw_res,
                    )
                if (raw_res and not _is_inherit_model(raw_res)) or (
                    not raw_res and raw_cfg and not _is_inherit_model(raw_cfg)
                ):
                    agent_resolved_models[ev_agent_id] = ev_res

                dur_ms = payload.get("duration_ms")
                if dur_ms is None and payload.get("duration_s") is not None:
                    dur_ms = float(payload["duration_s"]) * 1000.0
                explicit_status = payload.get("status")
                if explicit_status in ("ok", "error", "spawned"):
                    ev_status: EventStatus = explicit_status
                elif bool(payload.get("success", True)) and payload.get("error") is None:
                    ev_status = "ok"
                else:
                    ev_status = "error"
                cell.recorder.record_tool_result(
                    tool_name,
                    args,
                    agent_id=ev_agent_id,
                    parent_agent_id=ev_parent,
                    depth=ev_depth,
                    role=ev_role,
                    configured_model=ev_cfg,
                    resolved_model=ev_res,
                    status=ev_status,
                    duration_ms=float(dur_ms) if dur_ms is not None else None,
                    ts=ev_ts,
                )
                if tool_name == "invoke_subagent" and matched is not None and matched.get("spawn_entries"):
                    cids = _extract_child_conversation_ids(_extract_result_payload(payload))
                    if cids:
                        cell.recorder.link_subagent_spawns(
                            matched["spawn_entries"],
                            cids,
                            agent_parents=agent_parents,
                            agent_depths=agent_depths,
                            agent_roles=agent_roles,
                            agent_resolved_models=agent_resolved_models,
                        )
            elif ev_type == "subagent_spawn":
                sub_id, spawn_parent_id, spawn_depth = _resolve_spawn_lineage(
                    payload,
                    root_id=root_id,
                    default_parent_for_named=root_id,
                    default_parent_when_anonymous=default_agent,
                    agent_parents=agent_parents,
                    next_seq=cell.recorder._next_subagent_index,
                    agent_depths=agent_depths,
                )
                spawn_role = str(payload.get("role") or "subagent")
                spawn_cfg = raw_cfg or (raw_res if _is_inherit_model(raw_res) else "")
                spawn_res = _resolve_subproc_model(
                    sub_id,
                    spawn_parent_id,
                    raw_cfg=raw_cfg,
                    raw_res=raw_res,
                )
                agent_parents[sub_id] = spawn_parent_id
                agent_depths[sub_id] = spawn_depth
                agent_roles[sub_id] = spawn_role
                if spawn_res:
                    agent_resolved_models[sub_id] = spawn_res
                cell.recorder.record_subagent_spawn(
                    agent_id=sub_id,
                    parent_agent_id=spawn_parent_id,
                    depth=spawn_depth,
                    role=spawn_role,
                    configured_model=spawn_cfg,
                    resolved_model=spawn_res,
                    arguments=args,
                    ts=ev_ts,
                )
