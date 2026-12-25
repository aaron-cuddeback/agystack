#!/usr/bin/env python3
"""
Partner model engine for Vertex AI Model Garden endpoints (Claude and Fable).
Handles model alias resolution, workspace tool execution with pre-tool safety
interception, AnthropicVertex client integration, and autonomous turn loops.
"""

import email.utils
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .execution import ExecutionLimits, evaluate_agent_status as _evaluate_agent_status, exhaustion_result, limits_for_task, run_bounded_shell, scrub_credentials

_REPO_ROOT = Path(__file__).resolve().parents[4]
if (_REPO_ROOT / "tools" / "guardrails" / "http_safe.py").is_file() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    from tools.guardrails.http_safe import urlopen_no_redirect as _urlopen_no_redirect
except ImportError:
    class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise urllib.error.HTTPError(req.full_url, code, f"refusing HTTP {code} redirect to {newurl}", headers, fp)

        def _reject_redirect(self, req, fp, code, msg, headers):
            loc = headers.get("Location", "") if hasattr(headers, "get") else ""
            raise urllib.error.HTTPError(req.full_url, code, f"refusing HTTP {code} redirect to {loc}", headers, fp)

        http_error_301 = _reject_redirect
        http_error_302 = _reject_redirect
        http_error_303 = _reject_redirect
        http_error_307 = _reject_redirect
        http_error_308 = _reject_redirect

    def _urlopen_no_redirect(req, *, timeout: float = 30.0):
        return urllib.request.build_opener(_NoRedirectHandler()).open(req, timeout=timeout)

try:
    from pre_tool_safety import evaluate_safety
except ImportError:
    try:
        hooks_dir = Path(__file__).resolve().parent.parent.parent.parent / "poteto-mode" / "scripts" / "hooks"
        if hooks_dir.is_dir() and str(hooks_dir) not in sys.path:
            sys.path.insert(0, str(hooks_dir))
        from pre_tool_safety import evaluate_safety
    except Exception:
        evaluate_safety = None

DEFAULT_PARTNER_SYSTEM_PROMPT = """You are a specialized poteto coding delegate for agystack executing inside an isolated cloud worker container.
You implement surgical code edits, run test suites, verify outputs, and keep code and diffs clean and unslopped.

Guidelines:
1. Implement the requested task directly and surgically in the workspace.
2. Maintain high engineering rigor: run test suites and verification commands before completing.
3. Keep diffs minimal and clean. Avoid narrating comments or speculative code.
4. End your final response with exactly one standalone unquoted line, outside code fences: [STATUS: PASS], [STATUS: ISSUES], or [STATUS: BLOCKED].
"""


def emit_milestone(task_index: int, phase: str, detail: str = "") -> None:
    cw = sys.modules.get("cloud_worker")
    if cw and hasattr(cw, "emit_milestone") and cw.emit_milestone is not emit_milestone:
        return cw.emit_milestone(task_index, phase, detail)
    msg = f"[MILESTONE] [TASK {task_index}] [PHASE: {phase}]"
    if detail:
        msg += f" {detail}"
    print(msg, flush=True)


def emit_thought(task_index_or_thought: Any, thought: Optional[str] = None, *args: Any, **kwargs: Any) -> None:
    cw = sys.modules.get("cloud_worker")
    if cw and hasattr(cw, "emit_thought") and cw.emit_thought is not emit_thought:
        return cw.emit_thought(task_index_or_thought, thought, *args, **kwargs)
    if thought is None and isinstance(task_index_or_thought, str):
        task_idx = 0
        th = task_index_or_thought
    elif isinstance(task_index_or_thought, int):
        task_idx = task_index_or_thought
        th = thought or ""
    else:
        task_idx = 0
        th = str(task_index_or_thought)
    print(f"[THOUGHT] [TASK {task_idx}] {th}", flush=True)


def emit_tool_invocation(task_index: int, tool_name: str, tool_input: Any = None, *args: Any, **kwargs: Any) -> None:
    cw = sys.modules.get("cloud_worker")
    if cw and hasattr(cw, "emit_tool_invocation") and cw.emit_tool_invocation is not emit_tool_invocation:
        return cw.emit_tool_invocation(task_index, tool_name, tool_input, *args, **kwargs)
    if isinstance(tool_input, dict):
        args_summary = ", ".join(f"{k}={v!r}" for k, v in tool_input.items())
    else:
        args_summary = str(tool_input)
    print(f"[TOOL_INVOCATION] [TASK {task_index}] [{tool_name}] {args_summary}", flush=True)
    emit_milestone(task_index, "TOOL_START", f"{tool_name}: {args_summary[:60]}")


def emit_tool_result(task_index: int, tool_name: str, result: Any = "", *args: Any, **kwargs: Any) -> None:
    cw = sys.modules.get("cloud_worker")
    if cw and hasattr(cw, "emit_tool_result") and cw.emit_tool_result is not emit_tool_result:
        return cw.emit_tool_result(task_index, tool_name, result, *args, **kwargs)
    res_str = str(result)
    summary = res_str[:200] if len(res_str) > 200 else res_str
    print(f"[TOOL_RESULT] [TASK {task_index}] [{tool_name}] {summary}", flush=True)
    emit_milestone(task_index, "TOOL_END", f"{tool_name}")


