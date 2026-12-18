#!/usr/bin/env python3
"""Check or regenerate deterministic Mermaid statechart artifacts for all formal models."""

from __future__ import annotations

import argparse
import contextlib
import difflib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol, TypeAlias


def _find_repo_root() -> Path:
    here = Path(__file__).resolve()
    for cand in here.parents:
        if (cand / "skills" / "statechart" / "scripts" / "statechart").is_file() or (
            cand / "formal" / "traceability.json"
        ).is_file():
            return cand
    for cand in here.parents:
        if (cand / ".git").exists():
            return cand
    return here.parents[2]


REPO_ROOT = _find_repo_root()


class _ResolveTlaJar(Protocol):
    def __call__(self, *, expected_sha256: str | None = None) -> Path: ...


def _load_tla_trace() -> tuple[
    str,
    Callable[[Path, str], bool],
    Callable[[Path], bool],
    _ResolveTlaJar,
]:
    for lib_cand in (
        Path(__file__).resolve().parent,
        REPO_ROOT / "formal" / "lib",
        REPO_ROOT / "h2f" / "formal" / "lib",
    ):
        if (lib_cand / "tla_trace.py").is_file() and str(lib_cand) not in sys.path:
            sys.path.insert(0, str(lib_cand))
            break

    from tla_trace import (
        EXPECTED_TLA_SHA256 as expected_sha256,
        _has_symlink_component as has_symlink_component,
        _is_link_or_junction as is_link_or_junction,
        resolve_tla_jar,
    )

    return expected_sha256, has_symlink_component, is_link_or_junction, resolve_tla_jar


(
    EXPECTED_TLA_SHA256,
    _has_symlink_component,
    _is_link_or_junction,
    _resolve_shared_tla_jar,
) = _load_tla_trace()

JsonScalar: TypeAlias = str | int | float | bool | None
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]

TRACEABILITY_REL = "formal/traceability.json"
STATECHART_CLI_REL = "skills/statechart/scripts/statechart"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
STATECHART_TIMEOUT_SECONDS = 180
_CONCURRENCY_KEYS: frozenset[str] = frozenset({"NumWorkers", "MaxS", "MaxQ"})

_TLA_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CFG_KEYWORDS: dict[str, str] = {
    "CONSTANT": "CONSTANTS",
    "CONSTANTS": "CONSTANTS",
    "CHECK_DEADLOCK": "CHECK_DEADLOCK",
    "INIT": "INIT",
    "NEXT": "NEXT",
    "SPECIFICATION": "SPECIFICATION",
    "VIEW": "VIEW",
    "SYMMETRY": "SYMMETRY",
    "TYPE": "TYPE",
    "TYPE_CONSTRAINT": "TYPE_CONSTRAINT",
    "INVARIANT": "INVARIANTS",
    "INVARIANTS": "INVARIANTS",
    "PROPERTY": "PROPERTIES",
    "PROPERTIES": "PROPERTIES",
    "CONSTRAINT": "CONSTRAINTS",
    "CONSTRAINTS": "CONSTRAINTS",
    "ACTION_CONSTRAINT": "ACTION_CONSTRAINTS",
    "ACTION_CONSTRAINTS": "ACTION_CONSTRAINTS",
    "POSTCONDITION": "POSTCONDITION",
    "ALIAS": "ALIAS",
}


class StatechartCheckError(RuntimeError):
    pass


@dataclass(frozen=True)
class ParsedTlaCfg:
    spec: str | None
    init: str | None
    next_pred: str | None
    check_deadlock: str | None
    view: str | None
    symmetry: str | None
    type_expr: str | None
    type_constraint: str | None
    postcondition: str | None
    alias: str | None
    invariants: list[str]
    properties: list[str]
    constraints: list[str]
    action_constraints: list[str]
    constants: dict[str, tuple[str, tuple[str, ...]]]
    malformed_sections: list[str]


@dataclass(frozen=True)
class DegenerateBoundDrop:
    constant: str
    chart_value: int
    base_value: int
    kind: str


def _normalize_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _is_safe_rel_path(rel: str) -> bool:
    if not rel or rel.startswith("/") or "\\" in rel:
        return False
    parts = rel.split("/")
    return all(part not in {"", ".", ".."} for part in parts)


def _resolve_formal_rel(root: Path, formal_dir: str | Path | None) -> str:
    if formal_dir is not None:
        raw = str(formal_dir).replace("\\", "/").strip("/")
        cand = Path(raw)
        if cand.is_absolute():
            resolved_cand = cand.resolve()
            if not resolved_cand.is_relative_to(root):
                raise StatechartCheckError(
                    f"--formal-dir ({resolved_cand}) must reside inside --root ({root})"
                )
            rel = resolved_cand.relative_to(root).as_posix()
        else:
            rel = raw
        if not _is_safe_rel_path(rel):
            raise StatechartCheckError(f"Invalid --formal-dir path: {formal_dir!r}")
        if _has_symlink_component(root, rel):
            raise StatechartCheckError(f"formal dir must not be or traverse a symlink: {rel}")
        return rel

    for candidate in ("formal", "h2f/formal"):
        if (root / candidate / "traceability.json").is_file() or (root / candidate).is_dir():
            if _has_symlink_component(root, candidate):
                raise StatechartCheckError(
                    f"formal dir must not be or traverse a symlink: {candidate}"
                )
            return candidate
    return "formal"


