#!/usr/bin/env python3

from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Callable, Mapping, Sequence

from _overlay_trace_schema import (
    EventStatus,
    ToolTraceEvent,
    _coerce_arguments,
    _extract_child_conversation_ids,
    _extract_raw_model_fields,
    _extract_result_payload,
    _is_inherit_model,
    _normalize_subagent_entries,
    _paired_result_model,
    _resolve_inherited_model,
)

def link_subagent_spawns(
    recorder: Any,
    spawn_entries: Sequence[Mapping[str, Any]],
    cids: Sequence[str],
    *,
    agent_parents: dict[str, str | None] | None = None,
    agent_depths: dict[str, int] | None = None,
    agent_roles: dict[str, str] | None = None,
    agent_resolved_models: dict[str, str] | None = None,
) -> None:
    rewrites: list[tuple[str, str, str]] = []
    with recorder._lock:
        for cid, spawn_meta in zip(cids, spawn_entries, strict=False):
            cid_clean = str(cid).strip()
            if not cid_clean:
                continue
            placeholder_id = str(spawn_meta["placeholder_agent_id"])
            has_explicit = bool(spawn_meta.get("has_explicit_id"))
            parent_id = spawn_meta.get("parent_agent_id")
            depth_val = int(spawn_meta.get("depth", 1))
            role_val = str(spawn_meta.get("role") or "")
            res_val = str(spawn_meta.get("resolved_model") or "")
            ts_val = str(spawn_meta.get("ts") or "")

            if not has_explicit and placeholder_id != cid_clean:
                rewrites.append((placeholder_id, ts_val, cid_clean))
                for mapping in (
                    recorder._agent_parents,
                    recorder._agent_depths,
                    recorder._agent_roles,
                    recorder._agent_models,
                ):
                    mapping.pop(placeholder_id, None)
                for mapping in (agent_parents, agent_depths, agent_roles, agent_resolved_models):
                    if mapping is not None:
                        mapping.pop(placeholder_id, None)

            recorder._agent_parents[cid_clean] = parent_id
            recorder._agent_depths[cid_clean] = depth_val
            if role_val:
                recorder._agent_roles[cid_clean] = role_val
            if res_val and not _is_inherit_model(res_val):
                recorder._agent_models[cid_clean] = res_val

            if agent_parents is not None:
                agent_parents[cid_clean] = parent_id
            if agent_depths is not None:
                agent_depths[cid_clean] = depth_val
            if agent_roles is not None and role_val:
                agent_roles[cid_clean] = role_val
            if agent_resolved_models is not None and res_val and not _is_inherit_model(res_val):
                agent_resolved_models[cid_clean] = res_val

        if rewrites and recorder.trace_path.is_file():
            lines = recorder.trace_path.read_text(encoding="utf-8").splitlines()
            changed = False
            for placeholder_id, ts_val, cid_clean in rewrites:
                for idx, raw_line in enumerate(lines):
                    if not raw_line.strip():
                        continue
                    obj = json.loads(raw_line)
                    if (
                        obj.get("event_kind") == "subagent_spawn"
                        and obj.get("agent_id") == placeholder_id
                        and (not ts_val or obj.get("ts") == ts_val)
                    ):
                        obj["agent_id"] = cid_clean
                        lines[idx] = json.dumps(obj)
                        changed = True
                        break
            if changed:
                recorder.trace_path.write_text("\n".join(lines) + "\n", encoding="utf-8")