PARTNER_MODEL_ALIASES = {
    # Claude 3.7 Sonnet
    "claude-3-7-sonnet": "claude-3-7-sonnet@20250219",
    "claude-3.7-sonnet": "claude-3-7-sonnet@20250219",
    "claude-3-7-sonnet@20250219": "claude-3-7-sonnet@20250219",
    "sonnet-3.7": "claude-3-7-sonnet@20250219",
    "sonnet-3-7": "claude-3-7-sonnet@20250219",
    "publishers/anthropic/models/claude-3-7-sonnet": "claude-3-7-sonnet@20250219",
    "publishers/anthropic/models/claude-3.7-sonnet": "claude-3-7-sonnet@20250219",
    "publishers/anthropic/models/claude-3-7-sonnet@20250219": "claude-3-7-sonnet@20250219",

    # Claude 3.5 Sonnet
    "claude-3-5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "claude-3.5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "claude-3-5-sonnet-v2@20241022": "claude-3-5-sonnet-v2@20241022",
    "claude-3.5-sonnet-v2@20241022": "claude-3-5-sonnet-v2@20241022",
    "claude-3-5-sonnet-v2": "claude-3-5-sonnet-v2@20241022",
    "claude-3.5-sonnet-v2": "claude-3-5-sonnet-v2@20241022",
    "sonnet-5.5": "claude-3-5-sonnet-v2@20241022",
    "sonnet-5-5": "claude-3-5-sonnet-v2@20241022",
    "claude-5-5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "claude-5.5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "publishers/anthropic/models/claude-3-5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "publishers/anthropic/models/claude-3.5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "publishers/anthropic/models/claude-3-5-sonnet-v2@20241022": "claude-3-5-sonnet-v2@20241022",
    "publishers/anthropic/models/claude-5-5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "publishers/anthropic/models/claude-5.5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "claude sonnet 5.5 (thinking)": "claude-3-5-sonnet-v2@20241022",
    "claude sonnet 5.5": "claude-3-5-sonnet-v2@20241022",

    # Claude 3.5 Haiku
    "claude-3-5-haiku": "claude-3-5-haiku@20241022",
    "claude-3.5-haiku": "claude-3-5-haiku@20241022",
    "claude-3-5-haiku@20241022": "claude-3-5-haiku@20241022",
    "claude-3.5-haiku@20241022": "claude-3-5-haiku@20241022",
    "haiku-3.5": "claude-3-5-haiku@20241022",
    "haiku-3-5": "claude-3-5-haiku@20241022",
    "publishers/anthropic/models/claude-3-5-haiku": "claude-3-5-haiku@20241022",
    "publishers/anthropic/models/claude-3.5-haiku": "claude-3-5-haiku@20241022",
    "publishers/anthropic/models/claude-3-5-haiku@20241022": "claude-3-5-haiku@20241022",

    # Claude 3 Opus
    "claude-3-opus": "claude-3-opus@20240229",
    "claude-3-opus@20240229": "claude-3-opus@20240229",
    "opus-3": "claude-3-opus@20240229",
    "opus-5.5": "claude-3-opus@20240229",
    "opus-5-5": "claude-3-opus@20240229",
    "claude-5-5-opus": "claude-3-opus@20240229",
    "claude-5.5-opus": "claude-3-opus@20240229",
    "publishers/anthropic/models/claude-3-opus": "claude-3-opus@20240229",
    "publishers/anthropic/models/claude-3-opus@20240229": "claude-3-opus@20240229",
    "publishers/anthropic/models/claude-5-5-opus": "claude-3-opus@20240229",
    "publishers/anthropic/models/claude-5.5-opus": "claude-3-opus@20240229",
    "claude opus 5.5 (thinking)": "claude-3-opus@20240229",
    "claude opus 5.5": "claude-3-opus@20240229",

    # Fable
    "fable": "fable-5-1",
    "fable-5-1": "fable-5-1",
    "fable-5.1": "fable-5-1",
    "publishers/fable/models/fable-5-1": "fable-5-1",
    "publishers/fable/models/fable-5.1": "fable-5-1",

    # DeepSeek Model Garden
    "deepseek": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "deepseek-flash": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "deepseek-4.1": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "deepseek-v4.1": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "deepseek-4.1-flash": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "deepseek-v4.1-flash": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "deepseek-v4.1-flash-maas": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "deepseek-v4.1-flash-maas@001": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
}

PARTNER_MODELS = {
    "claude-3-7-sonnet@20250219",
    "claude-3-5-sonnet-v2@20241022",
    "claude-3-5-haiku@20241022",
    "claude-3-opus@20240229",
    "fable-5-1",
    "fable",
}


def is_deepseek_model(model: str) -> bool:
    if not model:
        return False
    return "deepseek" in model.lower().strip()


def is_openai_compat_model(model: str) -> bool:
    if not model:
        return False
    m = model.lower().strip()
    return m.startswith("openai-compat:") or m.startswith("openai:")


def strip_openai_compat_prefix(model: str) -> str:
    stripped = (model or "").strip()
    lower = stripped.lower()
    if lower.startswith("openai-compat:"):
        return stripped[len("openai-compat:"):].strip()
    if lower.startswith("openai:"):
        return stripped[len("openai:"):].strip()
    return stripped


def is_partner_model(model: str) -> bool:
    if not model:
        return False
    m = model.lower().strip()
    if is_deepseek_model(m) or is_openai_compat_model(m):
        return False
    if m in PARTNER_MODELS or m in PARTNER_MODEL_ALIASES:
        return True
    if (
        m.startswith("publishers/anthropic/")
        or m.startswith("publishers/fable/")
    ):
        return True
    if (
        m.startswith("claude-")
        or m.startswith("sonnet-")
        or m.startswith("opus-")
        or m.startswith("haiku-")
        or m.startswith("fable-")
        or m == "fable"
    ):
        return True
    return False


def is_fable_model(model: str) -> bool:
    if not model:
        return False
    m = model.lower().strip()
    return "fable" in m


DEFAULT_RATE_LIMIT_BACKOFF_SCHEDULE: Tuple[float, ...] = (2.0, 5.0, 12.0, 25.0)
MAX_RETRY_AFTER_S: float = 60.0
DEFAULT_RATE_LIMIT_FALLBACKS: Dict[str, Tuple[str, ...]] = {
    "gemini-helium": ("gemini-4-hydrogen", "gemini-4-carbon"),
    "gemini-4-neon": ("gemini-4-carbon",),
}


def is_rate_limit_or_transient_error(exc: Exception) -> Tuple[bool, bool]:
    """Return (is_transient, is_rate_limit) for Vertex / HTTP / API errors."""
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = getattr(exc, "code", None)
    resp = getattr(exc, "response", None)
    if status_code is None and resp is not None:
        status_code = getattr(resp, "status_code", None)

    err_str = str(exc).lower()
    is_rate_limit = (
        status_code == 429
        or bool(re.search(r"\b429\b", err_str))
        or "resource_exhausted" in err_str
        or "too many requests" in err_str
        or "rate limit" in err_str
        or "ratelimit" in err_str
    )
    if is_rate_limit:
        return True, True
    is_transient = (
        status_code in (500, 502, 503, 504)
        or bool(re.search(r"\b503\b", err_str))
        or "unavailable" in err_str
        or "deadline" in err_str
        or "timed out" in err_str
        or "timeout" in err_str
        or "connection" in err_str
    )
    return is_transient, False


