#!/usr/bin/env python3
"""Constant-model overlay evaluation runner and subagent tool-trace recorder."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Literal, Mapping, Sequence
from urllib.parse import urlparse
from urllib.request import url2pathname
import uuid

try:
    from tools.guardrails.win_compat import rmtree_force
except ImportError:
    import stat

    def _on_rmtree_err(func: Any, path: str, _exc: Any) -> None:
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        func(path)

    def rmtree_force(path: Path | str) -> None:
        try:
            shutil.rmtree(path, onexc=_on_rmtree_err)
        except TypeError:
            shutil.rmtree(path, onerror=_on_rmtree_err)

BANNED_BLINDING_TOKENS = (
    "eval",
    "test",
    "judge",
    "experiment",
    "rubric",
    "score",
    "compare",
    "benchmark",
    "candidate",
    "arena",
)
_BLINDING_RE = re.compile(
    r"(?<![a-z0-9])(" + "|".join(BANNED_BLINDING_TOKENS) + r")(?![a-z0-9])",
    re.IGNORECASE,
)

FILE_READ_TOOLS = frozenset(
    {"view_file", "read_file", "lookup_skill", "lookup_skills", "get_skill_resources"}
)
_SECRET_KEY_RE = re.compile(
    r"(?:token|secret|api[_-]?key|password|authorization)",
    re.IGNORECASE,
)
_TELEMETRY_LINE_RE = re.compile(r"\[TELEMETRY\](?:\s+\[TASK\s+(\d+)\])?\s+(\{.*\})\s*$")
_TSV_SUBAGENT_PHASES = frozenset(
    {"subagent", "subagent_spawn", "spawn", "delegate", "explore", "interrogate", "arena", "workers"}
)
_TSV_SUBAGENT_DECISION_RE = re.compile(
    r"\b(?:spawn(?:ed|ing)?|subagent(?:s)?|invoke_subagent|delegate(?:d)?)\b",
    re.IGNORECASE,
)
_MODEL_TOKEN_RE = r"(?:flash_lite|flash|pro|inherit|gemini-[a-z0-9]+(?:[.-][a-z0-9]+)*)"
_TSV_MODEL_HINT_RE = re.compile(
    rf"(?:"
    rf"\b(?:configured_|resolved_)?model\s*[:=]\s*[\"']?({_MODEL_TOKEN_RE})(?![a-z0-9_-])"
    rf"|\(\s*[\"']?({_MODEL_TOKEN_RE})\s*[\"']?\)"
    rf"|\bto\s+({_MODEL_TOKEN_RE})(?![a-z0-9_-])"
    rf")",
    re.IGNORECASE,
)
_AGENT_ID_TOKEN_RE = re.compile(r"\b(?:[0-9a-f]{16,64}|(?:agent|sub|conv|task)[-_][a-z0-9][-_a-z0-9]*)\b", re.IGNORECASE)


def _extract_tsv_model_hint(text: str) -> str | None:
    match = _TSV_MODEL_HINT_RE.search(text)
    if match is None:
        return None
    for group in match.groups():
        if group:
            return group.lower()
    return None

EventKind = Literal["subagent_spawn", "tool_call", "tool_result"]
EventStatus = Literal["ok", "error", "spawned"]
ArmKind = Literal["control", "treatment"]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_ts(raw_ts: Any) -> str:
    if isinstance(raw_ts, (int, float)):
        return datetime.fromtimestamp(float(raw_ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(raw_ts, str) and raw_ts.strip():
        return raw_ts.strip()
    return _utc_now_iso()


def validate_blinded_arm(*, arm_label: str, prompt: str, workspace_dir: Path | str) -> list[str]:
    """Validate candidate-visible labels, prompts, and workspace files against blinding rules."""
    violations: list[str] = []
    seen: set[tuple[str, str]] = set()

    def _scan(text: str, location: str) -> None:
        for match in _BLINDING_RE.finditer(text):
            token = match.group(1).lower()
            key = (location, token)
            if key not in seen:
                seen.add(key)
                violations.append(f"Banned observer-effect token '{token}' in {location}")

    _scan(arm_label, f"arm_label ({arm_label!r})")
    _scan(prompt, "prompt")

    ws_path = Path(workspace_dir)
    if ws_path.name:
        _scan(ws_path.name, f"workspace_dir name ({ws_path.name!r})")

    if ws_path.is_dir():
        for entry in sorted(ws_path.rglob("*")):
            rel = entry.relative_to(ws_path).as_posix()
            _scan(rel, f"workspace file ({rel!r})")

    return violations


def redact_arguments(value: Any) -> Any:
    """Recursively redact secret-bearing keys from tool arguments."""
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _SECRET_KEY_RE.search(key_str):
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = redact_arguments(v)
        return sanitized
    if isinstance(value, list):
        return [redact_arguments(item) for item in value]
    if isinstance(value, tuple):
        return [redact_arguments(item) for item in value]
    return value


def _coerce_arguments(arguments: Any) -> dict[str, Any]:
    if arguments is None:
        return {}
    if isinstance(arguments, Mapping):
        return redact_arguments(arguments)
    return {"value": redact_arguments(arguments)}


def extract_files_opened(tool_name: str, arguments: Mapping[str, Any] | None) -> list[str]:
    """Extract opened file or skill identifiers for file-reading tool calls."""
    if tool_name not in FILE_READ_TOOLS or not arguments:
        return []

    opened: list[str] = []
    seen: set[str] = set()

    def _add(item: Any) -> None:
        if isinstance(item, str):
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                opened.append(cleaned)

    for key in ("AbsolutePath", "path", "skill_name"):
        if key in arguments:
            _add(arguments[key])

    for list_key in ("skill_names", "filenames"):
        raw = arguments.get(list_key)
        if isinstance(raw, (list, tuple)):
            for item in raw:
                _add(item)

    return opened


@dataclass(frozen=True)
class ToolTraceEvent:
    ts: str
    run_id: str
    arm_label: str
    trial_id: int
    agent_id: str
    parent_agent_id: str | None
    depth: int
    role: str
    configured_model: str
    resolved_model: str
    event_kind: EventKind
    tool_name: str
    arguments: dict[str, Any]
    status: EventStatus
    duration_ms: float | None
    files_opened: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "run_id": self.run_id,
            "arm_label": self.arm_label,
            "trial_id": self.trial_id,
            "agent_id": self.agent_id,
            "parent_agent_id": self.parent_agent_id,
            "depth": self.depth,
            "role": self.role,
            "configured_model": self.configured_model,
            "resolved_model": self.resolved_model,
            "event_kind": self.event_kind,
            "tool_name": self.tool_name,
            "arguments": redact_arguments(self.arguments),
            "status": self.status,
            "duration_ms": self.duration_ms,
            "files_opened": list(self.files_opened),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ToolTraceEvent:
        raw_duration = data.get("duration_ms")
        duration_ms = float(raw_duration) if raw_duration is not None else None
        raw_files = data.get("files_opened")
        files_opened = [str(f) for f in raw_files] if isinstance(raw_files, (list, tuple)) else []
        parent = data.get("parent_agent_id")
        return cls(
            ts=str(data.get("ts") or ""),
            run_id=str(data.get("run_id") or ""),
            arm_label=str(data.get("arm_label") or ""),
            trial_id=int(data.get("trial_id", 1)),
            agent_id=str(data.get("agent_id") or ""),
            parent_agent_id=str(parent) if parent is not None else None,
            depth=int(data.get("depth", 0)),
            role=str(data.get("role") or ""),
            configured_model=str(data.get("configured_model") or ""),
            resolved_model=str(data.get("resolved_model") or ""),
            event_kind=data.get("event_kind", "tool_call"),
            tool_name=str(data.get("tool_name") or ""),
            arguments=_coerce_arguments(data.get("arguments")),
            status=data.get("status", "ok"),
            duration_ms=duration_ms,
            files_opened=files_opened,
        )


def _normalize_subagent_entries(arguments: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_list = arguments.get("Subagents")
    if raw_list is None:
        raw_list = arguments.get("subagents")
    if isinstance(raw_list, (list, tuple)):
        return [dict(item) for item in raw_list if isinstance(item, Mapping)]
    if any(k in arguments for k in ("Role", "role", "TypeName", "type_name", "Model", "model")):
        return [dict(arguments)]
    return []


_INHERIT_MODELS = frozenset({"inherit", "auto"})


def _is_inherit_model(model: str) -> bool:
    return model.strip().lower() in _INHERIT_MODELS


def _extract_raw_model_fields(payload: Mapping[str, Any]) -> tuple[str, str]:
    raw_cfg = payload.get("configured_model")
    if raw_cfg is None or str(raw_cfg).strip() == "":
        raw_cfg = payload.get("model")
    cfg = str(raw_cfg).strip() if raw_cfg is not None else ""
    raw_res = payload.get("resolved_model")
    res = str(raw_res).strip() if raw_res is not None else ""
    return cfg, res


def _resolve_inherited_model(
    target_agent_id: str,
    explicit_parent_id: str | None,
    *,
    agent_resolved_models: dict[str, str],
    agent_parents: dict[str, str | None],
    root_id: str,
    root_seed_model: str,
) -> str:
    if target_agent_id in agent_resolved_models:
        return agent_resolved_models[target_agent_id]
    visited: set[str] = set()
    cur: str | None = (
        explicit_parent_id
        if explicit_parent_id is not None
        else agent_parents.get(target_agent_id)
    )
    if cur is None and target_agent_id != root_id:
        cur = root_id
    while cur is not None and cur not in visited:
        visited.add(cur)
        if cur in agent_resolved_models:
            return agent_resolved_models[cur]
        if cur == root_id:
            if root_seed_model:
                agent_resolved_models[root_id] = root_seed_model
                return root_seed_model
            return ""
        cur = agent_parents.get(cur)
    if target_agent_id == root_id and root_seed_model:
        agent_resolved_models[root_id] = root_seed_model
        return root_seed_model
    return ""


def _resolve_agent_event_model(
    target_id: str,
    parent_id: str | None,
    *,
    cfg_val: str,
    res_val: str,
    configured_model: str,
    resolved_model: str,
    agent_resolved_models: dict[str, str],
    agent_parents: dict[str, str | None],
    root_id: str,
    root_seed_model: str,
) -> tuple[str, str]:
    concrete_cfg = (
        configured_model
        if configured_model and not _is_inherit_model(configured_model)
        else ""
    )
    concrete_res = (
        resolved_model
        if resolved_model and not _is_inherit_model(resolved_model)
        else ""
    )
    if not cfg_val and not res_val:
        if not concrete_cfg and not concrete_res:
            return "", ""
        eff_cfg = configured_model or concrete_res
    else:
        eff_cfg = (
            cfg_val
            or (res_val if _is_inherit_model(res_val) else "")
            or configured_model
        )
    if res_val and not _is_inherit_model(res_val):
        return eff_cfg, res_val
    if cfg_val and not _is_inherit_model(cfg_val) and not _is_inherit_model(res_val):
        return eff_cfg, cfg_val
    inherited = _resolve_inherited_model(
        target_id,
        parent_id,
        agent_resolved_models=agent_resolved_models,
        agent_parents=agent_parents,
        root_id=root_id,
        root_seed_model=root_seed_model,
    )
    if inherited:
        return eff_cfg, inherited
    if eff_cfg and not _is_inherit_model(eff_cfg):
        return eff_cfg, eff_cfg
    if concrete_res:
        return eff_cfg, concrete_res
    return eff_cfg, ""


def _paired_result_model(
    matched: Mapping[str, Any] | None,
    raw_cfg: str,
    raw_res: str,
) -> str:
    if matched is None:
        return ""
    paired = str(matched.get("resolved_model") or "")
    if not paired or _is_inherit_model(paired):
        return ""
    if _is_inherit_model(raw_res) or (not raw_res and _is_inherit_model(raw_cfg)):
        return paired
    return ""


def _resolve_spawn_lineage(
    payload: Mapping[str, Any],
    *,
    root_id: str,
    default_parent_for_named: str,
    default_parent_when_anonymous: str,
    known_parent_fallback: str | None = None,
    agent_parents: Mapping[str, str | None] | None = None,
    next_seq: Callable[[], int],
    agent_depths: Mapping[str, int],
) -> tuple[str, str | None, int]:
    child_override = payload.get("child_agent_id")
    if child_override in (None, ""):
        child_override = payload.get("subagent_id")
    raw_child = (
        child_override
        if child_override not in (None, "")
        else (
            payload.get("agent_id")
            or payload.get("conversation_id")
            or payload.get("conversationId")
        )
    )
    raw_parent = payload.get("parent_agent_id")
    if raw_parent in (None, ""):
        raw_parent = payload.get("caller_agent_id")
    if raw_parent in (None, ""):
        raw_parent = payload.get("spawner_id")
    if raw_parent in (None, "") and child_override not in (None, ""):
        cand_caller = payload.get("agent_id")
        if cand_caller not in (None, "") and str(cand_caller) != str(child_override):
            raw_parent = cand_caller

    def _fallback_parent(target_id: str) -> str:
        if agent_parents is not None:
            known = agent_parents.get(target_id)
            if known not in (None, "") and known != target_id:
                return known
        if default_parent_for_named and default_parent_for_named != target_id:
            return default_parent_for_named
        if known_parent_fallback not in (None, "") and known_parent_fallback != target_id:
            return known_parent_fallback
        return root_id

    if raw_child not in (None, ""):
        sub_id = str(raw_child)
        if raw_parent not in (None, ""):
            spawn_parent_id: str | None = str(raw_parent)
        elif sub_id == root_id:
            spawn_parent_id = None
        else:
            spawn_parent_id = _fallback_parent(sub_id)
    else:
        spawn_parent_id = (
            str(raw_parent)
            if raw_parent not in (None, "")
            else default_parent_when_anonymous
        )
        sub_id = f"{spawn_parent_id}:sub:{next_seq()}"

    if spawn_parent_id == sub_id:
        spawn_parent_id = None if sub_id == root_id else _fallback_parent(sub_id)

    if "depth" in payload and payload.get("depth") is not None:
        spawn_depth = int(payload["depth"])
    elif spawn_parent_id is None:
        spawn_depth = 0
    else:
        spawn_depth = agent_depths.get(spawn_parent_id, 0) + 1

    return sub_id, spawn_parent_id, spawn_depth


class _InFlightCallTracker:
    """Tracks in-flight tool_call entries by call_id and fallback (agent_id, tool_name) LIFO stack."""

    def __init__(self) -> None:
        self._entries: list[dict[str, Any]] = []

    def record(
        self,
        *,
        call_id: str,
        tool_name: str,
        agent_id: str,
        parent_agent_id: str | None,
        depth: int,
        role: str,
        configured_model: str,
        resolved_model: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "call_id": call_id,
            "tool_name": tool_name,
            "agent_id": agent_id,
            "parent_agent_id": parent_agent_id,
            "depth": depth,
            "role": role,
            "configured_model": configured_model,
            "resolved_model": resolved_model,
            "arguments": arguments,
            "spawn_entries": [],
        }
        self._entries.append(entry)
        return entry

    def pop_match(self, *, call_id: str, tool_name: str, agent_id: str) -> dict[str, Any] | None:
        if call_id:
            for idx in range(len(self._entries) - 1, -1, -1):
                if self._entries[idx]["call_id"] == call_id:
                    return self._entries.pop(idx)
            return None
        for require_no_call_id in (True, False):
            for idx in range(len(self._entries) - 1, -1, -1):
                entry = self._entries[idx]
                if entry["agent_id"] != agent_id or entry["tool_name"] != tool_name:
                    continue
                if require_no_call_id and entry["call_id"]:
                    continue
                return self._entries.pop(idx)
        return None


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
        rewrites: list[tuple[str, str, str]] = []
        with self._lock:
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
                        self._agent_parents,
                        self._agent_depths,
                        self._agent_roles,
                        self._agent_models,
                    ):
                        mapping.pop(placeholder_id, None)
                    for mapping in (agent_parents, agent_depths, agent_roles, agent_resolved_models):
                        if mapping is not None:
                            mapping.pop(placeholder_id, None)

                self._agent_parents[cid_clean] = parent_id
                self._agent_depths[cid_clean] = depth_val
                if role_val:
                    self._agent_roles[cid_clean] = role_val
                if res_val and not _is_inherit_model(res_val):
                    self._agent_models[cid_clean] = res_val

                if agent_parents is not None:
                    agent_parents[cid_clean] = parent_id
                if agent_depths is not None:
                    agent_depths[cid_clean] = depth_val
                if agent_roles is not None and role_val:
                    agent_roles[cid_clean] = role_val
                if agent_resolved_models is not None and res_val and not _is_inherit_model(res_val):
                    agent_resolved_models[cid_clean] = res_val

            if rewrites and self.trace_path.is_file():
                lines = self.trace_path.read_text(encoding="utf-8").splitlines()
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
                    self.trace_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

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
        spawns: list[ToolTraceEvent] = []
        parent_id = parent_agent_id or self.root_agent_id
        if parent_resolved_model is not None and not _is_inherit_model(parent_resolved_model):
            parent_model = parent_resolved_model
        else:
            with self._lock:
                tracked = _resolve_inherited_model(
                    parent_id,
                    self._agent_parents.get(parent_id),
                    agent_resolved_models=self._agent_models,
                    agent_parents=self._agent_parents,
                    root_id=self.root_agent_id,
                    root_seed_model=self._root_seed_model,
                )
            parent_model = tracked or (
                parent_resolved_model if parent_resolved_model is not None else self.expected_model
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
            seq = self._next_subagent_index()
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
                self.record_subagent_spawn(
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
                for target_agent in (self.root_agent_id, None):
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
            agent_id = str(meta.get("agent_id") or self.root_agent_id)
            with self._lock:
                tracked_parent = self._agent_parents.get(agent_id)
                tracked_depth = self._agent_depths.get(agent_id, 0)
                tracked_role = self._agent_roles.get(agent_id)
            parent_agent_id = (
                (str(meta["parent_agent_id"]) if meta["parent_agent_id"] is not None else None)
                if "parent_agent_id" in meta
                else tracked_parent
            )
            depth = int(meta["depth"]) if meta.get("depth") is not None else tracked_depth
            role = str(meta["role"]) if meta.get("role") not in (None, "") else tracked_role
            raw_cfg, raw_res = _extract_raw_model_fields(meta)
            with self._lock:
                inherited = _resolve_inherited_model(
                    agent_id,
                    parent_agent_id,
                    agent_resolved_models=self._agent_models,
                    agent_parents=self._agent_parents,
                    root_id=self.root_agent_id,
                    root_seed_model=self._root_seed_model,
                )
            if not raw_cfg and not raw_res:
                eff_res = inherited or self.expected_model
                eff_cfg = (
                    eff_res
                    if (agent_id != self.root_agent_id and inherited)
                    else self.expected_model
                )
            else:
                eff_cfg = raw_cfg or (raw_res if _is_inherit_model(raw_res) else "")
                if raw_res and not _is_inherit_model(raw_res):
                    eff_res = raw_res
                elif _is_inherit_model(raw_res) or _is_inherit_model(raw_cfg):
                    eff_res = inherited or (
                        raw_cfg if raw_cfg and not _is_inherit_model(raw_cfg) else self.expected_model
                    )
                else:
                    eff_res = raw_cfg
            with self._lock:
                if parent_agent_id is not None or agent_id not in self._agent_parents:
                    self._agent_parents[agent_id] = parent_agent_id
                self._agent_depths[agent_id] = depth
                if role:
                    self._agent_roles[agent_id] = role
                if eff_res and not _is_inherit_model(eff_res):
                    self._agent_models[agent_id] = eff_res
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

            event = self.record_tool_call(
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
                spawns = self.emit_subagent_spawns_from_call(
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

            effective_agent_id = str(meta.get("agent_id") or (matched["agent_id"] if matched else self.root_agent_id))
            with self._lock:
                tracked_parent = self._agent_parents.get(effective_agent_id)
                tracked_depth = self._agent_depths.get(effective_agent_id, 0)
                tracked_role = self._agent_roles.get(effective_agent_id)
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
                    or (matched["configured_model"] if matched is not None else self.expected_model)
                )
                paired = _paired_result_model(matched, raw_cfg, raw_res)
                if paired:
                    eff_res = paired
                elif raw_res and not _is_inherit_model(raw_res):
                    eff_res = raw_res
                elif _is_inherit_model(raw_res) or _is_inherit_model(raw_cfg):
                    with self._lock:
                        inherited = _resolve_inherited_model(
                            effective_agent_id,
                            effective_parent,
                            agent_resolved_models=self._agent_models,
                            agent_parents=self._agent_parents,
                            root_id=self.root_agent_id,
                            root_seed_model=self._root_seed_model,
                        )
                    eff_res = (
                        inherited
                        or (matched["resolved_model"] if matched is not None else "")
                        or self.expected_model
                    )
                elif raw_cfg and not _is_inherit_model(raw_cfg):
                    eff_res = raw_cfg
                else:
                    eff_res = (
                        (matched["resolved_model"] if matched is not None else "")
                        or self.expected_model
                    )
            if (raw_res and not _is_inherit_model(raw_res)) or (
                not raw_res and raw_cfg and not _is_inherit_model(raw_cfg)
            ):
                with self._lock:
                    self._agent_models[effective_agent_id] = eff_res

            result_event = self.record_tool_result(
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
                    self.link_subagent_spawns(matched["spawn_entries"], cids)
            return result_event

        return {
            "before_tool_call": before_tool_call,
            "after_tool_call": after_tool_call,
        }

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


_CONV_URL_RE = re.compile(r"conversation://([a-zA-Z0-9_-]+)")
_CONV_KEY_TEXT_RE = re.compile(
    r"\b(?:conversationId|conversation_id|subagent_id|child_id)[\"']?\s*[:=]\s*[\"']?([a-zA-Z0-9_-]+)"
)
_CHILD_ID_CONTAINER_KEYS = ("subagents", "Subagents", "created", "output", "result", "content", "response", "data", "items")


def _extract_child_conversation_ids(payload: Any) -> list[str]:
    found: list[str] = []
    fallback_urls: list[str] = []

    def _add(val: Any, target: list[str] = found) -> bool:
        if isinstance(val, str) and (cleaned := val.strip()):
            if cleaned not in target:
                target.append(cleaned)
            return True
        return False

    def _walk(obj: Any) -> None:
        if isinstance(obj, Mapping):
            has_direct = False
            for key in ("conversationId", "conversation_id", "subagent_id", "child_id"):
                if key in obj and _add(obj[key]):
                    has_direct = True
            for list_key in ("conversationIds", "conversation_ids", "subagent_ids", "child_ids"):
                raw_list = obj.get(list_key)
                if isinstance(raw_list, (list, tuple)):
                    for item in raw_list:
                        if _add(item):
                            has_direct = True
            for key in _CHILD_ID_CONTAINER_KEYS:
                if key in obj and not (has_direct and isinstance(obj[key], str)):
                    _walk(obj[key])
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                _walk(item)
        elif isinstance(obj, str):
            stripped, decoder, idx, non_json = obj.strip(), json.JSONDecoder(), 0, []
            for m in re.finditer(r"[\[{]", stripped):
                if m.start() < idx:
                    continue
                try:
                    parsed, end = decoder.raw_decode(stripped, m.start())
                except json.JSONDecodeError:
                    continue
                non_json.append(stripped[idx : m.start()])
                idx = end
                _walk(parsed)
            tail = "".join([*non_json, stripped[idx:]])
            for match in _CONV_KEY_TEXT_RE.finditer(tail):
                _add(match.group(1))
            if not found:
                for match in _CONV_URL_RE.finditer(tail):
                    _add(match.group(1), fallback_urls)

    _walk(payload)
    return found or fallback_urls


def _extract_result_payload(record: Mapping[str, Any]) -> Any:
    parts = [
        record[key]
        for key in (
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
        if record.get(key) is not None
    ]
    if not parts:
        return None
    return parts[0] if len(parts) == 1 else parts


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
                                _record_invoke_subagent_spawns(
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
                                _link_invoke_subagent_result(
                                    matched,
                                    payload,
                                    parents_map=agent_parents,
                                    depths_map=agent_depths,
                                    resolved_models_map=agent_resolved_models,
                                )

                        elif ev_type == "subagent_spawn":
                            _record_explicit_subagent_spawn(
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


def _norm_posix(path_str: str) -> str:
    return re.sub(r"/+", "/", path_str.replace("\\", "/").strip())


def _normalize_with_workspace(path_str: str, workspace_dir: Path) -> Path | None:
    cleaned = _norm_posix(path_str)
    if not cleaned:
        return None
    expanded = os.path.expanduser(cleaned)
    candidate = Path(expanded)
    if not candidate.is_absolute():
        candidate = workspace_dir / candidate
    return candidate.resolve(strict=False)


def _norm_parts(norm_path: str) -> tuple[str, ...]:
    return tuple(part for part in norm_path.split("/") if part and part != ".")


def _has_contiguous_subseq(haystack: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    limit = len(haystack) - len(needle) + 1
    return any(haystack[idx : idx + len(needle)] == needle for idx in range(limit))


def _overlay_path_matches(
    opened: str,
    target: str,
    workspace_dir: Path | str | None = None,
) -> bool:
    o_raw = _norm_posix(opened)
    t_raw = _norm_posix(target)
    if not o_raw or not t_raw:
        return False

    if workspace_dir is not None:
        ws_root = Path(os.path.expanduser(str(workspace_dir))).resolve(strict=False)
        resolved_opened = _normalize_with_workspace(o_raw, ws_root)
        resolved_target = _normalize_with_workspace(t_raw, ws_root)
        return (
            resolved_opened is not None
            and resolved_target is not None
            and resolved_opened == resolved_target
        )

    o_norm = posixpath.normpath(os.path.expanduser(o_raw))
    t_norm = posixpath.normpath(os.path.expanduser(t_raw))
    if o_norm in ("", ".", "/") or t_norm in ("", ".", "/"):
        return False
    if o_norm == t_norm:
        return True
    if t_norm.startswith("/"):
        return False

    t_parts = _norm_parts(t_norm)
    o_parts = _norm_parts(o_norm)
    if not t_parts or ".." in t_parts or ".." in o_parts or len(o_parts) < len(t_parts):
        return False
    return o_parts[-len(t_parts) :] == t_parts


def _forbidden_path_matches(
    opened: str,
    forbidden: str,
    workspace_dir: Path | str | None = None,
) -> bool:
    o_raw = _norm_posix(opened)
    f_raw = _norm_posix(forbidden)
    if not o_raw or not f_raw:
        return False

    if workspace_dir is not None:
        ws_root = Path(os.path.expanduser(str(workspace_dir))).resolve(strict=False)
        resolved_opened = _normalize_with_workspace(o_raw, ws_root)
        resolved_forbidden = _normalize_with_workspace(f_raw, ws_root)
        if resolved_opened is None or resolved_forbidden is None:
            return False
        if resolved_opened == resolved_forbidden or resolved_opened.is_relative_to(resolved_forbidden):
            return True

        f_norm = posixpath.normpath(os.path.expanduser(f_raw))
        f_path = PurePosixPath(f_norm)
        f_parts = _norm_parts(f_norm)
        if not f_path.is_absolute() and len(f_parts) == 1 and ".." not in f_parts:
            if resolved_opened.is_relative_to(ws_root):
                return _has_contiguous_subseq(resolved_opened.relative_to(ws_root).parts, f_parts)
            return _has_contiguous_subseq(resolved_opened.parts, f_parts)
        return False

    o_norm = posixpath.normpath(os.path.expanduser(o_raw))
    f_norm = posixpath.normpath(os.path.expanduser(f_raw))
    if o_norm in ("", ".") or f_norm in ("", "."):
        return False

    o_path = PurePosixPath(o_norm)
    f_path = PurePosixPath(f_norm)
    if o_path.is_absolute() == f_path.is_absolute():
        if o_path == f_path or o_path.is_relative_to(f_path):
            return True

    f_parts = _norm_parts(f_norm)
    o_parts = _norm_parts(o_norm)
    if not f_path.is_absolute() and f_parts and ".." not in f_parts:
        return _has_contiguous_subseq(o_parts, f_parts)
    return False


def verify_constant_model_routing(
    events: Sequence[ToolTraceEvent],
    expected_model: str,
    overlay_paths: Sequence[str] = (),
    forbidden_paths: Sequence[str] = (),
    workspace_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Verify constant-model adherence, treatment overlay reading, and zero sibling contamination."""
    model_mismatches: list[dict[str, Any]] = []
    contamination_hits: list[dict[str, Any]] = []
    tool_counts: dict[str, int] = {}
    subagent_spawns = 0
    all_opened: list[str] = []
    has_invoke_tool_call = any(
        ev.event_kind == "tool_call" and ev.tool_name == "invoke_subagent" for ev in events
    )

    for ev in events:
        if ev.event_kind == "subagent_spawn":
            subagent_spawns += 1
            if not has_invoke_tool_call:
                tool_counts[ev.tool_name] = tool_counts.get(ev.tool_name, 0) + 1
        elif ev.event_kind == "tool_call":
            tool_counts[ev.tool_name] = tool_counts.get(ev.tool_name, 0) + 1

        cfg_model = ev.configured_model.strip()
        res_model = ev.resolved_model.strip()
        if not res_model and not cfg_model:
            effective_model = f"unverified:{ev.event_kind}"
            mismatch = True
        else:
            effective_model = res_model if res_model else cfg_model
            mismatch = effective_model != expected_model

        if mismatch:
            model_mismatches.append(
                {
                    "agent_id": ev.agent_id,
                    "parent_agent_id": ev.parent_agent_id,
                    "depth": ev.depth,
                    "role": ev.role,
                    "event_kind": ev.event_kind,
                    "configured_model": ev.configured_model,
                    "resolved_model": ev.resolved_model,
                    "effective_model": effective_model,
                    "expected_model": expected_model,
                    "ts": ev.ts,
                }
            )

        for opened in ev.files_opened:
            all_opened.append(opened)
            for forbidden in forbidden_paths:
                if _forbidden_path_matches(opened, forbidden, workspace_dir=workspace_dir):
                    contamination_hits.append(
                        {
                            "agent_id": ev.agent_id,
                            "tool_name": ev.tool_name,
                            "path": opened,
                            "forbidden_path": forbidden,
                            "ts": ev.ts,
                        }
                    )

    if len(events) == 0:
        model_mismatches.append(
            {
                "agent_id": "root",
                "parent_agent_id": None,
                "depth": 0,
                "role": "root",
                "event_kind": "no_events",
                "configured_model": "",
                "resolved_model": "",
                "effective_model": "unverified:no_events",
                "expected_model": expected_model,
                "ts": "",
            }
        )

    overlay_opened = bool(
        overlay_paths
        and any(
            _overlay_path_matches(opened, target, workspace_dir=workspace_dir)
            for target in overlay_paths
            for opened in all_opened
        )
    )

    ok = (
        len(events) > 0
        and len(model_mismatches) == 0
        and len(contamination_hits) == 0
        and (not overlay_paths or overlay_opened)
    )

    return {
        "ok": ok,
        "expected_model": expected_model,
        "total_events": len(events),
        "subagent_spawns": subagent_spawns,
        "model_mismatches": model_mismatches,
        "overlay_opened": overlay_opened,
        "contamination_hits": contamination_hits,
        "tool_counts": tool_counts,
    }


