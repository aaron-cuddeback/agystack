#!/usr/bin/env python3

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse
from urllib.request import url2pathname

from _overlay_trace_schema import ArmKind, ToolTraceEvent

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
    recorder: Any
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