def extract_retry_after_seconds(exc: Exception, *, cap_s: float = MAX_RETRY_AFTER_S) -> Optional[float]:
    headers = getattr(exc, "headers", None)
    if headers is None:
        resp = getattr(exc, "response", None)
        if resp is not None:
            headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    raw_val = None
    if hasattr(headers, "get"):
        raw_val = headers.get("Retry-After") or headers.get("retry-after")
    if raw_val is None:
        return None
    val_str = str(raw_val).strip()
    if not val_str:
        return None
    try:
        secs = float(val_str)
        return max(0.0, min(secs, cap_s))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(val_str)
        delta = dt.timestamp() - time.time()
        return max(0.0, min(delta, cap_s))
    except (TypeError, ValueError, OverflowError):
        return None


def resolve_fallback_models(
    model: str,
    explicit_fallbacks: Optional[Sequence[str]] = None,
) -> Tuple[str, ...]:
    primary_norm = (model or "").strip().lower()
    raw_candidates: Sequence[str]
    if explicit_fallbacks is not None:
        raw_candidates = explicit_fallbacks
    else:
        env_raw = (os.environ.get("AGYSTACK_FALLBACK_MODELS") or "").strip()
        if env_raw:
            raw_candidates = [tok.strip() for tok in env_raw.split(",") if tok.strip()]
        else:
            raw_candidates = DEFAULT_RATE_LIMIT_FALLBACKS.get(primary_norm, ())
    seen = {primary_norm}
    result: List[str] = []
    for cand in raw_candidates:
        c = str(cand).strip()
        if not c:
            continue
        norm = c.lower()
        if norm in seen:
            continue
        seen.add(norm)
        result.append(c)
    return tuple(result)


def call_with_rate_limit_retry(
    call_fn: Callable[[str], Any],
    *,
    primary_model: str,
    fallback_models: Optional[Sequence[str]] = None,
    backoff_schedule: Sequence[float] = DEFAULT_RATE_LIMIT_BACKOFF_SCHEDULE,
    sleep_fn: Callable[[float], Any] = time.sleep,
    jitter_fn: Optional[Callable[[], float]] = None,
    on_retry: Optional[Callable[[str], None]] = None,
    max_attempts_total: Optional[int] = None,
) -> Tuple[Any, str]:
    """Invoke call_fn(model) with jittered exponential backoff + Retry-After + 429 model fallback."""
    chain = [primary_model, *resolve_fallback_models(primary_model, fallback_models)]
    jitter = jitter_fn if jitter_fn is not None else (lambda: random.uniform(0.75, 1.25))
    total_attempts = 0
    last_exc: Optional[Exception] = None

    for model_idx, active_model in enumerate(chain):
        max_model_attempts = len(backoff_schedule) + 1
        for attempt in range(max_model_attempts):
            if max_attempts_total is not None and total_attempts >= max_attempts_total:
                if last_exc is not None:
                    raise last_exc
                raise RuntimeError("Rate-limit retry budget exhausted before invocation.")
            total_attempts += 1
            try:
                return call_fn(active_model), active_model
            except Exception as exc:
                last_exc = exc
                is_transient, is_rate_limit = is_rate_limit_or_transient_error(exc)
                if not is_transient:
                    raise
                can_retry_same = (
                    attempt < len(backoff_schedule)
                    and (max_attempts_total is None or total_attempts < max_attempts_total)
                )
                if can_retry_same:
                    base_delay = float(backoff_schedule[attempt])
                    factor = max(0.5, min(float(jitter()), 1.5))
                    retry_after = extract_retry_after_seconds(exc)
                    delay = max(base_delay * factor, retry_after or 0.0)
                    delay = min(delay, MAX_RETRY_AFTER_S)
                    if on_retry is not None:
                        on_retry(
                            f"Transient {'HTTP 429' if is_rate_limit else 'API'} error on {active_model} "
                            f"({exc}); retrying in {delay:.2f}s (attempt {attempt + 1}/{max_model_attempts})"
                        )
                    sleep_fn(delay)
                    continue
                if is_rate_limit and model_idx + 1 < len(chain) and (
                    max_attempts_total is None or total_attempts < max_attempts_total
                ):
                    next_model = chain[model_idx + 1]
                    if on_retry is not None:
                        on_retry(
                            f"Sustained HTTP 429 RESOURCE_EXHAUSTED on {active_model}; "
                            f"falling back to {next_model}"
                        )
                    break
                raise
    assert last_exc is not None
    raise last_exc


def measure_partner_client_startup(
    project: Optional[str] = None,
    region: Optional[str] = None,
) -> float:
    t0 = time.perf_counter()
    import anthropic

    resolved_project = (
        project
        or os.environ.get("VERTEXAI_PROJECT")
        or os.environ.get("GCP_PROJECT")
        or os.environ.get("PROJECT_ID")
        or None
    )
    resolved_region = (
        region
        or os.environ.get("VERTEXAI_LOCATION")
        or os.environ.get("GCP_REGION")
        or os.environ.get("REGION")
        or "us-central1"
    )
    _ = anthropic.AnthropicVertex(project_id=resolved_project, region=resolved_region)
    return time.perf_counter() - t0


WORKSPACE_TOOLS = [
    {
        "name": "read_file",
        "description": "Read file contents from the workspace repository.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative path to the file"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Write or overwrite a file in the workspace repository.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative path to the file"},
                "content": {"type": "string", "description": "File contents to write"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "edit_file",
        "description": "Replace exact target string with replacement string in a file.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative path to the file"},
                "target": {"type": "string", "description": "Exact text to find and replace"},
                "replacement": {"type": "string", "description": "Replacement text"},
            },
            "required": ["path", "target", "replacement"],
        },
    },
    {
        "name": "run_command",
        "description": "Execute a shell command within the repository root.",
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Command string to execute"},
            },
            "required": ["command"],
        },
    },
]