def _tokenize_tla_cfg(cfg_text: str) -> list[str]:
    text = _normalize_lf(cfg_text)
    if text.startswith("\ufeff"):
        raise StatechartCheckError("TLC config starts with a UTF-8 BOM")
    tokens: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if text.startswith("\\*", i):
            nl = text.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if text.startswith("(*", i):
            depth = 1
            i += 2
            while i < n and depth > 0:
                if text.startswith("(*", i):
                    depth += 1
                    i += 2
                elif text.startswith("*)", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth != 0:
                raise StatechartCheckError("Unterminated (* ... *) comment in TLC config")
            continue
        if ch == '"':
            start = i
            i += 1
            closed = False
            while i < n:
                cur = text[i]
                if cur == "\\":
                    if i + 1 >= n:
                        raise StatechartCheckError("Unterminated string escape in TLC config")
                    i += 2
                    continue
                if cur == "\n":
                    raise StatechartCheckError("Unterminated string literal in TLC config")
                if cur == '"':
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise StatechartCheckError("Unterminated string literal in TLC config")
            tokens.append(text[start:i])
            continue
        if text.startswith("<-", i):
            tokens.append("<-")
            i += 2
            continue
        if ch in "{}()[],=!":
            tokens.append(ch)
            i += 1
            continue
        if ch.isascii() and (ch.isalnum() or ch == "_"):
            start = i
            i += 1
            while i < n and text[i].isascii() and (text[i].isalnum() or text[i] == "_"):
                i += 1
            tokens.append(text[start:i])
            continue
        raise StatechartCheckError(f"Unsupported character {ch!r} in TLC config")
    return tokens


def parse_tla_cfg(cfg_text: str) -> ParsedTlaCfg:
    tokens = _tokenize_tla_cfg(cfg_text)
    n = len(tokens)
    i = 0
    invariants: list[str] = []
    properties: list[str] = []
    constraints: list[str] = []
    action_constraints: list[str] = []
    constants: dict[str, tuple[str, tuple[str, ...]]] = {}
    singles: dict[str, str | None] = {
        "SPECIFICATION": None,
        "INIT": None,
        "NEXT": None,
        "CHECK_DEADLOCK": None,
        "VIEW": None,
        "SYMMETRY": None,
        "TYPE": None,
        "TYPE_CONSTRAINT": None,
        "POSTCONDITION": None,
        "ALIAS": None,
    }
    malformed_sections: list[str] = []
    seen_sections: set[str] = set()

    while i < n:
        raw_kw = tokens[i]
        section = _CFG_KEYWORDS.get(raw_kw)
        if section is None:
            raise StatechartCheckError(f"Unexpected token {raw_kw!r} outside TLC config section")
        i += 1

        if section == "CONSTANTS":
            while i < n and tokens[i] not in _CFG_KEYWORDS:
                lhs: list[str] = []
                while i < n and tokens[i] not in _CFG_KEYWORDS and tokens[i] not in {"=", "<-"}:
                    lhs.append(tokens[i])
                    i += 1
                if not lhs or i >= n or tokens[i] not in {"=", "<-"}:
                    raise StatechartCheckError("Malformed CONSTANTS entry in TLC config")
                op = tokens[i]
                i += 1
                rhs: list[str] = []
                if i < n and tokens[i] == "[":
                    closed_mod = False
                    while i < n:
                        tok = tokens[i]
                        rhs.append(tok)
                        i += 1
                        if tok == "]":
                            closed_mod = True
                            break
                    if not closed_mod:
                        raise StatechartCheckError("Unterminated module override in CONSTANTS")
                if i >= n or tokens[i] in _CFG_KEYWORDS:
                    raise StatechartCheckError("Missing constant value in CONSTANTS entry")
                if tokens[i] == "{":
                    depth = 0
                    while i < n:
                        tok = tokens[i]
                        rhs.append(tok)
                        i += 1
                        if tok == "{":
                            depth += 1
                        elif tok == "}":
                            depth -= 1
                            if depth == 0:
                                break
                    if depth != 0:
                        raise StatechartCheckError("Unterminated set literal in CONSTANTS")
                else:
                    rhs.append(tokens[i])
                    i += 1
                const_name = "".join(lhs)
                if const_name in constants:
                    malformed_sections.append(f"duplicate CONSTANT {const_name!r}")
                constants[const_name] = (op, tuple(rhs))
            continue

        if section in {"INVARIANTS", "PROPERTIES", "CONSTRAINTS", "ACTION_CONSTRAINTS"}:
            target = (
                invariants
                if section == "INVARIANTS"
                else properties
                if section == "PROPERTIES"
                else constraints
                if section == "CONSTRAINTS"
                else action_constraints
            )
            while i < n and tokens[i] not in _CFG_KEYWORDS:
                tok = tokens[i]
                i += 1
                if _TLA_IDENT_RE.fullmatch(tok) is None:
                    malformed_sections.append(f"invalid identifier {tok!r} in {raw_kw}")
                elif tok not in target:
                    target.append(tok)
            continue

        if section in seen_sections:
            malformed_sections.append(f"duplicate {raw_kw} section")
        seen_sections.add(section)
        section_vals: list[str] = []
        while i < n and tokens[i] not in _CFG_KEYWORDS:
            section_vals.append(tokens[i])
            i += 1
        if len(section_vals) != 1:
            malformed_sections.append(f"{raw_kw} expected 1 value, got {len(section_vals)}")
        if section_vals:
            singles[section] = section_vals[0]

    return ParsedTlaCfg(
        spec=singles["SPECIFICATION"],
        init=singles["INIT"],
        next_pred=singles["NEXT"],
        check_deadlock=singles["CHECK_DEADLOCK"],
        view=singles["VIEW"],
        symmetry=singles["SYMMETRY"],
        type_expr=singles["TYPE"],
        type_constraint=singles["TYPE_CONSTRAINT"],
        postcondition=singles["POSTCONDITION"],
        alias=singles["ALIAS"],
        invariants=invariants,
        properties=properties,
        constraints=constraints,
        action_constraints=action_constraints,
        constants=constants,
        malformed_sections=malformed_sections,
    )


def parse_tla_cfg_properties(cfg_text: str) -> tuple[list[str], list[str]]:
    parsed = parse_tla_cfg(cfg_text)
    return parsed.invariants, parsed.properties


def _replace_atomic(src: str | Path, dst: Path) -> None:
    is_win = getattr(sys, "platform", "") == "win32" or os.name == "nt"
    attempts = 10 if is_win else 1
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            is_ro = dst.exists() and not os.access(dst, os.W_OK)
            if not is_win or attempt == attempts - 1 or is_ro:
                raise
            time.sleep(0.005 * (attempt + 1))


_UMASK_LOCK = threading.Lock()
_umask_cache: list[int] = []


def _current_umask() -> int:
    if sys.platform.startswith("linux"):
        try:
            for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
                if line.startswith("Umask:"):
                    return int(line.split(":", 1)[1].strip(), 8)
        except (OSError, ValueError):
            pass
    with _UMASK_LOCK:
        if not _umask_cache:
            umask = os.umask(0o022)
            os.umask(umask)
            _umask_cache.append(umask)
        return _umask_cache[0]


def _atomic_write_text(target: Path, text: str) -> None:
    payload = _normalize_lf(text).encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            umask = _current_umask()
            os.chmod(tmp_path, 0o666 & ~umask)
        _replace_atomic(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def resolve_tla_jar() -> Path:
    try:
        return _resolve_shared_tla_jar(expected_sha256=EXPECTED_TLA_SHA256)
    except RuntimeError as exc:
        raise StatechartCheckError(str(exc)) from exc


def resolve_statechart_cli(root: Path) -> Path:
    raw_env = os.environ.get("STATECHART_BIN")
    if raw_env is not None:
        if not raw_env.strip():
            raise StatechartCheckError("STATECHART_BIN is set but empty")
        cand = Path(raw_env)
        if ".." in cand.parts:
            raise StatechartCheckError(f"STATECHART_BIN must not contain '..': {cand}")
        if _is_link_or_junction(cand):
            raise StatechartCheckError(f"STATECHART_BIN must not be a symlink: {cand}")
        abs_cand = Path(os.path.abspath(cand if cand.is_absolute() else (Path.cwd() / cand)))
        if _is_link_or_junction(abs_cand):
            raise StatechartCheckError(f"STATECHART_BIN must not be a symlink: {cand}")
        check_base = Path(abs_cand.anchor) if abs_cand.anchor else Path("/")
        anchors = (
            Path(os.path.abspath(tempfile.gettempdir())),
            Path(os.path.abspath(root)),
            Path(os.path.abspath(Path.cwd())),
            Path(os.path.abspath(Path.home())),
        )
        for anchor in sorted(anchors, key=lambda p: len(p.parts), reverse=True):
            if abs_cand == anchor or abs_cand.is_relative_to(anchor):
                check_base = anchor
                break
        if _has_symlink_component(check_base, abs_cand.relative_to(check_base).as_posix()):
            raise StatechartCheckError(f"STATECHART_BIN must not be or traverse a symlink: {cand}")
        try:
            resolved = abs_cand.resolve(strict=True)
        except OSError as exc:
            raise StatechartCheckError(f"STATECHART_BIN does not exist: {cand}") from exc
        if not resolved.is_file():
            raise StatechartCheckError(f"STATECHART_BIN is not a regular file: {cand}")
        return resolved

    if _has_symlink_component(root, STATECHART_CLI_REL):
        raise StatechartCheckError(
            f"Statechart CLI must not be or traverse a symlink: {root / STATECHART_CLI_REL}"
        )
    local_cli = root / STATECHART_CLI_REL
    if local_cli.is_file():
        return local_cli.resolve(strict=True)

    resolved_repo_root = REPO_ROOT.resolve()
    if _has_symlink_component(resolved_repo_root, STATECHART_CLI_REL):
        raise StatechartCheckError(
            "Statechart CLI must not be or traverse a symlink: "
            f"{resolved_repo_root / STATECHART_CLI_REL}"
        )
    fallback_cli = resolved_repo_root / STATECHART_CLI_REL
    if fallback_cli.is_file():
        return fallback_cli.resolve(strict=True)

    sibling_cli = root.parent / "agystack" / STATECHART_CLI_REL
    if not _has_symlink_component(root.parent, f"agystack/{STATECHART_CLI_REL}") and sibling_cli.is_file():
        return sibling_cli.resolve(strict=True)

    raise StatechartCheckError(f"Missing statechart CLI at {local_cli} or {fallback_cli}")


def _build_statechart_cmd(cli_path: Path, args: Sequence[str]) -> list[str]:
    if os.name == "nt" and cli_path.name == "statechart":
        ts_entry = cli_path.parent / "statechart.ts"
        if _is_link_or_junction(ts_entry):
            raise StatechartCheckError(
                f"statechart.ts must not be a symlink or junction: {ts_entry}"
            )
        if ts_entry.is_file():
            return ["node", "--disable-warning=ExperimentalWarning", str(ts_entry), *args]
    return [str(cli_path), *args]


def _parse_utc_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_exceptions_with_cli(
    cand_root: Path,
    pe_rel: str,
    exc_path: Path,
    cur_now: datetime,
) -> tuple[bool, str | None]:
    pe_path = cand_root / pe_rel
    if not pe_path.is_file() or _has_symlink_component(cand_root, pe_rel):
        return False, None
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-s",
                str(pe_path),
                "--file",
                str(exc_path),
                "--now",
                _format_utc(cur_now),
                "--json",
            ],
            cwd=cand_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=STATECHART_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return True, f"policy/exceptions.json: failed running {pe_rel}: {exc}"

    try:
        raw_payload: JsonValue = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}: {exc}"
        return True, f"policy/exceptions.json: {detail}"

    if not isinstance(raw_payload, dict):
        return True, f"policy/exceptions.json: invalid JSON output from {pe_rel}"
    ok_val = raw_payload.get("ok")
    if not isinstance(ok_val, bool):
        return True, f"policy/exceptions.json: missing boolean 'ok' from {pe_rel}"
    if ok_val and proc.returncode == 0:
        return True, None

    violations_val = raw_payload.get("violations")
    violations: list[str] = []
    if isinstance(violations_val, list):
        for entry in violations_val:
            if isinstance(entry, str) and entry.strip():
                violations.append(entry)
    detail = "; ".join(violations) if violations else (
        proc.stderr.strip() or f"exit {proc.returncode}"
    )
    return True, f"policy/exceptions.json: {detail}"


