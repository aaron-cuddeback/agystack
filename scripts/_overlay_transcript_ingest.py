#!/usr/bin/env python3

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from typing import Any, Mapping

from _overlay_telemetry_ingest import ingest_decisions_tsv, ingest_task_logs
from _overlay_trace_schema import (
    EventStatus,
    ToolTraceEvent,
    _InFlightCallTracker,
    _coerce_arguments,
    _extract_child_conversation_ids,
    _extract_raw_model_fields,
    _extract_result_payload,
    _is_inherit_model,
    _normalize_subagent_entries,
    _normalize_ts,
    _paired_result_model,
    _resolve_agent_event_model,
    _resolve_inherited_model,
    _resolve_spawn_lineage,
    extract_files_opened,
)

def _find_transcript_file(brain_path: Path) -> Path | None:
    candidates = (
        brain_path / ".system_generated" / "logs" / "transcript.jsonl",
        brain_path / "transcript.jsonl",
        brain_path / ".system_generated" / "logs" / "transcript_full.jsonl",
        brain_path / "transcript_full.jsonl",
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None



def _resolve_child_brain_dir(parent_brain_dir: Path, child_id: str) -> Path | None:
    candidates = (
        parent_brain_dir / child_id,
        parent_brain_dir / "subagents" / child_id,
        parent_brain_dir / ".system_generated" / "subagents" / child_id,
        parent_brain_dir.parent / child_id,
    )
    for cand in candidates:
        if cand.is_dir():
            return cand
    return None


def _parse_transcript_tool_calls(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_calls = entry.get("tool_calls") or entry.get("toolCalls")
    if isinstance(raw_calls, list):
        parsed: list[dict[str, Any]] = []
        for item in raw_calls:
            if not isinstance(item, Mapping):
                continue
            fn = item.get("function")
            if isinstance(fn, Mapping):
                name = str(fn.get("name") or item.get("name") or "")
                args = fn.get("arguments") or fn.get("args") or {}
            else:
                name = str(item.get("name") or item.get("tool_name") or "")
                args = item.get("args") if "args" in item else item.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {"raw": args}
            raw_call_cfg, raw_call_res = _extract_raw_model_fields(item)
            parsed.append(
                {
                    "id": str(item.get("id") or item.get("call_id") or ""),
                    "name": name,
                    "args": _coerce_arguments(args),
                    "configured_model": raw_call_cfg,
                    "resolved_model": raw_call_res,
                }
            )
        return parsed

    single_call = entry.get("toolCall") or entry.get("tool_call")
    if isinstance(single_call, Mapping):
        name = str(single_call.get("name") or single_call.get("tool_name") or "")
        args = single_call.get("args") if "args" in single_call else single_call.get("arguments")
        raw_call_cfg, raw_call_res = _extract_raw_model_fields(single_call)
        return [
            {
                "id": str(single_call.get("id") or single_call.get("call_id") or ""),
                "name": name,
                "args": _coerce_arguments(args),
                "configured_model": raw_call_cfg,
                "resolved_model": raw_call_res,
            }
        ]
    return []


def ingest_brain_dir(
    brain_dir: Path | str,
    *,
    run_id: str | None = None,
    arm_label: str = "session",
    trial_id: int = 1,
    default_model: str = "",
    root_agent_id: str = "root",
    root_role: str = "root",
    trace_path: Path | str | None = None,
) -> list[ToolTraceEvent]:
    """Ingest structured subagent tool traces from a session or cloud-devbox brain directory."""
    root_path = Path(brain_dir).expanduser()
    if not root_path.exists():
        raise FileNotFoundError(f"Brain directory does not exist: {root_path}")
    if not root_path.is_dir():
        raise NotADirectoryError(f"Brain path is not a directory: {root_path}")
    resolved_run_id = run_id or root_path.name or "run-01"
    events: list[ToolTraceEvent] = []
    visited_dirs: set[Path] = set()
    seq_counter = 0

    def _next_seq() -> int:
        nonlocal seq_counter
        seq_counter += 1
        return seq_counter

    def _ingest_single_dir(
        current_dir: Path,
        *,
        agent_id: str,
        parent_agent_id: str | None,
        depth: int,
        role: str,
        configured_model: str,
        resolved_model: str,
    ) -> None:
        resolved_dir = current_dir.resolve()
        if resolved_dir in visited_dirs or not current_dir.is_dir():
            return
        visited_dirs.add(resolved_dir)

        child_spawn_meta: dict[str, dict[str, Any]] = {}
        discovered_children: list[str] = []

        def _record_invoke_subagent_spawns(
            in_flight_entry: dict[str, Any],
            *,
            args: Mapping[str, Any],
            caller_agent_id: str,
            caller_depth: int,
            caller_res_model: str,
            ts: str,
            parents_map: dict[str, str | None],
            depths_map: dict[str, int],
            resolved_models_map: dict[str, str],
        ) -> None:
            for sub in _normalize_subagent_entries(args):
                sub_type = str(sub.get("TypeName") or sub.get("type_name") or "")
                sub_role = str(sub.get("Role") or sub.get("role") or sub_type or "subagent")
                sub_cfg = str(sub.get("Model") or sub.get("model") or "inherit")
                sub_ws = str(sub.get("Workspace") or sub.get("workspace") or "inherit")
                explicit_sub_res = str(sub.get("resolved_model") or "").strip()
                sub_res = (
                    explicit_sub_res
                    if explicit_sub_res and not _is_inherit_model(explicit_sub_res)
                    else (
                        caller_res_model
                        if not sub_cfg.strip() or _is_inherit_model(sub_cfg)
                        else sub_cfg
                    )
                )
                explicit_id = sub.get("agent_id") or sub.get("conversation_id") or sub.get("conversationId")
                has_explicit_id = bool(explicit_id)
                child_id = (
                    str(explicit_id)
                    if has_explicit_id
                    else f"{caller_agent_id}:sub:{_next_seq()}:{sub_type or 'agent'}"
                )
                parents_map[child_id] = caller_agent_id
                depths_map[child_id] = caller_depth + 1
                if sub_res and not _is_inherit_model(sub_res):
                    resolved_models_map[child_id] = sub_res
                events.append(
                    ToolTraceEvent(
                        ts=ts,
                        run_id=resolved_run_id,
                        arm_label=arm_label,
                        trial_id=trial_id,
                        agent_id=child_id,
                        parent_agent_id=caller_agent_id,
                        depth=caller_depth + 1,
                        role=sub_role,
                        configured_model=sub_cfg,
                        resolved_model=sub_res,
                        event_kind="subagent_spawn",
                        tool_name="invoke_subagent",
                        arguments={
                            "TypeName": sub_type,
                            "Role": sub_role,
                            "Model": sub_cfg,
                            "Workspace": sub_ws,
                        },
                        status="spawned",
                        duration_ms=None,
                        files_opened=[],
                    )
                )
                meta = {
                    "role": sub_role,
                    "configured_model": sub_cfg,
                    "resolved_model": sub_res,
                    "parent_agent_id": caller_agent_id,
                    "depth": caller_depth + 1,
                }
                if child_id != agent_id and has_explicit_id:
                    child_spawn_meta[child_id] = dict(meta)
                    if sub.get("conversation_id") or sub.get("conversationId"):
                        cid = str(sub.get("conversation_id") or sub.get("conversationId"))
                        if cid not in discovered_children:
                            discovered_children.append(cid)
                        child_spawn_meta[cid] = dict(meta)
                in_flight_entry["spawn_entries"].append(
                    {
                        **meta,
                        "placeholder_agent_id": child_id,
                        "has_explicit_id": has_explicit_id,
                        "event_index": len(events) - 1,
                    }
                )

        def _link_invoke_subagent_result(
            matched: Mapping[str, Any] | None,
            result_record: Mapping[str, Any],
            *,
            parents_map: dict[str, str | None],
            depths_map: dict[str, int],
            resolved_models_map: dict[str, str],
        ) -> None:
            cids = _extract_child_conversation_ids(_extract_result_payload(result_record))
            for cid in cids:
                if cid not in discovered_children:
                    discovered_children.append(cid)
            if matched is None:
                return
            for cid, spawn_meta in zip(cids, matched.get("spawn_entries") or [], strict=False):
                placeholder_id = str(spawn_meta["placeholder_agent_id"])
                if not spawn_meta.get("has_explicit_id"):
                    ev_idx = int(spawn_meta["event_index"])
                    if 0 <= ev_idx < len(events):
                        events[ev_idx] = replace(events[ev_idx], agent_id=cid)
                    if placeholder_id != cid:
                        parents_map.pop(placeholder_id, None)
                        depths_map.pop(placeholder_id, None)
                        resolved_models_map.pop(placeholder_id, None)
                        child_spawn_meta.pop(placeholder_id, None)
                meta_copy = {
                    k: spawn_meta[k]
                    for k in ("role", "configured_model", "resolved_model", "parent_agent_id", "depth")
                }
                if cid != agent_id and (
                    cid not in child_spawn_meta or not child_spawn_meta[cid].get("resolved_model")
                ):
                    child_spawn_meta[cid] = meta_copy
                parents_map[cid] = spawn_meta["parent_agent_id"]
                depths_map[cid] = int(spawn_meta["depth"])
                res_m = str(spawn_meta.get("resolved_model") or "")
                if res_m and not _is_inherit_model(res_m):
                    resolved_models_map[cid] = res_m

        def _record_explicit_subagent_spawn(
            record: Mapping[str, Any],
            *,
            ts: str,
            raw_cfg: str,
            raw_res: str,
            default_parent_when_anonymous: str,
            parents_map: dict[str, str | None],
            depths_map: dict[str, int],
            resolved_models_map: dict[str, str],
            seed_val: str,
        ) -> None:
            sub_id, spawn_parent_id, spawn_depth = _resolve_spawn_lineage(
                record,
                root_id=root_agent_id,
                default_parent_for_named=agent_id,
                default_parent_when_anonymous=default_parent_when_anonymous,
                known_parent_fallback=parent_agent_id,
                agent_parents=parents_map,
                next_seq=_next_seq,
                agent_depths=depths_map,
            )
            sub_role = str(record.get("role") or "subagent")
            if not raw_cfg and not raw_res:
                sub_cfg, sub_res = _resolve_agent_event_model(
                    sub_id,
                    spawn_parent_id,
                    cfg_val="",
                    res_val="",
                    configured_model=configured_model,
                    resolved_model=resolved_model,
                    agent_resolved_models=resolved_models_map,
                    agent_parents=parents_map,
                    root_id=agent_id,
                    root_seed_model=seed_val,
                )
            else:
                sub_cfg = raw_cfg or (raw_res if _is_inherit_model(raw_res) else "") or "inherit"
                if raw_res and not _is_inherit_model(raw_res):
                    sub_res = raw_res
                elif _is_inherit_model(raw_res) or _is_inherit_model(sub_cfg):
                    sub_res = _resolve_inherited_model(
                        sub_id,
                        spawn_parent_id,
                        agent_resolved_models=resolved_models_map,
                        agent_parents=parents_map,
                        root_id=agent_id,
                        root_seed_model=seed_val,
                    ) or (
                        raw_cfg
                        if raw_cfg and not _is_inherit_model(raw_cfg)
                        else (
                            resolved_model
                            if resolved_model and not _is_inherit_model(resolved_model)
                            else ""
                        )
                    )
                else:
                    sub_res = sub_cfg
            parents_map[sub_id] = spawn_parent_id
            depths_map[sub_id] = spawn_depth
            if sub_res and not _is_inherit_model(sub_res):
                resolved_models_map[sub_id] = sub_res
            events.append(
                ToolTraceEvent(
                    ts=ts,
                    run_id=resolved_run_id,
                    arm_label=arm_label,
                    trial_id=trial_id,
                    agent_id=sub_id,
                    parent_agent_id=spawn_parent_id,
                    depth=spawn_depth,
                    role=sub_role,
                    configured_model=sub_cfg,
                    resolved_model=sub_res,
                    event_kind="subagent_spawn",
                    tool_name="invoke_subagent",
                    arguments=_coerce_arguments(record.get("arguments") or record.get("args")),
                    status="spawned",
                    duration_ms=None,
                    files_opened=[],
                )
            )
            if sub_id != agent_id:
                if sub_id not in discovered_children:
                    discovered_children.append(sub_id)
                child_spawn_meta[sub_id] = {
                    "role": sub_role,
                    "configured_model": sub_cfg,
                    "resolved_model": sub_res,
                    "parent_agent_id": spawn_parent_id,
                    "depth": spawn_depth,
                }

        transcript_file = _find_transcript_file(current_dir)
        if transcript_file is not None:
            in_flight = _InFlightCallTracker()
            tr_seed_model = "" if (not resolved_model or _is_inherit_model(resolved_model)) else resolved_model
            tr_parents: dict[str, str | None] = {agent_id: parent_agent_id}
            tr_depths: dict[str, int] = {agent_id: depth}
            if parent_agent_id is not None and depth > 0:
                tr_depths[parent_agent_id] = depth - 1
            tr_resolved_models: dict[str, str] = {}

            def _resolve_transcript_event_model(cfg_val: str, res_val: str) -> tuple[str, str]:
                return _resolve_agent_event_model(
                    agent_id,
                    parent_agent_id,
                    cfg_val=cfg_val,
                    res_val=res_val,
                    configured_model=configured_model,
                    resolved_model=resolved_model,
                    agent_resolved_models=tr_resolved_models,
                    agent_parents=tr_parents,
                    root_id=agent_id,
                    root_seed_model=tr_seed_model,
                )

            for raw_line in transcript_file.read_text(encoding="utf-8").splitlines():
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    entry = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, Mapping):
                    continue

                entry_type = str(entry.get("type") or entry.get("event") or "").upper()
                ts = _normalize_ts(entry.get("created_at") or entry.get("ts") or entry.get("timestamp"))
                raw_entry_cfg, raw_entry_res = _extract_raw_model_fields(entry)

                if entry_type in ("PLANNER_RESPONSE", "MODEL_RESPONSE", ""):
                    _, entry_res_model = _resolve_transcript_event_model(raw_entry_cfg, raw_entry_res)
                    if entry_res_model and not _is_inherit_model(entry_res_model):
                        tr_resolved_models[agent_id] = entry_res_model
                    calls = _parse_transcript_tool_calls(entry)
                    for call in calls:
                        tool_name = call["name"]
                        if not tool_name:
                            continue
                        args = call["args"]
                        call_id = call["id"]
                        cfg_src, res_src = (
                            (call["configured_model"], call["resolved_model"])
                            if (call["configured_model"] or call["resolved_model"])
                            else (raw_entry_cfg, raw_entry_res)
                        )
                        call_cfg, call_res = _resolve_transcript_event_model(cfg_src, res_src)
                        if call_res and not _is_inherit_model(call_res):
                            tr_resolved_models[agent_id] = call_res
                        recorded_entry = in_flight.record(
                            call_id=call_id,
                            tool_name=tool_name,
                            agent_id=agent_id,
                            parent_agent_id=parent_agent_id,
                            depth=depth,
                            role=role,
                            configured_model=call_cfg,
                            resolved_model=call_res,
                            arguments=args,
                        )

                        events.append(
                            ToolTraceEvent(
                                ts=ts,
                                run_id=resolved_run_id,
                                arm_label=arm_label,
                                trial_id=trial_id,
                                agent_id=agent_id,
                                parent_agent_id=parent_agent_id,
                                depth=depth,
                                role=role,
                                configured_model=call_cfg,
                                resolved_model=call_res,
                                event_kind="tool_call",
                                tool_name=tool_name,
                                arguments=args,
                                status="ok",
                                duration_ms=None,
                                files_opened=extract_files_opened(tool_name, args),
                            )
                        )
                        if tool_name == "invoke_subagent":
                            _record_invoke_subagent_spawns(
                                recorded_entry,
                                args=args,
                                caller_agent_id=agent_id,
                                caller_depth=depth,
                                caller_res_model=call_res,
                                ts=ts,
                                parents_map=tr_parents,
                                depths_map=tr_depths,
                                resolved_models_map=tr_resolved_models,
                            )

                elif entry_type in ("TOOL_CALL",):
                    tool_name = str(entry.get("tool_name") or entry.get("name") or "")
                    if not tool_name:
                        continue
                    args = _coerce_arguments(entry.get("args") if "args" in entry else entry.get("arguments"))
                    call_id = str(entry.get("call_id") or entry.get("id") or "")
                    entry_cfg_model, entry_res_model = _resolve_transcript_event_model(
                        raw_entry_cfg, raw_entry_res
                    )
                    if entry_res_model and not _is_inherit_model(entry_res_model):
                        tr_resolved_models[agent_id] = entry_res_model
                    recorded_entry = in_flight.record(
                        call_id=call_id,
                        tool_name=tool_name,
                        agent_id=agent_id,
                        parent_agent_id=parent_agent_id,
                        depth=depth,
                        role=role,
                        configured_model=entry_cfg_model,
                        resolved_model=entry_res_model,
                        arguments=args,
                    )
                    events.append(
                        ToolTraceEvent(
                            ts=ts,
                            run_id=resolved_run_id,
                            arm_label=arm_label,
                            trial_id=trial_id,
                            agent_id=agent_id,
                            parent_agent_id=parent_agent_id,
                            depth=depth,
                            role=role,
                            configured_model=entry_cfg_model,
                            resolved_model=entry_res_model,
                            event_kind="tool_call",
                            tool_name=tool_name,
                            arguments=args,
                            status="ok",
                            duration_ms=None,
                            files_opened=extract_files_opened(tool_name, args),
                        )
                    )
                    if tool_name == "invoke_subagent":
                        _record_invoke_subagent_spawns(
                            recorded_entry,
                            args=args,
                            caller_agent_id=agent_id,
                            caller_depth=depth,
                            caller_res_model=entry_res_model,
                            ts=ts,
                            parents_map=tr_parents,
                            depths_map=tr_depths,
                            resolved_models_map=tr_resolved_models,
                        )

                elif entry_type in ("TOOL_RESPONSE", "TOOL_RESULT"):
                    raw_tool_name = str(entry.get("tool_name") or entry.get("name") or "")
                    call_id = str(entry.get("call_id") or entry.get("id") or "")
                    args = _coerce_arguments(entry.get("args") if "args" in entry else entry.get("arguments"))
                    matched = in_flight.pop_match(
                        call_id=call_id,
                        tool_name=raw_tool_name or "tool",
                        agent_id=agent_id,
                    )
                    tool_name = raw_tool_name or (matched["tool_name"] if matched is not None else "tool")
                    if not args and matched is not None:
                        args = matched["arguments"]
                    if not raw_entry_cfg and not raw_entry_res and matched is not None:
                        res_cfg_model = matched["configured_model"]
                        res_res_model = matched["resolved_model"]
                    elif paired_res := _paired_result_model(matched, raw_entry_cfg, raw_entry_res):
                        res_cfg_model = (
                            raw_entry_cfg
                            or (raw_entry_res if _is_inherit_model(raw_entry_res) else "")
                            or configured_model
                        )
                        res_res_model = paired_res
                    else:
                        res_cfg_model, res_res_model = _resolve_transcript_event_model(
                            raw_entry_cfg, raw_entry_res
                        )
                        if res_res_model and not _is_inherit_model(res_res_model):
                            tr_resolved_models[agent_id] = res_res_model
                    success = entry.get("success", True)
                    status: EventStatus = "ok" if bool(success) and entry.get("error") is None else "error"
                    dur_ms = entry.get("duration_ms")
                    if dur_ms is None and entry.get("duration_s") is not None:
                        dur_ms = float(entry["duration_s"]) * 1000.0
                    events.append(
                        ToolTraceEvent(
                            ts=ts,
                            run_id=resolved_run_id,
                            arm_label=arm_label,
                            trial_id=trial_id,
                            agent_id=agent_id,
                            parent_agent_id=parent_agent_id,
                            depth=depth,
                            role=role,
                            configured_model=res_cfg_model,
                            resolved_model=res_res_model,
                            event_kind="tool_result",
                            tool_name=tool_name,
                            arguments=args,
                            status=status,
                            duration_ms=float(dur_ms) if dur_ms is not None else None,
                            files_opened=extract_files_opened(tool_name, args),
                        )
                    )
                    if tool_name == "invoke_subagent":
                        _link_invoke_subagent_result(
                            matched,
                            entry,
                            parents_map=tr_parents,
                            depths_map=tr_depths,
                            resolved_models_map=tr_resolved_models,
                        )

                elif entry_type == "SUBAGENT_SPAWN":
                    _record_explicit_subagent_spawn(
                        entry,
                        ts=ts,
                        raw_cfg=raw_entry_cfg,
                        raw_res=raw_entry_res,
                        default_parent_when_anonymous=agent_id,
                        parents_map=tr_parents,
                        depths_map=tr_depths,
                        resolved_models_map=tr_resolved_models,
                        seed_val=tr_seed_model,
                    )

        else:
            ingest_task_logs(
                current_dir,
                agent_id=agent_id,
                parent_agent_id=parent_agent_id,
                depth=depth,
                role=role,
                configured_model=configured_model,
                resolved_model=resolved_model,
                resolved_run_id=resolved_run_id,
                arm_label=arm_label,
                trial_id=trial_id,
                events=events,
                record_invoke_subagent_spawns=_record_invoke_subagent_spawns,
                link_invoke_subagent_result=_link_invoke_subagent_result,
                record_explicit_subagent_spawn=_record_explicit_subagent_spawn,
            )
            ingest_decisions_tsv(
                current_dir,
                agent_id=agent_id,
                depth=depth,
                configured_model=configured_model,
                resolved_model=resolved_model,
                resolved_run_id=resolved_run_id,
                arm_label=arm_label,
                trial_id=trial_id,
                events=events,
                discovered_children=discovered_children,
                child_spawn_meta=child_spawn_meta,
            )

        for subdir_base in (current_dir / "subagents", current_dir / ".system_generated" / "subagents"):
            if subdir_base.is_dir():
                for child in sorted(subdir_base.iterdir()):
                    if child.is_dir() and child.name not in discovered_children:
                        discovered_children.append(child.name)

        for child_id in discovered_children:
            child_dir = _resolve_child_brain_dir(current_dir, child_id)
            if child_dir is not None:
                if child_id in child_spawn_meta:
                    meta = child_spawn_meta[child_id]
                    meta_cfg = str(meta.get("configured_model") or "")
                    meta_res = str(meta.get("resolved_model") or "")
                    if meta_res and not _is_inherit_model(meta_res):
                        child_cfg = meta_cfg or meta_res
                        child_res = meta_res
                    elif _is_inherit_model(meta_cfg) or _is_inherit_model(meta_res):
                        child_cfg = meta_cfg or meta_res
                        child_res = (
                            resolved_model
                            if resolved_model and not _is_inherit_model(resolved_model)
                            else ""
                        )
                    elif meta_cfg:
                        child_cfg = meta_cfg
                        child_res = meta_cfg
                    else:
                        child_cfg = ""
                        child_res = ""
                    child_parent = meta.get("parent_agent_id", agent_id)
                    child_depth = int(meta.get("depth", depth + 1))
                    child_role = str(meta.get("role") or "subagent")
                else:
                    child_cfg = (
                        default_model
                        if default_model and not _is_inherit_model(default_model)
                        else ""
                    )
                    child_res = child_cfg
                    child_parent = agent_id
                    child_depth = depth + 1
                    child_role = "subagent"
                _ingest_single_dir(
                    child_dir,
                    agent_id=child_id,
                    parent_agent_id=child_parent,
                    depth=child_depth,
                    role=child_role,
                    configured_model=child_cfg,
                    resolved_model=child_res,
                )

    _ingest_single_dir(
        root_path,
        agent_id=root_agent_id,
        parent_agent_id=None,
        depth=0,
        role=root_role,
        configured_model=default_model,
        resolved_model=default_model,
    )

    if trace_path is not None:
        out = Path(trace_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("".join(json.dumps(ev.to_dict()) + "\n" for ev in events), encoding="utf-8")

    return events
