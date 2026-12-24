#!/usr/bin/env python3

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any, Callable, Literal, Mapping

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