def _find_active_chart_waiver(
    root: Path,
    *,
    slug: str,
    formal_rel: str,
    cfg_rel: str,
    now: datetime | None = None,
) -> tuple[str | None, str | None]:
    exc_rel = "policy/exceptions.json"
    if _has_symlink_component(root, exc_rel):
        return None, f"{exc_rel} must not be or traverse a symlink"
    exc_path = root / exc_rel
    if not exc_path.is_file():
        return None, None

    cur_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    allowed_scopes = {slug, f"{formal_rel}/{slug}", cfg_rel, f"{formal_rel}/*"}
    expected_check = "statechart-degenerate-bounds"

    here_parents = Path(__file__).resolve().parents
    candidates = [REPO_ROOT]
    if len(here_parents) > 3 and here_parents[3] not in candidates:
        candidates.append(here_parents[3])
    pe_rel = "tools/guardrails/policy_exceptions.py"
    for cand_root in candidates:
        handled, cli_err = _validate_exceptions_with_cli(cand_root, pe_rel, exc_path, cur_now)
        if handled:
            if cli_err is not None:
                return None, cli_err
            break

    try:
        raw_doc: JsonValue = json.loads(exc_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"invalid {exc_rel}: {exc}"
    if not isinstance(raw_doc, dict):
        return None, f"{exc_rel} root must be an object"
    sv = raw_doc.get("schema_version")
    if type(sv) is not int or sv != 1:
        return None, f"{exc_rel} schema_version must be 1"
    raw_cap = raw_doc.get("max_concurrent_open", 2)
    if type(raw_cap) is not int or raw_cap < 1 or raw_cap > 2:
        return None, f"{exc_rel} max_concurrent_open must be in 1..2"
    entries = raw_doc.get("exceptions")
    if not isinstance(entries, list):
        return None, f"{exc_rel} exceptions must be a list"

    valid_statuses = {"open", "closed", "resolved", "expired", "revoked"}
    required_fields = (
        "id",
        "scope",
        "check",
        "reason",
        "owner_notified",
        "created_at",
        "expires_at",
        "rectification_plan",
        "tracking_issue",
        "status",
    )
    issue_url_re = re.compile(
        r"^https://github\.com/"
        r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)/"
        r"([A-Za-z0-9_.-]{1,100})/issues/([1-9][0-9]*)$"
    )
    seen_ids: set[str] = set()
    seen_open_issues: dict[str, str] = {}
    open_count = 0
    matched_id: str | None = None

    for idx, item in enumerate(entries):
        if not isinstance(item, dict):
            return None, f"{exc_rel} exceptions[{idx}] must be an object"
        missing = [f for f in required_fields if f not in item]
        if missing:
            return None, f"{exc_rel} exceptions[{idx}] missing field(s): {', '.join(missing)}"
        exc_id = item.get("id")
        if not isinstance(exc_id, str) or not exc_id.strip():
            return None, f"{exc_rel} exceptions[{idx}].id must be a non-empty string"
        exc_id_s = exc_id.strip()
        if exc_id_s in seen_ids:
            return None, f"{exc_rel} duplicate exception id {exc_id_s!r}"
        seen_ids.add(exc_id_s)

        for str_field in ("scope", "check", "reason", "rectification_plan"):
            val = item.get(str_field)
            if not isinstance(val, str) or not val.strip():
                return None, f"{exc_rel} {exc_id_s}: {str_field} must be a non-empty string"

        status = item.get("status")
        if not isinstance(status, str) or status not in valid_statuses:
            return None, f"{exc_rel} {exc_id_s}: invalid status {status!r}"

        raw_issue = item.get("tracking_issue")
        if not isinstance(raw_issue, str):
            return None, f"{exc_rel} {exc_id_s}: tracking_issue must be a GitHub issue URL string"
        issue_match = issue_url_re.fullmatch(raw_issue.strip())
        if issue_match is None:
            return None, f"{exc_rel} {exc_id_s}: invalid tracking_issue URL {raw_issue!r}"
        owner_s, repo_s, num_s = issue_match.groups()
        if repo_s in {".", ".."} or repo_s.lower().endswith(".git"):
            return None, f"{exc_rel} {exc_id_s}: invalid tracking_issue repo {repo_s!r}"
        norm_issue = f"https://github.com/{owner_s.lower()}/{repo_s.lower()}/issues/{int(num_s)}"
        if status == "open":
            prior_id = seen_open_issues.get(norm_issue)
            if prior_id is not None:
                return None, (
                    f"{exc_rel} {exc_id_s}: open waivers require individual GitHub issues "
                    f"(duplicate {raw_issue.strip()!r} also used by {prior_id})"
                )
            seen_open_issues[norm_issue] = exc_id_s

        notified = item.get("owner_notified")
        if type(notified) is not bool:
            return None, f"{exc_rel} {exc_id_s}: owner_notified must be a boolean"
        if status == "open" and notified is not True:
            return None, f"{exc_rel} {exc_id_s}: open exception requires owner_notified == true"

        created_dt = _parse_utc_ts(item.get("created_at"))
        expires_dt = _parse_utc_ts(item.get("expires_at"))
        if created_dt is None or expires_dt is None:
            return None, f"{exc_rel} {exc_id_s}: created_at and expires_at must be UTC ISO-8601 timestamps"
        if expires_dt < created_dt or (expires_dt - created_dt) > timedelta(days=14):
            return None, f"{exc_rel} {exc_id_s}: duration invalid or exceeds 14 days"

        if status != "open":
            continue
        open_count += 1
        if cur_now > expires_dt:
            return None, f"{exc_rel} {exc_id_s}: open exception expired"

        scope_s = str(item["scope"]).strip()
        check_s = str(item["check"]).strip()
        reason_s = str(item["reason"]).strip()
        if scope_s in allowed_scopes and check_s == expected_check and "500" in reason_s and matched_id is None:
            matched_id = exc_id_s

    if open_count > raw_cap:
        return None, f"{exc_rel} open count {open_count} exceeds max_concurrent_open ({raw_cap})"
    return matched_id, None