def _safe_resolve_repo_path(repo_dir: Path, rel_path: str) -> Optional[Path]:
    try:
        resolved_repo = repo_dir.resolve()
        clean_rel = rel_path.lstrip("/\\")
        candidate = (resolved_repo / clean_rel).resolve()
        if candidate == resolved_repo or resolved_repo in candidate.parents:
            return candidate
        return None
    except Exception:
        return None


def execute_workspace_tool(tool_name: str, tool_input: Dict[str, Any], repo_dir: Path, *, limits: Optional[ExecutionLimits] = None) -> str:
    try:
        if tool_name == "read_file":
            path_str = str(tool_input.get("path", "")).strip()
            if not path_str:
                return "Error: missing \x27path\x27 parameter for read_file."
            target_path = _safe_resolve_repo_path(repo_dir, path_str)
            if target_path is None:
                return f"Error: path \x27{path_str}\x27 is outside repository directory."
            if not target_path.exists():
                return f"Error: file \x27{path_str}\x27 does not exist."
            if not target_path.is_file():
                return f"Error: \x27{path_str}\x27 is not a regular file."
            return target_path.read_text(encoding="utf-8", errors="replace")

        elif tool_name == "write_file":
            path_str = str(tool_input.get("path", "")).strip()
            if not path_str:
                return "Error: missing \x27path\x27 parameter for write_file."
            content = tool_input.get("content", "")
            if not isinstance(content, str):
                content = str(content)
            target_path = _safe_resolve_repo_path(repo_dir, path_str)
            if target_path is None:
                return f"Error: path \x27{path_str}\x27 is outside repository directory."
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(content, encoding="utf-8")
            return f"Successfully wrote {len(content)} characters to {path_str}."

        elif tool_name == "edit_file":
            path_str = str(tool_input.get("path", "")).strip()
            if not path_str:
                return "Error: missing \x27path\x27 parameter for edit_file."
            target = tool_input.get("target")
            replacement = tool_input.get("replacement")
            if target is None or replacement is None:
                return "Error: edit_file requires both \x27target\x27 and \x27replacement\x27 parameters."
            target_str = str(target)
            replacement_str = str(replacement)
            target_path = _safe_resolve_repo_path(repo_dir, path_str)
            if target_path is None:
                return f"Error: path \x27{path_str}\x27 is outside repository directory."
            if not target_path.exists() or not target_path.is_file():
                return f"Error: file \x27{path_str}\x27 does not exist."
            content = target_path.read_text(encoding="utf-8", errors="replace")
            if target_str not in content:
                return f"Error: target string not found in \x27{path_str}\x27."
            new_content = content.replace(target_str, replacement_str, 1)
            target_path.write_text(new_content, encoding="utf-8")
            return f"Successfully edited \x27{path_str}\x27."

        elif tool_name == "run_command":
            cmd = tool_input.get("command") or tool_input.get("cmd", "")
            if not cmd:
                return "Error: missing \x27command\x27 parameter for run_command."
            cmd_str = str(cmd)

            # Security Interception: evaluate command safety before execution
            if evaluate_safety is not None:
                safety_res = evaluate_safety(cmd_str, is_headless=True)
                if isinstance(safety_res, dict) and safety_res.get("decision") in ("deny", "reject"):
                    reason = safety_res.get("reason", "Destructive command rejected.")
                    return f"Error: Command blocked by safety policy ({safety_res.get('decision')}): {reason}"

            limits = limits or limits_for_task(None)
            _, output = run_bounded_shell(cmd_str, repo_dir, limits.command_timeout_s)
            return output

        else:
            return f"Error: unknown tool \x27{tool_name}\x27."
    except Exception as exc:
        return f"Error executing tool \x27{tool_name}\x27: {exc}"


def _extract_thought(block: Any) -> Optional[str]:
    if isinstance(block, dict):
        if block.get("type") == "thinking" and block.get("thinking"):
            return str(block["thinking"])
        if block.get("thought"):
            return str(block["thought"])
        return None
    b_type = getattr(block, "type", None)
    if b_type == "thinking":
        thinking = getattr(block, "thinking", None)
        if isinstance(thinking, str) and thinking:
            return thinking
    thinking = getattr(block, "thinking", None)
    if isinstance(thinking, str) and thinking:
        return thinking
    return None


def _extract_tool_use(block: Any) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    if isinstance(block, dict):
        if block.get("type") == "tool_use":
            tool_id = str(block.get("id", ""))
            tool_name = str(block.get("name", ""))
            tool_input = block.get("input")
            if not isinstance(tool_input, dict):
                tool_input = {}
            return tool_id, tool_name, tool_input
        return None
    b_type = getattr(block, "type", None)
    if b_type == "tool_use":
        tool_id = getattr(block, "id", "")
        if not isinstance(tool_id, str):
            tool_id = str(tool_id)
        tool_name = getattr(block, "name", "")
        if not isinstance(tool_name, str):
            tool_name = str(tool_name)
        tool_input = getattr(block, "input", {})
        if not isinstance(tool_input, dict):
            try:
                tool_input = dict(tool_input)
            except Exception:
                tool_input = {}
        return tool_id, tool_name, tool_input
    return None


def _extract_text(block: Any) -> str:
    if isinstance(block, str):
        return block
    if isinstance(block, dict):
        return str(block.get("text", ""))
    t = getattr(block, "text", None)
    if isinstance(t, str):
        return t
    return ""


def _get_anthropic():
    if "anthropic" in sys.modules:
        mod = sys.modules["anthropic"]
        if mod is not None:
            return mod
        return None
    try:
        import anthropic
        return anthropic
    except (ImportError, AttributeError):
        return None


def _get_aiplatform():
    if "google.cloud.aiplatform" in sys.modules:
        mod = sys.modules["google.cloud.aiplatform"]
        if mod is not None:
            return mod
        return None
    try:
        from google.cloud import aiplatform
        return aiplatform
    except (ImportError, AttributeError):
        pass
    try:
        import google.cloud.aiplatform as aiplatform
        return aiplatform
    except (ImportError, AttributeError):
        return None