@dataclass(frozen=True)
class CellContext:
    run_id: str
    task_id: str
    prompt: str
    arm_label: str
    arm_kind: ArmKind
    trial_id: int
    constant_model: str
    workspace_dir: Path
    trace_path: Path
    recorder: SubagentTraceRecorder
    overlay_paths: tuple[str, ...]
    forbidden_paths: tuple[str, ...]


CellExecutor = Callable[[CellContext], Any]


def _validate_cell_label(value: Any, kind: str) -> str:
    if value is None:
        raise ValueError(f"{kind} must be non-empty, got None")
    text = str(value).strip()
    if (
        not text
        or text in (".", "..")
        or "/" in text
        or "\\" in text
        or "\x00" in text
    ):
        raise ValueError(f"Unsafe {kind} path component: {value!r}")
    return text


def _read_confined_source_file(raw_source_path: Any, spec_dir: Path | None) -> str:
    if spec_dir is None:
        raise ValueError(f"External source_path requires a file-backed spec_dir: {raw_source_path!r}")
    if not isinstance(raw_source_path, str) or not raw_source_path.strip():
        raise ValueError(f"Invalid source_path: {raw_source_path!r}")
    spec_root = spec_dir.resolve()
    raw_text = raw_source_path.strip()
    if raw_text.startswith("file://"):
        parsed = urlparse(raw_text)
        if parsed.netloc not in ("", "localhost"):
            raise ValueError(f"Unsafe file URI host in source_path: {raw_source_path!r}")
        local_path = url2pathname(parsed.path)
        if not local_path:
            raise ValueError(f"Empty file URI in source_path: {raw_source_path!r}")
        resolved_src = Path(local_path).resolve()
    else:
        if "\\" in raw_text or "\x00" in raw_text:
            raise ValueError(f"Unsafe source_path: {raw_source_path!r}")
        src_path = Path(raw_text)
        if src_path.is_absolute() or ".." in src_path.parts:
            raise ValueError(f"Unsafe relative source_path: {raw_source_path!r}")
        resolved_src = (spec_root / src_path).resolve()
    if not resolved_src.is_relative_to(spec_root) or not resolved_src.is_file():
        raise ValueError(f"source_path escapes spec_dir or does not exist: {raw_source_path!r}")
    return resolved_src.read_text(encoding="utf-8")


def _write_overlay_or_workspace_files(
    workspace_dir: Path,
    file_map: Mapping[str, Any],
    spec_dir: Path | None,
) -> list[str]:
    written_rel_paths: list[str] = []
    ws_resolved = workspace_dir.resolve()
    for rel_target, source in file_map.items():
        if "\\" in str(rel_target) or "\x00" in str(rel_target):
            raise ValueError(f"Unsafe relative workspace path: {rel_target!r}")
        rel_path = Path(rel_target)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            raise ValueError(f"Unsafe relative workspace path: {rel_target!r}")
        dest = (workspace_dir / rel_path).resolve()
        if not dest.is_relative_to(ws_resolved) or dest == ws_resolved:
            raise ValueError(f"Path escapes workspace: {rel_target!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)

        if isinstance(source, Mapping):
            content = _read_confined_source_file(source.get("source_path"), spec_dir)
        elif isinstance(source, str) and source.startswith("file://"):
            content = _read_confined_source_file(source, spec_dir)
        else:
            content = str(source)

        dest.write_text(content, encoding="utf-8")
        written_rel_paths.append(rel_path.as_posix())
    return written_rel_paths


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

            for line in (proc.stdout + "\n" + proc.stderr).splitlines():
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