def _is_degenerate_drop(key: str, base_val: int, chart_val: int) -> str | None:
    lower = key.lower()
    if "fault" in lower and base_val >= 1 and chart_val == 0:
        return "fault"
    if (key in _CONCURRENCY_KEYS or "worker" in lower or "actor" in lower) and base_val >= 2 and chart_val <= 1:
        return "concurrency"
    return None


def _format_drops(drops: Sequence[DegenerateBoundDrop]) -> str:
    return ", ".join(f"{d.constant}={d.chart_value} (base {d.base_value})" for d in drops)


def _header_discloses_drops(
    md_text: str,
    drops: Sequence[DegenerateBoundDrop],
) -> bool:
    if not drops:
        return True
    fence_idx = md_text.find("```mermaid")
    header = md_text if fence_idx == -1 else md_text[:fence_idx]
    lower_header = header.lower()
    if "reduced chart bounds" not in lower_header and "omit" not in lower_header:
        return False
    return all(d.constant in header and str(d.base_value) in header for d in drops)


def _render_canonical_statechart(
    *,
    root: Path,
    slug: str,
    formal_rel: str,
    spec_rel: str,
    cfg_rel: str,
    base_cfg_rel: str,
    view_rel: str,
    jar_path: Path,
    cli_path: Path,
    degenerate_drops: Sequence[DegenerateBoundDrop] = (),
    justification_note: str | None = None,
) -> str:
    spec_path = root / spec_rel
    cfg_path = root / cfg_rel
    view_path = root / view_rel

    with tempfile.TemporaryDirectory(prefix=f"agystack-statechart-{slug}-") as tmp_dir:
        out_dir = Path(tmp_dir) / "out"
        env = dict(os.environ)
        env["TLA2TOOLS"] = str(jar_path)
        env["TLA2TOOLS_JAR"] = str(jar_path)
        cmd = _build_statechart_cmd(
            cli_path,
            [
                str(spec_path),
                "--config",
                str(cfg_path),
                "--view",
                str(view_path),
                "--out",
                str(out_dir),
            ],
        )
        proc = subprocess.run(
            cmd,
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=STATECHART_TIMEOUT_SECONDS,
            check=False,
        )
        if proc.returncode != 0:
            raise StatechartCheckError(
                f"statechart exited {proc.returncode}:\n{proc.stdout}\n{proc.stderr}"
            )

        chart_file = out_dir / "chart.mmd"
        report_file = out_dir / "report.md"
        if not chart_file.is_file():
            raise StatechartCheckError(
                "statechart did not emit chart.mmd (chart config may exceed 500 states)"
            )
        if not report_file.is_file():
            raise StatechartCheckError("statechart did not emit report.md")

        chart_mmd = _normalize_lf(chart_file.read_text(encoding="utf-8")).strip()
        report_md = _normalize_lf(report_file.read_text(encoding="utf-8")).strip()
        regen_cmd = (
            f"{STATECHART_CLI_REL} {spec_rel} "
            f"--config {cfg_rel} --view {view_rel} --out <out-dir>"
        )
        full_cfg_line = (
            f"- **Full Verification Config:** `{base_cfg_rel}` "
            "(full bounds verified by `check.sh`)\n"
            if cfg_rel != base_cfg_rel
            else ""
        )
        reduced_bounds_line = ""
        if degenerate_drops:
            note_suffix = f"; {justification_note}" if justification_note else ""
            reduced_bounds_line = (
                f"- **Reduced Chart Bounds:** omits full fault/concurrency bounds from "
                f"`{base_cfg_rel}` ({_format_drops(degenerate_drops)}; "
                f"full bounds exceed 500 states{note_suffix})\n"
            )
        return (
            f"# Verified TLC Model: `{slug}`\n\n"
            f"- **Spec:** `{spec_rel}`\n"
            f"- **Config:** `{cfg_rel}`\n"
            f"{full_cfg_line}"
            f"{reduced_bounds_line}"
            f"- **View:** `{view_rel}`\n"
            f"- **Regenerate:** `{regen_cmd}` "
            f"(or `python3 -s {formal_rel}/lib/check_statecharts.py --write`)\n\n"
            f"```mermaid\n{chart_mmd}\n```\n\n"
            f"{report_md}\n"
        )