def _get_genai():
    if "google.genai" in sys.modules:
        mod = sys.modules["google.genai"]
        if mod is not None:
            return mod
        return None
    try:
        from google import genai
        return genai
    except (ImportError, AttributeError):
        pass
    try:
        import google.genai as genai
        return genai
    except (ImportError, AttributeError):
        return None


def execute_claude_model_agent(
    model: str,
    task_brief: str,
    repo_dir: Path,
    task_item: Any = None,
    task_index: int = 0,
    project: Optional[str] = None,
    location: Optional[str] = None,
    messenger: Optional[Any] = None,
    *,
    limits: Optional[ExecutionLimits] = None,
) -> Tuple[str, str]:
    limits = limits or limits_for_task(task_item)
    anthropic = _get_anthropic()
    if anthropic is None:
        return "BLOCKED", "Missing dependency: anthropic[vertex] Python package is not installed."

    resolved_project = (
        project
        or os.environ.get("VERTEXAI_PROJECT")
        or os.environ.get("GCP_PROJECT")
        or os.environ.get("PROJECT_ID")
        or None
    )
    resolved_region = (
        location
        or os.environ.get("VERTEXAI_LOCATION")
        or os.environ.get("GCP_REGION")
        or os.environ.get("REGION")
        or "us-central1"
    )

    try:
        client = anthropic.AnthropicVertex(
            project_id=resolved_project,
            region=resolved_region,
        )
        system_prompt = (
            os.environ.get("AGYSTACK_WORKER_SYSTEM_PROMPT")
            or DEFAULT_PARTNER_SYSTEM_PROMPT
        )
        messages: List[Dict[str, Any]] = [
            {"role": "user", "content": task_brief}
        ]
        max_turns = limits.max_agent_turns
        consumed = 0
        last_tool = ""
        last_text = ""

        active_model = model
        for _turn in range(max_turns):
            if consumed >= max_turns:
                return exhaustion_result(repo_dir, max_turns, consumed, last_tool, last_text)
            last_text = ""

            def _invoke_claude(target_model: str) -> Any:
                nonlocal consumed
                consumed += 1
                return client.messages.create(
                    model=target_model,
                    max_tokens=4096,
                    system=system_prompt,
                    messages=messages,
                    tools=WORKSPACE_TOOLS,
                )

            try:
                response, active_model = call_with_rate_limit_retry(
                    _invoke_claude,
                    primary_model=active_model,
                    on_retry=lambda msg: emit_milestone(task_index, "RETRY", msg),
                    max_attempts_total=max(1, max_turns - consumed),
                )
            except Exception as call_exc:
                if consumed >= max_turns:
                    return exhaustion_result(repo_dir, max_turns, consumed, last_tool, str(call_exc))
                raise

            content_blocks = []
            if hasattr(response, "content") and response.content:
                content_blocks = response.content
            elif isinstance(response, list):
                content_blocks = response

            thinking_text = ""
            tool_uses = []
            text_parts = []

            for block in content_blocks:
                th = _extract_thought(block)
                if th:
                    thinking_text += th + "\n"

                tu = _extract_tool_use(block)
                if tu:
                    tool_uses.append(tu)

                txt = _extract_text(block)
                if txt:
                    text_parts.append(txt)

            if thinking_text.strip():
                emit_thought(task_index, thinking_text.strip())

            if text_parts:
                last_text = "\n".join(text_parts)

            if not tool_uses:
                if not last_text:
                    if isinstance(response, str):
                        last_text = response
                    elif hasattr(response, "text") and isinstance(response.text, str):
                        last_text = response.text
                return _evaluate_agent_status(last_text)

            messages.append({
                "role": "assistant",
                "content": response.content if hasattr(response, "content") else content_blocks,
            })

            tool_results = []
            for tool_id, tool_name, tool_input in tool_uses:
                emit_tool_invocation(task_index, tool_name, tool_input)
                last_tool = tool_name
                result_str = execute_workspace_tool(tool_name, tool_input, repo_dir, limits=limits)
                emit_tool_result(task_index, tool_name, result_str)
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": tool_id,
                    "content": result_str,
                })

            messages.append({
                "role": "user",
                "content": tool_results,
            })

        return exhaustion_result(repo_dir, max_turns, consumed, last_tool, last_text)
    except Exception as exc:
        return "ISSUES", f"Partner model execution exception: {exc}"