def emit_subagent_spawns_from_call(
    recorder: Any,
    arguments: Mapping[str, Any],
    *,
    parent_agent_id: str | None = None,
    parent_depth: int = 0,
    parent_resolved_model: str | None = None,
    ts: str | None = None,
) -> list[ToolTraceEvent]:
    spawns: list[ToolTraceEvent] = []
    parent_id = parent_agent_id or recorder.root_agent_id
    if parent_resolved_model is not None and not _is_inherit_model(parent_resolved_model):
        parent_model = parent_resolved_model
    else:
        with recorder._lock:
            tracked = _resolve_inherited_model(
                parent_id,
                recorder._agent_parents.get(parent_id),
                agent_resolved_models=recorder._agent_models,
                agent_parents=recorder._agent_parents,
                root_id=recorder.root_agent_id,
                root_seed_model=recorder._root_seed_model,
            )
        parent_model = tracked or (
            parent_resolved_model if parent_resolved_model is not None else recorder.expected_model
        )

    for entry in _normalize_subagent_entries(arguments):
        type_name = str(entry.get("TypeName") or entry.get("type_name") or "")
        role = str(entry.get("Role") or entry.get("role") or type_name or "subagent")
        configured_model = str(entry.get("Model") or entry.get("model") or "inherit")
        workspace = str(entry.get("Workspace") or entry.get("workspace") or "inherit")
        explicit_resolved = str(entry.get("resolved_model") or "").strip()
        resolved_model = (
            explicit_resolved
            if explicit_resolved and not _is_inherit_model(explicit_resolved)
            else (
                parent_model
                if not configured_model.strip() or _is_inherit_model(configured_model)
                else configured_model
            )
        )
        seq = recorder._next_subagent_index()
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", type_name or role).strip("-") or "subagent"
        child_id = str(
            entry.get("agent_id")
            or entry.get("conversation_id")
            or entry.get("conversationId")
            or f"{parent_id}:sub:{seq}:{slug}"
        )
        spawn_args: dict[str, Any] = {
            "TypeName": type_name,
            "Role": role,
            "Model": configured_model,
            "Workspace": workspace,
        }
        if "Prompt" in entry or "prompt" in entry:
            spawn_args["Prompt"] = entry.get("Prompt") or entry.get("prompt")

        spawns.append(
            recorder.record_subagent_spawn(
                agent_id=child_id,
                parent_agent_id=parent_id,
                depth=parent_depth + 1,
                role=role,
                configured_model=configured_model,
                resolved_model=resolved_model,
                tool_name="invoke_subagent",
                arguments=spawn_args,
                status="spawned",
                ts=ts,
            )
        )
    return spawns