def _check_chart_cfg_parity(
    *,
    root: Path,
    formal_rel: str,
    slug: str,
    cfg_rel: str,
    cfg_path: Path,
    base_cfg_rel: str,
    base_cfg_path: Path,
    model_cfg: dict[str, JsonValue],
    now: datetime | None = None,
) -> tuple[list[str], list[DegenerateBoundDrop], str | None]:
    errs: list[str] = []
    drops: list[DegenerateBoundDrop] = []
    justification_note: str | None = None
    trace_rel = f"{formal_rel}/traceability.json"

    safety_raw = model_cfg.get("safety_invariants")
    liveness_raw = model_cfg.get("liveness_properties")
    if not isinstance(safety_raw, list) or not all(isinstance(x, str) for x in safety_raw):
        return [f"{slug}: safety_invariants list missing in {trace_rel}"], drops, justification_note
    if not isinstance(liveness_raw, list) or not all(isinstance(x, str) for x in liveness_raw):
        return [f"{slug}: liveness_properties list missing in {trace_rel}"], drops, justification_note

    reg_invs = {x for x in safety_raw if isinstance(x, str)}
    reg_props = {x for x in liveness_raw if isinstance(x, str)}
    parsed_cfg = parse_tla_cfg(cfg_path.read_text(encoding="utf-8"))
    for issue in parsed_cfg.malformed_sections:
        errs.append(f"{slug}: {cfg_rel} malformed section ({issue})")

    cfg_invs = {inv for inv in parsed_cfg.invariants if inv != "TypeOK"}
    cfg_props = set(parsed_cfg.properties)

    missing_invs = sorted(reg_invs - cfg_invs)
    extra_invs = sorted(cfg_invs - reg_invs)
    if missing_invs:
        errs.append(f"{slug}: {cfg_rel} omits safety_invariants {missing_invs}")
    if extra_invs:
        errs.append(f"{slug}: {cfg_rel} adds undeclared invariants {extra_invs}")

    missing_props = sorted(reg_props - cfg_props)
    extra_props = sorted(cfg_props - reg_props)
    if missing_props:
        errs.append(f"{slug}: {cfg_rel} omits liveness_properties {missing_props}")
    if extra_props:
        errs.append(f"{slug}: {cfg_rel} adds undeclared properties {extra_props}")

    if cfg_rel != base_cfg_rel:
        base_parsed = parse_tla_cfg(base_cfg_path.read_text(encoding="utf-8"))
        for issue in base_parsed.malformed_sections:
            errs.append(f"{slug}: {base_cfg_rel} malformed section ({issue})")

        if set(parsed_cfg.invariants) != set(base_parsed.invariants):
            errs.append(
                f"{slug}: {cfg_rel} invariants {parsed_cfg.invariants} differ from "
                f"{base_cfg_rel} {base_parsed.invariants}"
            )
        if set(parsed_cfg.properties) != set(base_parsed.properties):
            errs.append(
                f"{slug}: {cfg_rel} properties {parsed_cfg.properties} differ from "
                f"{base_cfg_rel} {base_parsed.properties}"
            )
        if parsed_cfg.spec != base_parsed.spec:
            errs.append(
                f"{slug}: {cfg_rel} SPECIFICATION {parsed_cfg.spec!r} != "
                f"{base_cfg_rel} {base_parsed.spec!r}"
            )
        if parsed_cfg.init != base_parsed.init:
            errs.append(
                f"{slug}: {cfg_rel} INIT {parsed_cfg.init!r} != {base_cfg_rel} {base_parsed.init!r}"
            )
        if parsed_cfg.next_pred != base_parsed.next_pred:
            errs.append(
                f"{slug}: {cfg_rel} NEXT {parsed_cfg.next_pred!r} != "
                f"{base_cfg_rel} {base_parsed.next_pred!r}"
            )
        chart_dl = parsed_cfg.check_deadlock or "TRUE"
        base_dl = base_parsed.check_deadlock or "TRUE"
        if chart_dl != base_dl:
            errs.append(
                f"{slug}: {cfg_rel} CHECK_DEADLOCK {chart_dl!r} != {base_cfg_rel} {base_dl!r}"
            )
        if set(parsed_cfg.constraints) != set(base_parsed.constraints):
            errs.append(
                f"{slug}: {cfg_rel} CONSTRAINT {parsed_cfg.constraints} != "
                f"{base_cfg_rel} {base_parsed.constraints}"
            )
        if set(parsed_cfg.action_constraints) != set(base_parsed.action_constraints):
            errs.append(
                f"{slug}: {cfg_rel} ACTION_CONSTRAINT {parsed_cfg.action_constraints} != "
                f"{base_cfg_rel} {base_parsed.action_constraints}"
            )
        if parsed_cfg.view != base_parsed.view and parsed_cfg.view is None:
            errs.append(
                f"{slug}: {cfg_rel} VIEW {parsed_cfg.view!r} != {base_cfg_rel} {base_parsed.view!r}"
            )
        if parsed_cfg.symmetry != base_parsed.symmetry:
            errs.append(
                f"{slug}: {cfg_rel} SYMMETRY {parsed_cfg.symmetry!r} != "
                f"{base_cfg_rel} {base_parsed.symmetry!r}"
            )
        if parsed_cfg.type_expr != base_parsed.type_expr:
            errs.append(
                f"{slug}: {cfg_rel} TYPE {parsed_cfg.type_expr!r} != "
                f"{base_cfg_rel} {base_parsed.type_expr!r}"
            )
        if parsed_cfg.type_constraint != base_parsed.type_constraint:
            errs.append(
                f"{slug}: {cfg_rel} TYPE_CONSTRAINT {parsed_cfg.type_constraint!r} != "
                f"{base_cfg_rel} {base_parsed.type_constraint!r}"
            )
        if parsed_cfg.postcondition != base_parsed.postcondition:
            errs.append(
                f"{slug}: {cfg_rel} POSTCONDITION {parsed_cfg.postcondition!r} != "
                f"{base_cfg_rel} {base_parsed.postcondition!r}"
            )
        if parsed_cfg.alias != base_parsed.alias:
            errs.append(
                f"{slug}: {cfg_rel} ALIAS {parsed_cfg.alias!r} != "
                f"{base_cfg_rel} {base_parsed.alias!r}"
            )

        base_keys = set(base_parsed.constants.keys())
        chart_keys = set(parsed_cfg.constants.keys())
        if chart_keys != base_keys:
            missing_k = sorted(base_keys - chart_keys)
            extra_k = sorted(chart_keys - base_keys)
            errs.append(
                f"{slug}: {cfg_rel} CONSTANTS keys mismatch vs {base_cfg_rel} "
                f"(missing={missing_k}, extra={extra_k})"
            )
        for key in sorted(base_keys & chart_keys):
            b_op, b_rhs = base_parsed.constants[key]
            c_op, c_rhs = parsed_cfg.constants[key]
            if b_op != c_op:
                errs.append(f"{slug}: {cfg_rel} CONSTANT {key} operator {c_op!r} != {b_op!r}")
                continue
            is_num_pair = (
                b_op == "="
                and len(b_rhs) == 1
                and len(c_rhs) == 1
                and b_rhs[0].isascii()
                and b_rhs[0].isdigit()
                and c_rhs[0].isascii()
                and c_rhs[0].isdigit()
            )
            if is_num_pair:
                b_val = int(b_rhs[0])
                c_val = int(c_rhs[0])
                if c_val > b_val:
                    errs.append(
                        f"{slug}: {cfg_rel} CONSTANT {key} = {c_val} exceeds "
                        f"{base_cfg_rel} bound {b_val}"
                    )
                else:
                    drop_kind = _is_degenerate_drop(key, b_val, c_val)
                    if drop_kind is not None:
                        drops.append(
                            DegenerateBoundDrop(
                                constant=key,
                                chart_value=c_val,
                                base_value=b_val,
                                kind=drop_kind,
                            )
                        )
                    elif b_val >= 1 and c_val < 1 and "fault" not in key.lower():
                        errs.append(
                            f"{slug}: {cfg_rel} CONSTANT {key} = {c_val} must be >= 1 "
                            f"when {base_cfg_rel} bound is {b_val}"
                        )
            elif c_rhs != b_rhs:
                errs.append(
                    f"{slug}: {cfg_rel} CONSTANT {key} value {' '.join(c_rhs)!r} differs from "
                    f"{base_cfg_rel} {' '.join(b_rhs)!r}"
                )

        if drops:
            has_view = parsed_cfg.view is not None and bool(parsed_cfg.view.strip())
            waiver_id, waiver_err = _find_active_chart_waiver(
                root,
                slug=slug,
                formal_rel=formal_rel,
                cfg_rel=cfg_rel,
                now=now,
            )
            if waiver_err is not None:
                errs.append(f"{slug}: {waiver_err}")
            if has_view and waiver_id is not None:
                justification_note = f"VIEW `{parsed_cfg.view}` + waiver `{waiver_id}`"
            elif has_view:
                justification_note = f"VIEW `{parsed_cfg.view}` reduction"
            elif waiver_id is not None:
                justification_note = f"policy/exceptions.json waiver `{waiver_id}`"
            else:
                errs.append(
                    f"{slug}: {cfg_rel} drops fault/concurrency bounds ({_format_drops(drops)}) "
                    f"from {base_cfg_rel} without a VIEW reduction or active policy/exceptions.json "
                    "waiver justifying >500 states"
                )
        elif parsed_cfg.view != base_parsed.view:
            errs.append(
                f"{slug}: {cfg_rel} VIEW {parsed_cfg.view!r} != {base_cfg_rel} {base_parsed.view!r}"
            )

    return errs, drops, justification_note