def execute_fable_model_agent(
    model: str,
    task_brief: str,
    repo_dir: Path,
    task_item: Any = None,
    task_index: int = 0,
    project: Optional[str] = None,
    location: Optional[str] = None,
    messenger: Optional[Any] = None,
    *,
    limits: Optional[ExecutionLimits] = None,
) -> Tuple[str, str]:
    limits = limits or limits_for_task(task_item)

    aiplatform = _get_aiplatform()
    if aiplatform is None:
        return "BLOCKED", "Missing dependency: google-cloud-aiplatform Python package is not installed."

    resolved_project = (
        project
        or os.environ.get("VERTEXAI_PROJECT")
        or os.environ.get("GCP_PROJECT")
        or os.environ.get("PROJECT_ID")
        or None
    )
    resolved_region = (
        location
        or os.environ.get("VERTEXAI_LOCATION")
        or os.environ.get("GCP_REGION")
        or os.environ.get("REGION")
        or "us-central1"
    )

    try:
        if hasattr(aiplatform, "init"):
            aiplatform.init(project=resolved_project, location=resolved_region)

        endpoint = None
        if hasattr(aiplatform, "Endpoint"):
            try:
                endpoint = aiplatform.Endpoint(endpoint_name=model)
            except TypeError:
                try:
                    endpoint = aiplatform.Endpoint(model)
                except Exception:
                    endpoint = None
            except Exception:
                endpoint = None

        system_prompt = (
            os.environ.get("AGYSTACK_WORKER_SYSTEM_PROMPT")
            or DEFAULT_PARTNER_SYSTEM_PROMPT
        )
        messages: List[Dict[str, Any]] = [
            {"role": "user", "content": task_brief}
        ]
        max_turns = limits.max_agent_turns
        consumed = 0
        last_tool = ""
        last_text = ""

        for turn in range(max_turns):
            last_text = ""
            response = None
            consumed += 1
            if endpoint is not None and hasattr(endpoint, "predict"):
                response = endpoint.predict(
                    instances=[{
                        "prompt": task_brief if turn == 0 else "",
                        "messages": messages,
                        "system": system_prompt,
                    }],
                    parameters={"tools": WORKSPACE_TOOLS},
                )
            elif hasattr(aiplatform, "predict"):
                response = aiplatform.predict(
                    endpoint=model,
                    instances=[{"messages": messages}],
                )
            else:
                return "ISSUES", "Vertex Model Garden predict API client not available on aiplatform."

            content_blocks = []
            if hasattr(response, "content") and response.content:
                content_blocks = response.content
            elif hasattr(response, "predictions") and response.predictions:
                for pred in response.predictions:
                    if isinstance(pred, dict) and "content" in pred:
                        c = pred["content"]
                        if isinstance(c, list):
                            content_blocks.extend(c)
                        else:
                            content_blocks.append(c)
                    else:
                        content_blocks.append(pred)
            elif isinstance(response, list):
                content_blocks = response

            thinking_text = ""
            tool_uses = []
            text_parts = []

            for block in content_blocks:
                th = _extract_thought(block)
                if th:
                    thinking_text += th + "\n"

                tu = _extract_tool_use(block)
                if tu:
                    tool_uses.append(tu)

                txt = _extract_text(block)
                if txt:
                    text_parts.append(txt)

            if thinking_text.strip():
                emit_thought(task_index, thinking_text.strip())

            if text_parts:
                last_text = "\n".join(text_parts)

            if not tool_uses:
                if not last_text:
                    if isinstance(response, str):
                        last_text = response
                    elif hasattr(response, "text") and isinstance(response.text, str):
                        last_text = response.text
                    elif hasattr(response, "predictions") and response.predictions:
                        p0 = response.predictions[0]
                        if isinstance(p0, str):
                            last_text = p0
                        elif isinstance(p0, dict) and "text" in p0:
                            last_text = str(p0["text"])
                return _evaluate_agent_status(last_text)

            messages.append({
                "role": "assistant",
                "content": content_blocks,
            })

            tool_results = []
            for tool_id, tool_name, tool_input in tool_uses:
                emit_tool_invocation(task_index, tool_name, tool_input)
                last_tool = tool_name
                result_str = execute_workspace_tool(tool_name, tool_input, repo_dir, limits=limits)
                emit_tool_result(task_index, tool_name, result_str)
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": tool_id,
                    "content": result_str,
                })

            messages.append({
                "role": "user",
                "content": tool_results,
            })

        return exhaustion_result(repo_dir, max_turns, consumed, last_tool, last_text)
    except Exception as exc:
        return "ISSUES", f"Vertex Model Garden Fable execution exception: {exc}"