def build_sdk_hooks(recorder: Any) -> dict[str, Callable[..., Any]]:
    in_flight: list[dict[str, Any]] = []
    flight_lock = threading.Lock()
    primitive_types = (str, bytes, int, float, bool, type(None))
    meta_keys = (
        "call_id",
        "id",
        "agent_id",
        "parent_agent_id",
        "depth",
        "role",
        "model",
        "configured_model",
        "resolved_model",
        "status",
        "error",
        "success",
        "duration_ms",
        "duration_s",
        "ts",
        "output",
        "result",
        "content",
        "response",
        "subagents",
        "conversationId",
        "conversation_id",
        "conversationIds",
        "conversation_ids",
        "subagent_id",
        "child_id",
    )

    def _extract_call_id(meta: Mapping[str, Any]) -> str:
        raw = meta.get("call_id")
        if raw is None or str(raw) == "":
            raw = meta.get("id")
        return "" if raw is None else str(raw)

    def _candidate_obj_ids(obj: Any, extra: Mapping[str, Any]) -> list[int]:
        ids: list[int] = []
        if not isinstance(obj, primitive_types):
            ids.append(id(obj))
        call_attr = getattr(obj, "call", None)
        if not isinstance(call_attr, primitive_types):
            ids.append(id(call_attr))
        if isinstance(obj, Mapping):
            for key in ("call", "tool_call"):
                val = obj.get(key)
                if not isinstance(val, primitive_types):
                    ids.append(id(val))
            if obj.get("obj_id") is not None:
                ids.append(int(obj["obj_id"]))
        if extra.get("obj_id") is not None:
            ids.append(int(extra["obj_id"]))
        for key in ("call", "tool_call"):
            val = extra.get(key)
            if not isinstance(val, primitive_types):
                ids.append(id(val))
        return ids

    def _find_match_index(
        call_id: str,
        cand_obj_ids: list[int],
        tool_name: str,
        meta_agent_id: str | None,
    ) -> int:
        if call_id:
            for idx in range(len(in_flight) - 1, -1, -1):
                if in_flight[idx].get("call_id") == call_id:
                    return idx
        if cand_obj_ids:
            for idx in range(len(in_flight) - 1, -1, -1):
                entry = in_flight[idx]
                entry_obj_id = entry.get("obj_id")
                entry_call_id = entry.get("call_id") or ""
                if (
                    entry_obj_id is not None
                    and entry_obj_id in cand_obj_ids
                    and (not call_id or not entry_call_id or entry_call_id == call_id)
                ):
                    return idx
        if call_id:
            return -1

        def _scan(*, target_agent_id: str | None, require_no_call_id: bool) -> int:
            for idx in range(len(in_flight) - 1, -1, -1):
                entry = in_flight[idx]
                if entry.get("tool_name") != tool_name:
                    continue
                if require_no_call_id and entry.get("call_id"):
                    continue
                if target_agent_id is not None and entry.get("agent_id") != target_agent_id:
                    continue
                return idx
            return -1

        if meta_agent_id is not None:
            for require_no_call_id in (True, False):
                idx = _scan(target_agent_id=meta_agent_id, require_no_call_id=require_no_call_id)
                if idx != -1:
                    return idx
            return -1

        for require_no_call_id in (True, False):
            for target_agent in (recorder.root_agent_id, None):
                idx = _scan(target_agent_id=target_agent, require_no_call_id=require_no_call_id)
                if idx != -1:
                    return idx
        return -1

    def _extract_payload(first: Any, kwargs: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
        meta: dict[str, Any] = {}
        if isinstance(first, str):
            tool_name = first
            args = kwargs.get("arguments", kwargs.get("args"))
            for key in meta_keys:
                if key in kwargs and kwargs[key] is not None:
                    meta[key] = kwargs[key]
            return tool_name, _coerce_arguments(args), meta

        if isinstance(first, Mapping):
            tool_name = str(first.get("name") or first.get("tool_name") or "tool")
            args = first.get("args") if "args" in first else first.get("arguments")
            for key in meta_keys:
                if key in first and first[key] is not None:
                    meta[key] = first[key]
            meta.update({k: v for k, v in kwargs.items() if v is not None})
            return tool_name, _coerce_arguments(args), meta

        call_obj = getattr(first, "call", None)
        tool_name = str(
            getattr(first, "name", None)
            or getattr(first, "tool_name", None)
            or (getattr(call_obj, "name", None) if call_obj is not None else None)
            or (getattr(call_obj, "tool_name", None) if call_obj is not None else None)
            or "tool"
        )
        args = getattr(first, "args", None)
        if args is None:
            args = getattr(first, "arguments", None)
        if args is None and call_obj is not None:
            args = getattr(call_obj, "args", getattr(call_obj, "arguments", None))
        for key in meta_keys:
            val = getattr(first, key, None)
            if val is None and call_obj is not None:
                val = getattr(call_obj, key, None)
            if val is not None:
                meta[key] = val
        meta.update({k: v for k, v in kwargs.items() if v is not None})
        return tool_name, _coerce_arguments(args), meta

    def before_tool_call(tool_call: Any, **kwargs: Any) -> ToolTraceEvent:
        tool_name, args, meta = _extract_payload(tool_call, kwargs)
        agent_id = str(meta.get("agent_id") or recorder.root_agent_id)
        with recorder._lock:
            tracked_parent = recorder._agent_parents.get(agent_id)
            tracked_depth = recorder._agent_depths.get(agent_id, 0)
            tracked_role = recorder._agent_roles.get(agent_id)
        parent_agent_id = (
            (str(meta["parent_agent_id"]) if meta["parent_agent_id"] is not None else None)
            if "parent_agent_id" in meta
            else tracked_parent
        )
        depth = int(meta["depth"]) if meta.get("depth") is not None else tracked_depth
        role = str(meta["role"]) if meta.get("role") not in (None, "") else tracked_role
        raw_cfg, raw_res = _extract_raw_model_fields(meta)
        with recorder._lock:
            inherited = _resolve_inherited_model(
                agent_id,
                parent_agent_id,
                agent_resolved_models=recorder._agent_models,
                agent_parents=recorder._agent_parents,
                root_id=recorder.root_agent_id,
                root_seed_model=recorder._root_seed_model,
            )
        if not raw_cfg and not raw_res:
            eff_res = inherited or recorder.expected_model
            eff_cfg = (
                eff_res
                if (agent_id != recorder.root_agent_id and inherited)
                else recorder.expected_model
            )
        else:
            eff_cfg = raw_cfg or (raw_res if _is_inherit_model(raw_res) else "")
            if raw_res and not _is_inherit_model(raw_res):
                eff_res = raw_res
            elif _is_inherit_model(raw_res) or _is_inherit_model(raw_cfg):
                eff_res = inherited or (
                    raw_cfg if raw_cfg and not _is_inherit_model(raw_cfg) else recorder.expected_model
                )
            else:
                eff_res = raw_cfg
        with recorder._lock:
            if parent_agent_id is not None or agent_id not in recorder._agent_parents:
                recorder._agent_parents[agent_id] = parent_agent_id
            recorder._agent_depths[agent_id] = depth
            if role:
                recorder._agent_roles[agent_id] = role
            if eff_res and not _is_inherit_model(eff_res):
                recorder._agent_models[agent_id] = eff_res
        call_id = _extract_call_id(meta)
        obj_id = None if isinstance(tool_call, primitive_types) else id(tool_call)
        ts = meta.get("ts")

        flight_entry: dict[str, Any] = {
            "call_id": call_id,
            "obj_id": obj_id,
            "_obj": None if obj_id is None else tool_call,
            "tool_name": tool_name,
            "arguments": args,
            "agent_id": agent_id,
            "parent_agent_id": parent_agent_id,
            "depth": depth,
            "role": role,
            "configured_model": eff_cfg,
            "resolved_model": eff_res,
            "t0": time.monotonic(),
            "spawn_entries": [],
        }
        with flight_lock:
            in_flight.append(flight_entry)

        event = recorder.record_tool_call(
            tool_name,
            args,
            agent_id=agent_id,
            parent_agent_id=parent_agent_id,
            depth=depth,
            role=role,
            configured_model=eff_cfg,
            resolved_model=eff_res,
            ts=ts,
        )

        if tool_name == "invoke_subagent":
            spawns = recorder.emit_subagent_spawns_from_call(
                args,
                parent_agent_id=agent_id,
                parent_depth=depth,
                parent_resolved_model=event.resolved_model,
                ts=ts,
            )
            raw_entries = _normalize_subagent_entries(args)
            spawn_entries = [
                {
                    "placeholder_agent_id": sp.agent_id,
                    "has_explicit_id": bool(
                        (raw_entries[idx] if idx < len(raw_entries) else {}).get("agent_id")
                        or (raw_entries[idx] if idx < len(raw_entries) else {}).get("conversation_id")
                        or (raw_entries[idx] if idx < len(raw_entries) else {}).get("conversationId")
                    ),
                    "parent_agent_id": sp.parent_agent_id,
                    "depth": sp.depth,
                    "role": sp.role,
                    "configured_model": sp.configured_model,
                    "resolved_model": sp.resolved_model,
                    "ts": sp.ts,
                }
                for idx, sp in enumerate(spawns)
            ]
            with flight_lock:
                flight_entry["spawn_entries"] = spawn_entries

        return event

    def after_tool_call(tool_result: Any, result: Any = None, **kwargs: Any) -> ToolTraceEvent:
        if result is not None and "result" not in kwargs:
            kwargs["result"] = result
        tool_name, args, meta = _extract_payload(tool_result, kwargs)
        call_id = _extract_call_id(meta)
        cand_obj_ids = _candidate_obj_ids(tool_result, kwargs)
        meta_agent_id = str(meta["agent_id"]) if meta.get("agent_id") else None

        matched: dict[str, Any] | None = None
        with flight_lock:
            match_idx = _find_match_index(call_id, cand_obj_ids, tool_name, meta_agent_id)
            if match_idx != -1:
                matched = in_flight.pop(match_idx)

        duration_ms = meta.get("duration_ms")
        if duration_ms is None and meta.get("duration_s") is not None:
            duration_ms = float(meta["duration_s"]) * 1000.0
        if duration_ms is None and matched is not None:
            duration_ms = round(max(0.0, (time.monotonic() - matched["t0"]) * 1000.0), 3)

        if not args and matched is not None:
            args = matched["arguments"]

        effective_tool_name = (
            matched["tool_name"]
            if tool_name == "tool" and matched is not None and matched.get("tool_name")
            else tool_name
        )

        error = meta.get("error")
        success = meta.get("success")
        explicit_status = meta.get("status")
        if explicit_status in ("ok", "error", "spawned"):
            status: EventStatus = explicit_status
        elif error is not None or success is False or isinstance(tool_result, Exception):
            status = "error"
        else:
            status = "ok"

        effective_agent_id = str(meta.get("agent_id") or (matched["agent_id"] if matched else recorder.root_agent_id))
        with recorder._lock:
            tracked_parent = recorder._agent_parents.get(effective_agent_id)
            tracked_depth = recorder._agent_depths.get(effective_agent_id, 0)
            tracked_role = recorder._agent_roles.get(effective_agent_id)
        effective_parent = (
            (str(meta["parent_agent_id"]) if meta["parent_agent_id"] is not None else None)
            if "parent_agent_id" in meta
            else (matched["parent_agent_id"] if matched is not None else tracked_parent)
        )
        effective_depth = (
            int(meta["depth"])
            if meta.get("depth") is not None
            else (matched["depth"] if matched is not None else tracked_depth)
        )
        effective_role = (
            str(meta["role"])
            if meta.get("role") not in (None, "")
            else (matched["role"] if matched is not None else tracked_role)
        )

        raw_cfg, raw_res = _extract_raw_model_fields(meta)
        if not raw_cfg and not raw_res and matched is not None:
            eff_cfg = matched["configured_model"]
            eff_res = matched["resolved_model"]
        else:
            eff_cfg = (
                raw_cfg
                or (raw_res if _is_inherit_model(raw_res) else "")
                or (matched["configured_model"] if matched is not None else recorder.expected_model)
            )
            paired = _paired_result_model(matched, raw_cfg, raw_res)
            if paired:
                eff_res = paired
            elif raw_res and not _is_inherit_model(raw_res):
                eff_res = raw_res
            elif _is_inherit_model(raw_res) or _is_inherit_model(raw_cfg):
                with recorder._lock:
                    inherited = _resolve_inherited_model(
                        effective_agent_id,
                        effective_parent,
                        agent_resolved_models=recorder._agent_models,
                        agent_parents=recorder._agent_parents,
                        root_id=recorder.root_agent_id,
                        root_seed_model=recorder._root_seed_model,
                    )
                eff_res = (
                    inherited
                    or (matched["resolved_model"] if matched is not None else "")
                    or recorder.expected_model
                )
            elif raw_cfg and not _is_inherit_model(raw_cfg):
                eff_res = raw_cfg
            else:
                eff_res = (
                    (matched["resolved_model"] if matched is not None else "")
                    or recorder.expected_model
                )
        if (raw_res and not _is_inherit_model(raw_res)) or (
            not raw_res and raw_cfg and not _is_inherit_model(raw_cfg)
        ):
            with recorder._lock:
                recorder._agent_models[effective_agent_id] = eff_res

        result_event = recorder.record_tool_result(
            effective_tool_name,
            args,
            agent_id=effective_agent_id,
            parent_agent_id=effective_parent,
            depth=effective_depth,
            role=effective_role,
            configured_model=eff_cfg,
            resolved_model=eff_res,
            status=status,
            duration_ms=float(duration_ms) if duration_ms is not None else None,
            ts=meta.get("ts"),
        )
        if (
            effective_tool_name == "invoke_subagent"
            and matched is not None
            and matched.get("spawn_entries")
        ):
            payload_obj = _extract_result_payload(meta)
            cids = _extract_child_conversation_ids(payload_obj if payload_obj is not None else meta)
            if cids:
                recorder.link_subagent_spawns(matched["spawn_entries"], cids)
        return result_event

    return {
        "before_tool_call": before_tool_call,
        "after_tool_call": after_tool_call,
    }