def check_or_write_statecharts(
    root: Path,
    *,
    write: bool = False,
    formal_dir: str | Path | None = None,
    now: datetime | None = None,
) -> tuple[bool, list[str]]:
    root = root.resolve()
    formal_rel = _resolve_formal_rel(root, formal_dir)
    trace_rel = f"{formal_rel}/traceability.json"
    if _has_symlink_component(root, trace_rel):
        return False, [f"{trace_rel} must not be or traverse a symlink"]
    trace_path = root / trace_rel
    if not trace_path.is_file():
        return False, [f"Missing {trace_rel}"]

    try:
        trace_doc: JsonValue = json.loads(trace_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return False, [f"Invalid {trace_rel}: {exc}"]
    if not isinstance(trace_doc, dict):
        return False, [f"{trace_rel} root must be a JSON object"]
    models = trace_doc.get("models")
    if not isinstance(models, dict) or not models:
        return False, [f"{trace_rel} missing non-empty models object"]

    jar_path = resolve_tla_jar()
    cli_path = resolve_statechart_cli(root)
    messages: list[str] = []
    ok = True

    for slug, model_cfg in sorted(models.items()):
        if SLUG_RE.fullmatch(slug) is None:
            messages.append(f"invalid model slug {slug!r} in {trace_rel}")
            ok = False
            continue
        if not isinstance(model_cfg, dict):
            messages.append(f"{slug}: model entry must be an object")
            ok = False
            continue

        model_prefix = f"{formal_rel}/{slug}/"
        spec_rel = model_cfg.get("spec")
        base_cfgs = model_cfg.get("base_cfgs")
        if (
            not isinstance(spec_rel, str)
            or not _is_safe_rel_path(spec_rel)
            or not spec_rel.startswith(model_prefix)
            or not spec_rel.endswith(".tla")
            or _has_symlink_component(root, spec_rel)
            or not (root / spec_rel).is_file()
        ):
            messages.append(
                f"{slug}: spec must be a regular non-symlink .tla path under "
                f"{model_prefix}: {spec_rel!r}"
            )
            ok = False
            continue

        if not isinstance(base_cfgs, list) or not base_cfgs or not isinstance(base_cfgs[0], str):
            messages.append(f"{slug}: base_cfgs[0] missing")
            ok = False
            continue

        base_cfg_rel = base_cfgs[0]
        if (
            not _is_safe_rel_path(base_cfg_rel)
            or not base_cfg_rel.startswith(model_prefix)
            or _has_symlink_component(root, base_cfg_rel)
            or not (root / base_cfg_rel).is_file()
        ):
            messages.append(f"{slug}: missing or unsafe base config {base_cfg_rel!r}")
            ok = False
            continue

        spec_path = root / spec_rel
        model_rel_dir = Path(spec_rel).parent.as_posix()
        chart_cfg_rel = f"{model_rel_dir}/{spec_path.stem}-chart.cfg"
        chart_cfg_path = root / chart_cfg_rel
        if _has_symlink_component(root, chart_cfg_rel):
            messages.append(f"{slug}: {chart_cfg_rel} must not be or traverse a symlink")
            ok = False
            continue

        cfg_rel = chart_cfg_rel if chart_cfg_path.is_file() else base_cfg_rel
        try:
            parity_errors, drops, justification_note = _check_chart_cfg_parity(
                root=root,
                formal_rel=formal_rel,
                slug=slug,
                cfg_rel=cfg_rel,
                cfg_path=root / cfg_rel,
                base_cfg_rel=base_cfg_rel,
                base_cfg_path=root / base_cfg_rel,
                model_cfg=model_cfg,
                now=now,
            )
        except (StatechartCheckError, OSError, UnicodeDecodeError) as exc:
            messages.append(f"{slug}: {exc}")
            ok = False
            continue
        if parity_errors:
            messages.extend(parity_errors)
            ok = False
            continue

        view_rel = f"{model_rel_dir}/view.mjs"
        if _has_symlink_component(root, view_rel) or not (root / view_rel).is_file():
            messages.append(f"{slug}: missing or symlinked {view_rel}")
            ok = False
            continue

        target_rel = f"{model_rel_dir}/statechart.md"
        if _has_symlink_component(root, target_rel):
            messages.append(f"{slug}: {target_rel} must not be or traverse a symlink")
            ok = False
            continue
        target_path = root / target_rel

        if not write and target_path.is_file() and drops:
            try:
                existing_text = _normalize_lf(target_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError) as exc:
                messages.append(f"{slug}: failed to read {target_rel}: {exc}")
                ok = False
                continue
            if not _header_discloses_drops(existing_text, drops):
                messages.append(
                    f"{slug}: {target_rel} header does not disclose reduced chart bounds "
                    f"({_format_drops(drops)}); run {sys.executable} -s "
                    f"{formal_rel}/lib/check_statecharts.py --write"
                )
                ok = False
                continue

        try:
            canonical = _render_canonical_statechart(
                root=root,
                slug=slug,
                formal_rel=formal_rel,
                spec_rel=spec_rel,
                cfg_rel=cfg_rel,
                base_cfg_rel=base_cfg_rel,
                view_rel=view_rel,
                jar_path=jar_path,
                cli_path=cli_path,
                degenerate_drops=drops,
                justification_note=justification_note,
            )
        except (
            StatechartCheckError,
            OSError,
            UnicodeDecodeError,
            subprocess.SubprocessError,
        ) as exc:
            messages.append(f"{slug}: {exc}")
            ok = False
            continue

        if write:
            try:
                _atomic_write_text(target_path, canonical)
            except OSError as exc:
                messages.append(f"{slug}: failed to write {target_rel}: {exc}")
                ok = False
                continue
            messages.append(f"wrote {target_rel}")
            continue

        if not target_path.is_file():
            messages.append(
                f"{slug}: missing {target_rel}; "
                f"run {sys.executable} -s {formal_rel}/lib/check_statecharts.py --write"
            )
            ok = False
            continue

        try:
            actual = _normalize_lf(target_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            messages.append(f"{slug}: failed to read {target_rel}: {exc}")
            ok = False
            continue
        if actual != canonical:
            diff = "".join(
                difflib.unified_diff(
                    actual.splitlines(keepends=True),
                    canonical.splitlines(keepends=True),
                    fromfile=f"a/{target_rel}",
                    tofile=f"b/{target_rel}",
                )
            )
            messages.append(
                f"{slug}: {target_rel} drifted; "
                f"run {sys.executable} -s {formal_rel}/lib/check_statecharts.py --write\n{diff}"
            )
            ok = False
        else:
            messages.append(f"ok    {target_rel}")

    return ok, messages


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify or write deterministic statechart.md artifacts for all formal models."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        metavar="DIR",
        help="Repository root directory.",
    )
    parser.add_argument(
        "--formal-dir",
        default=None,
        help="Formal directory relative to --root (auto-detects formal/ vs h2f/formal/).",
    )
    parser.add_argument(
        "--now",
        default=None,
        help="Optional UTC ISO-8601 timestamp for deterministic policy waiver checks.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help=(
            "Verify committed statechart.md files match live statechart compiler output (default)."
        ),
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="Regenerate statechart.md files deterministically for all registered formal models.",
    )
    args = parser.parse_args(argv)
    root_arg: Path = args.root
    write_flag: bool = bool(args.write)
    root = root_arg.resolve()
    parsed_now: datetime | None = None
    if args.now is not None:
        parsed_now = _parse_utc_ts(args.now)
        if parsed_now is None:
            sys.stderr.write(f"statechart freshness check error: invalid --now {args.now!r}\n")
            return 2

    try:
        ok, messages = check_or_write_statecharts(
            root,
            write=write_flag,
            formal_dir=args.formal_dir,
            now=parsed_now,
        )
    except (StatechartCheckError, OSError, UnicodeDecodeError, ValueError) as exc:
        sys.stderr.write(f"statechart freshness check error: {exc}\n")
        return 1

    for msg in messages:
        stream = sys.stdout if ok else sys.stderr
        stream.write(f"{msg}\n")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