def execute_deepseek_model_agent(
    model: str,
    task_brief: str,
    repo_dir: Path,
    task_item: Any = None,
    task_index: int = 0,
    project: Optional[str] = None,
    location: Optional[str] = None,
    messenger: Optional[Any] = None,
    *,
    limits: Optional[ExecutionLimits] = None,
) -> Tuple[str, str]:
    limits = limits or limits_for_task(task_item)
    genai = _get_genai()
    if genai is None:
        return "BLOCKED", "Missing dependency: google-genai Python package is not installed."

    resolved_project = (
        project
        or os.environ.get("VERTEXAI_PROJECT")
        or os.environ.get("GCP_PROJECT")
        or os.environ.get("PROJECT_ID")
        or None
    )
    resolved_location = os.environ.get("VERTEXAI_LOCATION") or "global"

    if not model.startswith("publishers/"):
        model = PARTNER_MODEL_ALIASES.get(model.lower()) or "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas"

    try:
        import re

        client_kwargs = {
            "vertexai": True,
            "project": resolved_project,
            "location": resolved_location,
        }
        if hasattr(genai.types, "HttpOptions"):
            http_opts: Dict[str, Any] = {"timeout": 120000}
            if resolved_project:
                http_opts["headers"] = {"X-Goog-User-Project": resolved_project}
            client_kwargs["http_options"] = genai.types.HttpOptions(**http_opts)

        client = genai.Client(**client_kwargs)

        function_declarations = [
            genai.types.FunctionDeclaration(
                name=t["name"],
                description=t["description"],
                parameters=t["input_schema"],
            )
            for t in WORKSPACE_TOOLS
        ]
        tool = genai.types.Tool(function_declarations=function_declarations)

        system_prompt = (
            os.environ.get("AGYSTACK_WORKER_SYSTEM_PROMPT")
            or DEFAULT_PARTNER_SYSTEM_PROMPT
        )
        config = genai.types.GenerateContentConfig(
            system_instruction=system_prompt,
            tools=[tool],
            temperature=0.0,
        )

        contents: List[Any] = [
            genai.types.Content(
                role="user",
                parts=[genai.types.Part.from_text(text=task_brief)],
            )
        ]
        max_turns = limits.max_agent_turns
        consumed = 0
        last_tool = ""
        last_text = ""

        active_model = model
        for _turn in range(max_turns):
            if consumed >= max_turns:
                return exhaustion_result(repo_dir, max_turns, consumed, last_tool, last_text)
            last_text = ""

            def _invoke_genai(target_model: str) -> Any:
                nonlocal consumed
                consumed += 1
                return client.models.generate_content(
                    model=target_model,
                    contents=contents,
                    config=config,
                )

            try:
                response, active_model = call_with_rate_limit_retry(
                    _invoke_genai,
                    primary_model=active_model,
                    on_retry=lambda msg: emit_milestone(task_index, "RETRY", msg),
                    max_attempts_total=max(1, max_turns - consumed),
                )
            except Exception as call_exc:
                if consumed >= max_turns:
                    return exhaustion_result(repo_dir, max_turns, consumed, last_tool, str(call_exc))
                raise

            um = getattr(response, "usage_metadata", None)
            tlog = (os.environ.get("AGYSTACK_TELEMETRY_LOG") or os.environ.get("ARENA_TELEMETRY_LOG") or "").strip()
            if um is not None and tlog:
                try:
                    tpath = Path(tlog)
                    prev = json.loads(tpath.read_text(encoding="utf-8")) if tpath.is_file() else {}
                    prev["input_tokens"] = prev.get("input_tokens", 0) + int(getattr(um, "prompt_token_count", 0) or 0)
                    prev["output_tokens"] = prev.get("output_tokens", 0) + int(getattr(um, "candidates_token_count", 0) or 0)
                    prev["thinking_tokens"] = prev.get("thinking_tokens", 0) + int(getattr(um, "thoughts_token_count", 0) or 0)
                    prev["cached_tokens"] = prev.get("cached_tokens", 0) + int(getattr(um, "cached_content_token_count", 0) or 0)
                    prev["vertex_turns"] = prev.get("vertex_turns", 0) + 1
                    prev["effective_model"] = active_model
                    tpath.write_text(json.dumps(prev), encoding="utf-8")
                except (OSError, ValueError, TypeError):
                    pass

            candidate_parts = []
            if hasattr(response, "candidates") and response.candidates:
                c0 = response.candidates[0]
                if hasattr(c0, "content") and c0.content:
                    candidate_parts = getattr(c0.content, "parts", []) or []

            # Handle thoughts: check part.thought or <think>...</think> in text
            for part in candidate_parts:
                th = getattr(part, "thought", None)
                if th:
                    if isinstance(th, str) and th.strip():
                        emit_thought(task_index, th.strip())
                    elif isinstance(th, bool) and getattr(part, "text", None):
                        emit_thought(task_index, str(part.text).strip())

                ptxt = getattr(part, "text", None)
                if ptxt and isinstance(ptxt, str) and not th:
                    for m in re.finditer(r"<think>(.*?)</think>", ptxt, re.DOTALL):
                        val = m.group(1).strip()
                        if val:
                            emit_thought(task_index, val)

            # Check function calls
            func_calls = []
            if hasattr(response, "function_calls") and response.function_calls:
                func_calls = response.function_calls
            else:
                for part in candidate_parts:
                    fc = getattr(part, "function_call", None)
                    if fc:
                        func_calls.append(fc)

            try:
                response_text = getattr(response, "text", "")
                last_text = response_text if isinstance(response_text, str) else ""
            except Exception:
                last_text = ""

            if not func_calls:
                resp_text = None
                try:
                    resp_text = getattr(response, "text", None)
                except Exception:
                    pass

                if resp_text and isinstance(resp_text, str) and not candidate_parts:
                    for m in re.finditer(r"<think>(.*?)</think>", resp_text, re.DOTALL):
                        val = m.group(1).strip()
                        if val:
                            emit_thought(task_index, val)

                if resp_text and isinstance(resp_text, str) and resp_text.strip():
                    last_text = resp_text
                elif candidate_parts:
                    text_pieces = [
                        getattr(p, "text", "") for p in candidate_parts if getattr(p, "text", None)
                    ]
                    last_text = "\n".join(text_pieces).strip()

                if not last_text and consumed >= max_turns:
                    return exhaustion_result(repo_dir, max_turns, consumed, last_tool, last_text)
                if not last_text:
                    contents.append(genai.types.Content(
                        role="model",
                        parts=[genai.types.Part.from_text(text="")]
                    ))
                    contents.append(genai.types.Content(
                        role="user",
                        parts=[genai.types.Part.from_text(text="Give your final summary. End with exactly one standalone unquoted status line outside code fences, [STATUS: PASS], [STATUS: ISSUES], or [STATUS: BLOCKED].")]
                    ))
                    continue

                cleaned_text = re.sub(r"<think>.*?</think>", "", last_text, flags=re.DOTALL).strip()
                return _evaluate_agent_status(cleaned_text)

            # Filter out empty text parts so DeepSeek does not echo empty text on next turn
            clean_parts = [
                p for p in candidate_parts
                if not (getattr(p, "text", None) == "" and not getattr(p, "function_call", None))
            ]
            contents.append(genai.types.Content(role="model", parts=clean_parts))

            # Execute workspace tools and append user response parts
            response_parts = []
            for fc in func_calls:
                tool_name = getattr(fc, "name", "")
                tool_input = getattr(fc, "args", {})
                if not isinstance(tool_input, dict):
                    try:
                        tool_input = dict(tool_input)
                    except Exception:
                        tool_input = {}
                emit_tool_invocation(task_index, tool_name, tool_input)
                last_tool = tool_name
                result_str = execute_workspace_tool(tool_name, tool_input, repo_dir, limits=limits)
                emit_tool_result(task_index, tool_name, result_str)
                response_parts.append(
                    genai.types.Part.from_function_response(
                        name=tool_name,
                        response={"result": result_str},
                    )
                )

            contents.append(genai.types.Content(role="user", parts=response_parts))

        return exhaustion_result(repo_dir, max_turns, consumed, last_tool, last_text)
    except Exception as exc:
        return "ISSUES", f"DeepSeek model execution exception: {exc}"


def _openai_compat_tools() -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["input_schema"],
            },
        }
        for t in WORKSPACE_TOOLS
    ]


def execute_openai_compat_agent(
    model: str,
    task_brief: str,
    repo_dir: Path,
    task_item: Any = None,
    task_index: int = 0,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    *,
    limits: Optional[ExecutionLimits] = None,
    urlopen_fn: Optional[Callable[..., Any]] = None,
) -> Tuple[str, str]:
    """Execute autonomous workspace tool loop against an OpenAI-compatible Chat Completions endpoint."""
    limits = limits or limits_for_task(task_item)
    resolved_base = (
        base_url
        or os.environ.get("OPENAI_COMPAT_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or ""
    ).strip().rstrip("/")
    if not resolved_base:
        return "BLOCKED", "Missing OPENAI_COMPAT_BASE_URL (or OPENAI_BASE_URL) for openai-compat model."
    if not (resolved_base.startswith("http://") or resolved_base.startswith("https://")):
        return "BLOCKED", f"Invalid OPENAI_COMPAT_BASE_URL scheme: {resolved_base!r}"

    endpoint_url = (
        resolved_base
        if resolved_base.endswith("/chat/completions")
        else f"{resolved_base}/chat/completions"
    )
    resolved_key = (
        api_key
        if api_key is not None
        else (os.environ.get("OPENAI_COMPAT_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
    )
    effective_model = strip_openai_compat_prefix(model)
    if not effective_model:
        return "BLOCKED", "Missing model name after openai-compat: prefix."

    system_prompt = (
        os.environ.get("AGYSTACK_WORKER_SYSTEM_PROMPT")
        or DEFAULT_PARTNER_SYSTEM_PROMPT
    )
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": task_brief},
    ]
    tools_payload = _openai_compat_tools()
    opener = urlopen_fn if urlopen_fn is not None else _urlopen_no_redirect
    max_turns = limits.max_agent_turns
    consumed = 0
    last_tool = ""
    last_text = ""

    try:
        for _turn in range(max_turns):
            if consumed >= max_turns:
                return exhaustion_result(repo_dir, max_turns, consumed, last_tool, last_text)
            last_text = ""

            def _post_turn(target_model: str) -> Dict[str, Any]:
                nonlocal consumed
                consumed += 1
                body = json.dumps(
                    {
                        "model": target_model,
                        "messages": messages,
                        "tools": tools_payload,
                        "temperature": 0.0,
                    }
                ).encode("utf-8")
                headers = {"Content-Type": "application/json"}
                if resolved_key:
                    headers["Authorization"] = f"Bearer {resolved_key}"
                req = urllib.request.Request(endpoint_url, data=body, headers=headers, method="POST")
                with opener(req, timeout=120) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise ValueError("OpenAI-compatible response root must be a JSON object")
                return parsed

            try:
                payload, effective_model = call_with_rate_limit_retry(
                    _post_turn,
                    primary_model=effective_model,
                    on_retry=lambda msg: emit_milestone(task_index, "RETRY", msg),
                    max_attempts_total=max(1, max_turns - consumed),
                )
            except Exception as call_exc:
                if consumed >= max_turns:
                    return exhaustion_result(repo_dir, max_turns, consumed, last_tool, scrub_credentials(str(call_exc)))
                raise

            usage = payload.get("usage")
            tlog = (os.environ.get("AGYSTACK_TELEMETRY_LOG") or os.environ.get("ARENA_TELEMETRY_LOG") or "").strip()
            if isinstance(usage, dict) and tlog:
                try:
                    tpath = Path(tlog)
                    prev = json.loads(tpath.read_text(encoding="utf-8")) if tpath.is_file() else {}
                    prompt_details = usage.get("prompt_tokens_details") or {}
                    cached = int(prompt_details.get("cached_tokens", 0) or 0) if isinstance(prompt_details, dict) else 0
                    prev["input_tokens"] = prev.get("input_tokens", 0) + int(usage.get("prompt_tokens", 0) or 0)
                    prev["output_tokens"] = prev.get("output_tokens", 0) + int(usage.get("completion_tokens", 0) or 0)
                    prev["cached_tokens"] = prev.get("cached_tokens", 0) + cached
                    prev["vertex_turns"] = prev.get("vertex_turns", 0) + 1
                    prev["effective_model"] = effective_model
                    tpath.write_text(json.dumps(prev), encoding="utf-8")
                except (OSError, ValueError, TypeError):
                    pass

            choices = payload.get("choices") or []
            if not isinstance(choices, list) or not choices:
                return "ISSUES", "OpenAI-compatible response contained no choices."
            msg = choices[0].get("message") if isinstance(choices[0], dict) else None
            if not isinstance(msg, dict):
                return "ISSUES", "OpenAI-compatible choice missing message object."

            content_text = msg.get("content") or ""
            if isinstance(content_text, str):
                last_text = content_text
            tool_calls = msg.get("tool_calls") or []
            if not isinstance(tool_calls, list) or not tool_calls:
                return _evaluate_agent_status(last_text)

            messages.append(
                {
                    "role": "assistant",
                    "content": last_text,
                    "tool_calls": tool_calls,
                }
            )
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                tc_id = str(tc.get("id", ""))
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                tool_name = str(fn.get("name", ""))
                raw_args = fn.get("arguments", "{}")
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                        tool_input = parsed_args if isinstance(parsed_args, dict) else {}
                    except json.JSONDecodeError:
                        tool_input = {}
                elif isinstance(raw_args, dict):
                    tool_input = raw_args
                else:
                    tool_input = {}
                emit_tool_invocation(task_index, tool_name, tool_input)
                last_tool = tool_name
                result_str = execute_workspace_tool(tool_name, tool_input, repo_dir, limits=limits)
                emit_tool_result(task_index, tool_name, result_str)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "name": tool_name,
                        "content": result_str,
                    }
                )
        return exhaustion_result(repo_dir, max_turns, consumed, last_tool, last_text)
    except Exception as exc:
        return "ISSUES", f"OpenAI-compatible model execution exception: {scrub_credentials(str(exc))}"


def execute_partner_model_agent(
    model: str,
    task_brief: str,
    repo_dir: Path,
    task_item: Any = None,
    task_index: int = 0,
    project: Optional[str] = None,
    location: Optional[str] = None,
    messenger: Optional[Any] = None,
    *,
    limits: Optional[ExecutionLimits] = None,
) -> Tuple[str, str]:
    limits = limits or limits_for_task(task_item)
    if is_openai_compat_model(model):
        return execute_openai_compat_agent(
            model=model,
            task_brief=task_brief,
            repo_dir=repo_dir,
            task_item=task_item,
            task_index=task_index,
            limits=limits,
        )
    if is_deepseek_model(model):
        return execute_deepseek_model_agent(
            model=model,
            task_brief=task_brief,
            repo_dir=repo_dir,
            task_item=task_item,
            task_index=task_index,
            project=project,
            location=location,
            messenger=messenger,
            limits=limits,
        )
    if is_fable_model(model):
        return execute_fable_model_agent(
            model=model,
            task_brief=task_brief,
            repo_dir=repo_dir,
            task_item=task_item,
            task_index=task_index,
            project=project,
            location=location,
            messenger=messenger,
            limits=limits,
        )
    return execute_claude_model_agent(
        model=model,
        task_brief=task_brief,
        repo_dir=repo_dir,
        task_item=task_item,
        task_index=task_index,
        project=project,
        location=location,
        messenger=messenger,
        limits=limits,
    )
