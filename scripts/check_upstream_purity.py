#!/usr/bin/env python3
"""Verify three-layer upstream purity and Cursor-to-Antigravity boundary integrity."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib
import importlib.util
import itertools
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO, IO, Sequence

try:
    from tools.guardrails.win_compat import is_link_or_junction
except ImportError:

    def is_junction(path: Path) -> bool:
        if os.name == "nt":
            is_junc = getattr(os.path, "isjunction", None)
            if callable(is_junc):
                return bool(is_junc(path))
        return False

    def is_link_or_junction(path: Path) -> bool:
        return path.is_symlink() or is_junction(path)


def _has_symlink_component(root: Path, rel_posix: str) -> bool:
    cur = root
    for part in Path(rel_posix).parts:
        cur = cur / part
        if is_link_or_junction(cur):
            return True
    return False

_SETUP_RUNTIME_LOAD_SEQ = itertools.count(1)

AGYSTACK_ONLY_SKILLS = frozenset(
    {"agystack", "agystack-help", "cloud-swarm", "setup-agystack"}
)
EXEMPT_SKILL_FILES = frozenset(
    {"skills/poteto-mode/references/antigravity-tools.md"}
)
EXEMPT_SKILL_PREFIXES = ("skills/poteto-mode/scripts/watch-pr/",)
_LAYER2_SKILL_TOP_DIRS = AGYSTACK_ONLY_SKILLS | frozenset(
    p.split("/")[1]
    for p in (*EXEMPT_SKILL_FILES, *EXEMPT_SKILL_PREFIXES)
    if p.startswith("skills/")
)

_TRAILER_COMMIT_RE = re.compile(
    r"^\s*Upstream-Pstack-Commit:\s*([0-9a-fA-F]{7,40})\b",
    re.IGNORECASE | re.MULTILINE,
)

BANNED_CURSOR_RE = re.compile(
    r"\.cursor/rules"
    r"|pstack-models\.mdc"
    r"|cursor-team-kit"
    r"|api2\.cursor\.sh"
    r"|SendToUser"
    r"|SendSlackMessage"
    r"|update_state"
    r"|claude-opus-5-5"
    r"|-xhigh-fast"
    r"|\bStrReplace\b"
    r"|\bReadLints\b"
    r"|\bTodoWrite\b"
    r"|\bSemanticSearch\b"
)
DOT_CURSOR_RE = re.compile(r"\.cursor")
NEGATIVE_CURSOR_GLOB_RE = re.compile(
    r"(?:Do not|Don't) glob(?:\s+across)?\s+`?~/\.cursor/projects/\*/`?"
)
LEGACY_TOOL_ARG_RE = re.compile(
    r"\b(?:AskQuestion|subagent_type|generalPurpose|run_in_background)\b"
    r"|readonly:\s*(?:true|false)"
)
_CURSOR_LEAKAGE_PREFILTER_TOKENS: tuple[str, ...] = (
    ".cursor",
    "pstack-models.mdc",
    "cursor-team-kit",
    "SendToUser",
    "SendSlackMessage",
    "update_state",
    "claude-opus-5-5",
    "-xhigh-fast",
    "StrReplace",
    "ReadLints",
    "TodoWrite",
    "SemanticSearch",
    "AskQuestion",
    "subagent_type",
    "generalPurpose",
    "run_in_background",
    "readonly:",
)

ANTIGRAVITY_TOOL_ALLOWLIST: frozenset[str] = frozenset(
    {
        "view_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
        "grep_search",
        "find_by_name",
        "list_dir",
        "view_file_outline",
        "view_code_item",
        "run_command",
        "manage_task",
        "command_status",
        "send_command_input",
        "read_terminal",
        "invoke_subagent",
        "manage_subagents",
        "define_subagent",
        "send_message",
        "swarm",
        "ask_question",
        "generate_image",
        "google_search",
        "browse",
        "read_url_content",
        "view_content_chunk",
        "browser_subagent",
        "run_workflow",
        "create_trigger",
        "delete_trigger",
        "get_trigger",
        "list_triggers",
        "update_trigger",
        "list_skills",
        "lookup_skill",
        "lookup_skills",
        "get_skill_resources",
        "save_skill",
        "update_skill",
        "delete_skill",
        "create_github_repository",
        "fork_github_repository",
        "detach_github_repository",
        "attach_project_resource",
        "list_resources",
        "read_resource",
    }
)

BANNED_ANTIGRAVITY_TOOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("phantom_schedule_call", re.compile(r"(?<!/)\bschedule\(")),
    (
        "phantom_schedule_spaced_call",
        re.compile(r"(?<!/)\bschedule\s+\(\s*(?:\)|[A-Za-z_][A-Za-z0-9_]*\s*[:=])"),
    ),
    ("phantom_schedule_backtick", re.compile(r"(?<!/)`schedule`")),
    (
        "deprecated_schedule_arg",
        re.compile(r"\b(?:TimerCondition|DurationSeconds|CronExpression)\b"),
    ),
    (
        "legacy_file_or_search_tool",
        re.compile(
            r"\b(?:edit_file|write_file|search_web|multi_edit|apply_patch|todo_write|str_replace_editor|bash_tool)\b"
        ),
    ),
    ("legacy_read_file_tool", re.compile(r"\bread_file\b")),
)
_ANTIGRAVITY_TOOL_PREFILTER_TOKENS: tuple[str, ...] = (
    "schedule",
    "TimerCondition",
    "DurationSeconds",
    "CronExpression",
    "edit_file",
    "write_file",
    "search_web",
    "multi_edit",
    "apply_patch",
    "todo_write",
    "str_replace_editor",
    "bash_tool",
    "read_file",
)


class CheckStatus(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    SKIP = "skip"


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: CheckStatus
    summary: str
    violations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status.value,
            "summary": self.summary,
            "violations": list(self.violations),
        }


@dataclass(frozen=True)
class PurityReport:
    checks: list[CheckResult]
    fail_on_skip: bool = False

    @property
    def ok(self) -> bool:
        disallowed = (
            {CheckStatus.FAIL, CheckStatus.SKIP}
            if self.fail_on_skip
            else {CheckStatus.FAIL}
        )
        return all(c.status not in disallowed for c in self.checks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": [c.to_dict() for c in self.checks],
        }


def is_exempt_skill_path(rel_posix: str) -> bool:
    """Return True if a path under skills/ is an agystack-only adapter path."""
    normalized = rel_posix.lstrip("./")
    parts = normalized.split("/")
    if len(parts) < 2 or parts[0] != "skills":
        return True
    if parts[1] in AGYSTACK_ONLY_SKILLS:
        return True
    if normalized in EXEMPT_SKILL_FILES:
        return True
    return any(
        normalized == prefix.rstrip("/") or normalized.startswith(prefix)
        for prefix in EXEMPT_SKILL_PREFIXES
    )


def _shas_match(sha_a: str, sha_b: str) -> bool:
    a = sha_a.strip().lower()
    b = sha_b.strip().lower()
    if len(a) < 7 or len(b) < 7:
        return False
    return a.startswith(b) or b.startswith(a)


_HEX_OID_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
_GIT_OBJECT_TYPES = frozenset({"blob", "tree", "commit", "tag"})


def _display_path(value: str) -> str:
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-8", errors="surrogateescape").decode(
            "utf-8", errors="backslashreplace"
        )


def _run_git(
    repo: Path, args: Sequence[str], *, check: bool = True
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
    )
    if check and proc.returncode != 0:
        detail = _display_path(
            proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        )
        raise RuntimeError(f"git {_display_path(' '.join(args))} failed: {detail}")
    return proc


def _git_show_bytes(repo: Path, ref: str, rel_posix: str) -> bytes | None:
    spec = f"{ref}:{rel_posix}"
    spec_bytes = spec.encode("utf-8", errors="surrogateescape")
    if b"\x00" in spec_bytes:
        return None
    spec_arg: str | bytes = spec if os.name == "nt" else spec_bytes
    proc = subprocess.run(
        ["git", "-C", str(repo), "show", spec_arg],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    if size == 0:
        return b""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise RuntimeError(
                f"Unexpected EOF from git cat-file --batch ({remaining} byte(s) remaining)"
            )
        chunks.append(chunk)
        remaining -= len(chunk)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


class _GitBatchObjectReader:
    """Context-managed binary `git cat-file --batch` reader for repeated blob lookups."""

    def __init__(self, repo_root: Path) -> None:
        self._repo_root = repo_root
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_file: IO[bytes] | None = None
        self._closed = False
        self._served_any = False
        self._not_a_git_repo = False

    def __enter__(self) -> _GitBatchObjectReader:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _ensure_started(self) -> subprocess.Popen[bytes]:
        if self._closed:
            raise RuntimeError("_GitBatchObjectReader is closed")
        if self._proc is None:
            stderr_file = tempfile.TemporaryFile()
            try:
                self._proc = subprocess.Popen(
                    ["git", "-C", str(self._repo_root), "cat-file", "--batch"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=stderr_file,
                )
            except BaseException:
                stderr_file.close()
                raise
            self._stderr_file = stderr_file
        return self._proc

    def _shutdown_proc(
        self,
        proc: subprocess.Popen[bytes],
        *,
        terminate_first: bool,
        read_stderr: bool,
    ) -> str:
        stderr_file = self._stderr_file
        self._proc = None
        self._stderr_file = None
        stderr_bytes = b""
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            if terminate_first and proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=2 if terminate_first else 5)
            except subprocess.TimeoutExpired:
                if not terminate_first:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2)
                else:
                    proc.kill()
                    proc.wait(timeout=2)
            if read_stderr and stderr_file is not None and not stderr_file.closed:
                with contextlib.suppress(OSError):
                    stderr_file.seek(0)
                    stderr_bytes = stderr_file.read()
        finally:
            for stream in (proc.stdin, proc.stdout):
                if stream is not None and not stream.closed:
                    with contextlib.suppress(OSError):
                        stream.close()
            if stderr_file is not None and not stderr_file.closed:
                with contextlib.suppress(OSError):
                    stderr_file.close()
        return stderr_bytes.decode("utf-8", errors="replace").strip()

    def close(self) -> None:
        self._closed = True
        proc = self._proc
        if proc is not None:
            self._shutdown_proc(proc, terminate_first=False, read_stderr=False)

    def read_blob(self, ref: str, rel_posix: str) -> bytes | None:
        if self._not_a_git_repo:
            return None
        spec = f"{ref}:{rel_posix}"
        if "\n" in spec or "\r" in spec or "\x00" in spec:
            return _git_show_bytes(self._repo_root, ref, rel_posix)

        proc = self._ensure_started()
        assert proc.stdin is not None and proc.stdout is not None
        io_err: OSError | None = None
        spec_bytes = spec.encode("utf-8", errors="surrogateescape")
        try:
            proc.stdin.write(spec_bytes + b"\n")
            proc.stdin.flush()
            header_bytes = proc.stdout.readline()
        except OSError as exc:
            io_err = exc
            header_bytes = b""

        if not header_bytes:
            stderr_text = self._shutdown_proc(
                proc, terminate_first=True, read_stderr=True
            )
            if not self._served_any and "not a git repository" in stderr_text.lower():
                self._not_a_git_repo = True
                return None
            detail = (
                stderr_text
                or (str(io_err) if io_err is not None else f"exit {proc.returncode}")
            )
            raise RuntimeError(f"git cat-file --batch failed: {detail}") from io_err

        self._served_any = True
        header_line = header_bytes.rstrip(b"\r\n")
        if header_line in (
            spec_bytes + b" missing",
            spec_bytes + b" ambiguous",
            spec_bytes + b" excluded",
        ):
            return None

        header = header_line.decode("utf-8", errors="backslashreplace")
        parts = header.split(" ")
        if (
            len(parts) != 3
            or _HEX_OID_RE.fullmatch(parts[0]) is None
            or parts[1] not in _GIT_OBJECT_TYPES
            or not parts[2].isdigit()
        ):
            self._shutdown_proc(proc, terminate_first=True, read_stderr=False)
            raise RuntimeError(f"Unexpected git cat-file --batch header: {header!r}")

        obj_type = parts[1]
        size = int(parts[2])
        payload = _read_exact(proc.stdout, size)
        delimiter = _read_exact(proc.stdout, 1)
        if delimiter == b"\r":
            delimiter = _read_exact(proc.stdout, 1)
        if delimiter != b"\n":
            self._shutdown_proc(proc, terminate_first=True, read_stderr=False)
            raise RuntimeError(
                f"Unexpected git cat-file --batch record delimiter: {delimiter!r}"
            )
        return payload if obj_type == "blob" else None


@contextlib.contextmanager
def _use_object_reader(
    repo_root: Path, object_reader: _GitBatchObjectReader | None
) -> Iterator[_GitBatchObjectReader]:
    if object_reader is not None:
        yield object_reader
        return
    with _GitBatchObjectReader(repo_root) as reader:
        yield reader


def _read_target_bytes(
    repo_root: Path,
    rel_posix: str,
    target_ref: str | None,
    *,
    object_reader: _GitBatchObjectReader | None = None,
) -> bytes | None:
    if target_ref is not None:
        if object_reader is not None:
            return object_reader.read_blob(target_ref, rel_posix)
        return _git_show_bytes(repo_root, target_ref, rel_posix)
    path = repo_root / rel_posix
    return path.read_bytes() if path.is_file() else None


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_json_dict(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"Missing {label}: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {label} ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{label} root must be a JSON object: {path}")
    return data


def _extract_approved_pstack_shas(manifest: dict[str, Any]) -> list[str]:
    shas: list[str] = []
    for entry in manifest.get("ported_pstack_commits", []):
        if isinstance(entry, str) and entry.strip():
            shas.append(entry.strip().lower())
        elif isinstance(entry, dict):
            val = entry.get("sha") or entry.get("pstack_sha") or entry.get("commit")
            if isinstance(val, str) and val.strip():
                shas.append(val.strip().lower())
    return shas


def _discover_principle_files(repo_root: Path, target_ref: str | None) -> list[str]:
    if target_ref is None:
        skills_dir = repo_root / "skills"
        if not skills_dir.is_dir():
            return []
        is_windows = os.name == "nt"
        found: list[str] = []
        with os.scandir(skills_dir) as entries:
            for entry in entries:
                entry_name = entry.name.lower() if is_windows else entry.name
                if (
                    entry_name.startswith("principle-")
                    and entry.is_dir()
                    and os.path.isfile(os.path.join(entry.path, "SKILL.md"))
                ):
                    found.append(f"skills/{entry.name}/SKILL.md")
        return sorted(found)
    proc = _run_git(
        repo_root,
        [
            "-c",
            "core.quotePath=false",
            "ls-tree",
            "-r",
            "-z",
            "--name-only",
            target_ref,
            "--",
            "skills",
        ],
        check=False,
    )
    if proc.returncode != 0:
        return []
    return sorted(
        rel_posix
        for rel_posix in proc.stdout.split("\x00")
        if rel_posix and re.fullmatch(r"skills/principle-[^/]+/SKILL\.md", rel_posix)
    )


def check_pstack_base_parity(
    *,
    repo_root: Path,
    manifest: dict[str, Any],
    hashes_path: Path,
    pstack_dir: Path | None = None,
    target_ref: str | None = None,
    object_reader: _GitBatchObjectReader | None = None,
) -> CheckResult:
    """Check 1: Verify pstack_sha parity, 24 principle skills, and SHA-256 digests."""
    try:
        hashes_doc = _load_json_dict(hashes_path, "pstack base hashes")
    except ValueError as exc:
        return CheckResult(
            name="pstack_base_parity",
            status=CheckStatus.FAIL,
            summary=str(exc),
            violations=[str(exc)],
        )

    violations: list[str] = []
    manifest_sha = str(manifest.get("pstack_sha", "")).strip()
    hashes_sha = str(hashes_doc.get("pstack_sha", "")).strip()
    if not manifest_sha or hashes_sha != manifest_sha:
        violations.append(
            f"pstack_sha mismatch: hashes={hashes_sha!r} != manifest={manifest_sha!r}"
        )

    recorded = hashes_doc.get("files")
    if not isinstance(recorded, dict) or not recorded:
        msg = f"{hashes_path} missing non-empty 'files' mapping"
        violations.append(msg)
        return CheckResult(
            name="pstack_base_parity",
            status=CheckStatus.FAIL,
            summary=msg,
            violations=violations,
        )

    declared_count = hashes_doc.get("file_count")
    if declared_count is not None and declared_count != len(recorded):
        violations.append(
            f"file_count mismatch in {hashes_path}: {declared_count} != {len(recorded)}"
        )

    principle_files = _discover_principle_files(repo_root, target_ref)
    if len(principle_files) < 24:
        violations.append(
            f"Expected at least 24 principle-*/SKILL.md files, found {len(principle_files)}"
        )
    for rel in principle_files:
        if rel not in recorded:
            violations.append(
                f"Principle file missing from base hashes: {_display_path(rel)}"
            )

    if pstack_dir is not None:
        if not pstack_dir.is_dir():
            violations.append(f"--pstack-dir does not exist: {pstack_dir}")
        else:
            git_head = _run_git(pstack_dir, ["rev-parse", "HEAD"], check=False)
            if git_head.returncode == 0:
                actual_head = git_head.stdout.strip()
                if actual_head != manifest_sha:
                    violations.append(
                        f"--pstack-dir HEAD {actual_head} != manifest pstack_sha {manifest_sha}"
                    )

    reader_ctx: contextlib.AbstractContextManager[_GitBatchObjectReader | None] = (
        _use_object_reader(repo_root, object_reader)
        if target_ref is not None
        else contextlib.nullcontext(None)
    )
    with reader_ctx as active_reader:
        for rel_posix, expected_sha in sorted(recorded.items()):
            if not isinstance(expected_sha, str) or len(expected_sha) != 64:
                violations.append(
                    f"Invalid SHA-256 entry for {rel_posix}: {expected_sha!r}"
                )
                continue
            if target_ref is None and is_link_or_junction(repo_root / rel_posix):
                violations.append(f"Symlinked base file not allowed: {rel_posix}")
                continue
            data = _read_target_bytes(
                repo_root, rel_posix, target_ref, object_reader=active_reader
            )
            if data is None:
                violations.append(f"Missing tracked base file in repo: {rel_posix}")
                continue
            actual_sha = _sha256_bytes(data)
            if actual_sha != expected_sha:
                violations.append(
                    f"Hash mismatch for {rel_posix}: actual={actual_sha[:12]} expected={expected_sha[:12]}"
                )
            if pstack_dir is not None and pstack_dir.is_dir():
                upstream_path = pstack_dir / rel_posix
                if not upstream_path.is_file():
                    violations.append(f"Missing file in --pstack-dir: {rel_posix}")
                else:
                    upstream_sha = _sha256_bytes(upstream_path.read_bytes())
                    if upstream_sha != expected_sha:
                        violations.append(
                            f"--pstack-dir mismatch for {rel_posix}: "
                            f"pstack={upstream_sha[:12]} recorded={expected_sha[:12]}"
                        )

    if violations:
        return CheckResult(
            name="pstack_base_parity",
            status=CheckStatus.FAIL,
            summary=f"{len(violations)} pstack base parity violation(s)",
            violations=violations,
        )

    live_note = f" + live --pstack-dir ({pstack_dir})" if pstack_dir else ""
    return CheckResult(
        name="pstack_base_parity",
        status=CheckStatus.PASS,
        summary=(
            f"Verified {len(recorded)} pstack base hashes ({len(principle_files)} principles)"
            f" at {manifest_sha[:12]}{live_note}"
        ),
    )


def _git_commits_by_path(
    repo_root: Path,
    base_sha: str,
    target_sha: str,
    target_paths: set[str],
) -> dict[str, list[tuple[str, str]]]:
    nonce = secrets.token_hex(16)
    rec_sep = f"\x1e{nonce}:REC\x1e"
    end_sep = f"\x1f{nonce}:END\x1f"
    log_format = f"%x1e{nonce}:REC%x1e%H%x00%B%x1f{nonce}:END%x1f"
    proc = _run_git(
        repo_root,
        [
            "-c",
            "core.quotePath=false",
            "log",
            "--no-merges",
            "--no-renames",
            "-z",
            f"--format={log_format}",
            "--name-only",
            f"{base_sha}..{target_sha}",
            "--",
            "skills",
        ],
    )
    commits_by_path: dict[str, list[tuple[str, str]]] = {}
    for record in proc.stdout.split(rec_sep):
        if not record:
            continue
        header, sep, tail = record.partition(end_sep)
        if not sep:
            raise RuntimeError(
                "Malformed git log record while auditing skill commit history"
            )
        commit_sha, sha_sep, message = header.partition("\x00")
        if not sha_sep:
            raise RuntimeError(
                "Malformed git log header while auditing skill commit history"
            )
        commit_sha = commit_sha.strip()
        if tail.startswith("\x00"):
            tail = tail[1:]
        if tail.startswith("\r\n"):
            tail = tail[2:]
        elif tail.startswith("\n"):
            tail = tail[1:]
        for rel_posix in tail.split("\x00"):
            if rel_posix and rel_posix in target_paths:
                commits_by_path.setdefault(rel_posix, []).append((commit_sha, message))
    return commits_by_path


def check_fork_pollution(
    *,
    repo_root: Path,
    manifest: dict[str, Any],
    base_ref: str | None = None,
    target_ref: str | None = None,
    object_reader: _GitBatchObjectReader | None = None,
) -> CheckResult:
    """Check 2: Ensure pstack-origin skills have zero unapproved fork edits."""
    resolved_base = (base_ref or str(manifest.get("agystack_sha", ""))).strip()
    resolved_target = (target_ref or "HEAD").strip()
    if not resolved_base:
        msg = "Manifest missing agystack_sha and no --base-ref provided"
        return CheckResult(
            name="fork_pollution_guard",
            status=CheckStatus.FAIL,
            summary=msg,
            violations=[msg],
        )

    base_probe = _run_git(
        repo_root, ["rev-parse", "--verify", f"{resolved_base}^{{commit}}"], check=False
    )
    target_probe = _run_git(
        repo_root,
        ["rev-parse", "--verify", f"{resolved_target}^{{commit}}"],
        check=False,
    )
    if base_probe.returncode != 0 or target_probe.returncode != 0:
        return CheckResult(
            name="fork_pollution_guard",
            status=CheckStatus.SKIP,
            summary=(
                f"Skipped git-history check: base {resolved_base[:12]} or target "
                f"{resolved_target[:12]} unavailable in local git history"
            ),
        )

    base_sha = base_probe.stdout.strip()
    target_sha = target_probe.stdout.strip()
    anc_proc = _run_git(
        repo_root, ["merge-base", "--is-ancestor", base_sha, target_sha], check=False
    )
    if anc_proc.returncode != 0:
        return CheckResult(
            name="fork_pollution_guard",
            status=CheckStatus.SKIP,
            summary=(
                f"Skipped git-history check: {base_sha[:12]} is not an ancestor of "
                f"{target_sha[:12]}"
            ),
        )

    approved_shas = _extract_approved_pstack_shas(manifest)
    diff_proc = _run_git(
        repo_root,
        [
            "-c",
            "core.quotePath=false",
            "diff",
            "-z",
            "--name-only",
            base_sha,
            target_sha,
            "--",
            "skills",
        ],
    )
    changed_paths = [p for p in diff_proc.stdout.split("\x00") if p]
    non_exempt_paths = [
        rel_posix
        for rel_posix in sorted(changed_paths)
        if not is_exempt_skill_path(rel_posix)
    ]

    violations: list[str] = []
    checked_count = len(non_exempt_paths)
    if non_exempt_paths:
        commits_by_path = _git_commits_by_path(
            repo_root, base_sha, target_sha, set(non_exempt_paths)
        )
        with _use_object_reader(repo_root, object_reader) as active_reader:
            for rel_posix in non_exempt_paths:
                display_rel = _display_path(rel_posix)
                commits = commits_by_path.get(rel_posix, [])
                if not commits:
                    violations.append(
                        f"{display_rel}: differs from {base_sha[:12]} with no attributing non-merge commit"
                    )
                    continue
                base_blob = active_reader.read_blob(base_sha, rel_posix)
                final_blob = active_reader.read_blob(target_sha, rel_posix)
                if base_blob is None and final_blob is None:
                    violations.append(
                        f"{display_rel}: reported changed between {base_sha[:12]} and "
                        f"{target_sha[:12]} but blob unreadable at both base and target"
                    )
                    continue
                clean_blob = base_blob
                unapproved: list[str] = []
                for commit_sha, message in reversed(commits):
                    cur_blob = active_reader.read_blob(commit_sha, rel_posix)
                    trailers = [m.lower() for m in _TRAILER_COMMIT_RE.findall(message)]
                    is_approved = any(
                        _shas_match(trailer, approved)
                        for trailer in trailers
                        for approved in approved_shas
                    )
                    if is_approved and not unapproved:
                        clean_blob = cur_blob
                    elif cur_blob == clean_blob:
                        unapproved.clear()
                    else:
                        unapproved.append(commit_sha[:12])
                if final_blob == clean_blob:
                    unapproved.clear()
                elif unapproved:
                    violations.append(
                        f"{display_rel}: modified in commit(s) {', '.join(unapproved)} without "
                        f"matching Upstream-Pstack-Commit trailer"
                    )
                else:
                    violations.append(
                        f"{display_rel}: blob at {target_sha[:12]} diverges from approved "
                        f"watermark (unattributed merge edit)"
                    )

    if target_ref is None:
        wt_diff = _run_git(
            repo_root,
            [
                "-c",
                "core.quotePath=false",
                "diff",
                "-z",
                "--name-only",
                "HEAD",
                "--",
                "skills",
            ],
        )
        wt_cached = _run_git(
            repo_root,
            [
                "-c",
                "core.quotePath=false",
                "diff",
                "-z",
                "--cached",
                "--name-only",
                "HEAD",
                "--",
                "skills",
            ],
        )
        wt_untracked = _run_git(
            repo_root,
            [
                "-c",
                "core.quotePath=false",
                "ls-files",
                "-z",
                "--others",
                "--exclude-standard",
                "--",
                "skills",
            ],
        )
        dirty_paths = {
            p
            for p in (
                *wt_diff.stdout.split("\x00"),
                *wt_cached.stdout.split("\x00"),
                *wt_untracked.stdout.split("\x00"),
            )
            if p
        }
        for rel_posix in sorted(dirty_paths):
            if not is_exempt_skill_path(rel_posix):
                violations.append(
                    f"{_display_path(rel_posix)}: uncommitted modification on pstack-origin skill"
                )

    if violations:
        return CheckResult(
            name="fork_pollution_guard",
            status=CheckStatus.FAIL,
            summary=f"{len(violations)} unapproved fork modification(s) on pstack-origin skills",
            violations=violations,
        )

    return CheckResult(
        name="fork_pollution_guard",
        status=CheckStatus.PASS,
        summary=(
            f"Verified zero unapproved fork edits across {checked_count} ported "
            f"pstack-origin file(s) since {base_sha[:12]}"
        ),
    )


def _is_excluded_doc(rel_path: Path) -> bool:
    parts = rel_path.parts
    if "node_modules" in parts:
        return True
    return any(
        parts[idx : idx + 2] == ("scripts", "test") for idx in range(len(parts) - 1)
    )


def _is_allowed_legacy_mapping_row(rel_posix: str, line: str) -> bool:
    if rel_posix != "skills/poteto-mode/references/antigravity-tools.md":
        return False
    stripped = line.strip()
    if not stripped.startswith("|"):
        return False
    return any(
        token in stripped
        for token in ("`TypeName:", "`ask_question`", "Default. Antigravity subagents")
    )


def _walk_markdown_rel_paths(
    repo_root: Path, top_dir: str, *, layer2_only: bool = False
) -> list[str]:
    root = repo_root / top_dir
    if not root.is_dir():
        return []
    is_windows = os.name == "nt"
    rel_paths: list[str] = []
    repo_str = str(repo_root)
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, repo_str).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
        is_skills_root = layer2_only and rel_dir == "skills"
        in_scripts_dir = rel_dir == "scripts" or rel_dir.endswith("/scripts")
        dirnames[:] = [
            dname
            for dname in dirnames
            if dname != "node_modules"
            and not (dname == "test" and in_scripts_dir)
            and not (is_skills_root and dname not in _LAYER2_SKILL_TOP_DIRS)
        ]
        for fname in filenames:
            if not (
                fname.lower().endswith(".md") if is_windows else fname.endswith(".md")
            ):
                continue
            rel_posix = f"{rel_dir}/{fname}" if rel_dir else fname
            if (
                layer2_only
                and top_dir == "skills"
                and not is_exempt_skill_path(rel_posix)
            ):
                continue
            rel_paths.append(rel_posix)
    if is_windows:
        rel_paths.sort(key=lambda p: p.lower().split("/"))
    else:
        rel_paths.sort(key=lambda p: p.split("/"))
    return rel_paths


def _iter_markdown_docs(
    repo_root: Path,
    target_ref: str | None,
    *,
    object_reader: _GitBatchObjectReader | None = None,
) -> list[tuple[str, str]]:
    docs: list[tuple[str, str]] = []
    if target_ref is None:
        for top_dir in ("skills", "rules", "agents"):
            for rel_posix in _walk_markdown_rel_paths(repo_root, top_dir):
                docs.append(
                    (rel_posix, (repo_root / rel_posix).read_text(encoding="utf-8"))
                )
        return docs

    proc = _run_git(
        repo_root,
        [
            "-c",
            "core.quotePath=false",
            "ls-tree",
            "-r",
            "-z",
            "--name-only",
            target_ref,
            "--",
            "skills",
            "rules",
            "agents",
        ],
    )
    rel_paths = [
        rel_posix
        for rel_posix in sorted(p for p in proc.stdout.split("\x00") if p)
        if rel_posix.endswith(".md") and not _is_excluded_doc(Path(rel_posix))
    ]
    if not rel_paths:
        return docs
    with _use_object_reader(repo_root, object_reader) as active_reader:
        for rel_posix in rel_paths:
            blob = active_reader.read_blob(target_ref, rel_posix)
            if blob is None:
                raise RuntimeError(
                    f"Unable to read markdown blob {target_ref}:{_display_path(rel_posix)}"
                )
            docs.append((rel_posix, blob.decode("utf-8")))
    return docs


def check_cursor_leakage(
    *,
    repo_root: Path,
    target_ref: str | None = None,
    object_reader: _GitBatchObjectReader | None = None,
) -> CheckResult:
    """Check 3: Scan skills/, rules/, and agents/ *.md for banned Cursor tokens."""
    try:
        docs = _iter_markdown_docs(repo_root, target_ref, object_reader=object_reader)
    except RuntimeError as exc:
        return CheckResult(
            name="cursor_token_leakage",
            status=CheckStatus.FAIL,
            summary=str(exc),
            violations=[str(exc)],
        )
    violations: list[str] = []
    for rel_posix, content in docs:
        if not any(tok in content for tok in _CURSOR_LEAKAGE_PREFILTER_TOKENS):
            continue
        display_rel = _display_path(rel_posix)
        for lineno, line in enumerate(content.splitlines(), 1):
            if not any(tok in line for tok in _CURSOR_LEAKAGE_PREFILTER_TOKENS):
                continue
            banned_match = BANNED_CURSOR_RE.search(line)
            if banned_match:
                violations.append(
                    f"{display_rel}:{lineno}: banned token {banned_match.group(0)!r}"
                )
                continue
            if ".cursor" in line:
                sanitized = NEGATIVE_CURSOR_GLOB_RE.sub("", line)
                if DOT_CURSOR_RE.search(sanitized):
                    violations.append(
                        f"{display_rel}:{lineno}: unguarded '.cursor' reference"
                    )
                    continue
            legacy_match = LEGACY_TOOL_ARG_RE.search(line)
            if legacy_match and not _is_allowed_legacy_mapping_row(rel_posix, line):
                violations.append(
                    f"{display_rel}:{lineno}: banned legacy Cursor token {legacy_match.group(0)!r}"
                )

    if violations:
        return CheckResult(
            name="cursor_token_leakage",
            status=CheckStatus.FAIL,
            summary=f"{len(violations)} Cursor token leakage violation(s)",
            violations=violations,
        )

    return CheckResult(
        name="cursor_token_leakage",
        status=CheckStatus.PASS,
        summary=f"Scanned {len(docs)} markdown files with 0 Cursor token leaks",
    )


_FRONTMATTER_OPEN_RE = re.compile(r"\A---[ \t]*(?:\r?\n|\Z)")
_FRONTMATTER_DELIM_LINE_RE = re.compile(r"---[ \t]*")

_BROWSER_SANDBOX_REFERENCES_RE = re.compile(r"\bbrowser_sandbox/references(?:/|\b)")
_BROWSER_SUBAGENT_RE = re.compile(
    r"\bbrowser(?:_subagent|\W+subagent)\b|\bsandboxed\s+browser\b",
    re.IGNORECASE,
)
_REFERENCE_STAGING_RE = re.compile(r"\breferences?\b", re.IGNORECASE)
_DISALLOWED_READ_FILE_CONTEXT_RE = re.compile(
    r"(?:^|\s)[\"']?tools[\"']?\s*:|\b(?:workspace|host|codebase|repo(?:sitory)?|arbitrary)\b|\blocal\s+files?\b",
    re.IGNORECASE,
)
_READ_FILE_RE = re.compile(r"\bread_file\b")


def _strip_yaml_inline_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line


def _strip_yaml_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and (
        (value.startswith('"') and value.endswith('"'))
        or (value.startswith("'") and value.endswith("'"))
    ):
        return value[1:-1]
    return value


def _split_frontmatter_lines(content: str) -> tuple[list[str] | None, str | None]:
    if not _FRONTMATTER_OPEN_RE.match(content):
        return None, None
    lines = content.splitlines()
    for close_idx in range(1, len(lines)):
        if _FRONTMATTER_DELIM_LINE_RE.fullmatch(lines[close_idx]):
            return lines[1:close_idx], None
    return None, "1: unclosed YAML frontmatter"


def _extract_agent_tools(
    content: str,
) -> tuple[list[tuple[int, str]], set[int], str | None]:
    fm_lines, fm_err = _split_frontmatter_lines(content)
    if fm_err is not None:
        return [], set(), fm_err
    if fm_lines is None:
        return [], set(), None

    tools_with_lines: list[tuple[int, str]] = []
    tools_line_numbers: set[int] = set()
    parse_errors: list[str] = []
    mode: str | None = None  # "flow" | "block"
    saw_tools_key = False
    tools_key_lineno = 0
    current_block_tools = 0
    current_flow_lines: set[int] = set()

    def _check_non_empty() -> None:
        if current_block_tools == 0:
            parse_errors.append(
                f"{tools_key_lineno}: agent frontmatter 'tools' must be a non-empty list"
            )

    for idx, raw_line in enumerate(fm_lines):
        lineno = idx + 2
        cleaned = _strip_yaml_inline_comment(raw_line)
        stripped = cleaned.strip()
        if not stripped:
            if mode == "flow":
                current_flow_lines.add(lineno)
            elif mode == "block":
                tools_line_numbers.add(lineno)
            continue

        if mode == "flow":
            current_flow_lines.add(lineno)
            closing = stripped.endswith("]")
            chunk = stripped[:-1] if closing else stripped
            for piece in chunk.split(","):
                item = _strip_yaml_quotes(piece.strip())
                if item:
                    tools_with_lines.append((lineno, item))
                    current_block_tools += 1
            if closing:
                tools_line_numbers.update(current_flow_lines)
                current_flow_lines.clear()
                mode = None
                _check_non_empty()
            continue

        if mode == "block":
            if stripped == "-" or stripped.startswith("- "):
                tools_line_numbers.add(lineno)
                item = _strip_yaml_quotes(stripped[1:])
                if item:
                    tools_with_lines.append((lineno, item))
                    current_block_tools += 1
                continue
            mode = None
            _check_non_empty()

        if ":" in cleaned and not cleaned[0].isspace():
            key, val = cleaned.split(":", 1)
            if key.strip() == "tools":
                if saw_tools_key:
                    parse_errors.append(
                        f"{lineno}: duplicate tools: key in frontmatter"
                    )
                saw_tools_key = True
                tools_key_lineno = lineno
                current_block_tools = 0
                val_s = val.strip()
                if val_s.startswith("["):
                    if val_s.endswith("]"):
                        tools_line_numbers.add(lineno)
                        inner = val_s[1:-1].strip()
                        for piece in inner.split(","):
                            item = _strip_yaml_quotes(piece.strip())
                            if item:
                                tools_with_lines.append((lineno, item))
                                current_block_tools += 1
                        _check_non_empty()
                    else:
                        current_flow_lines = {lineno}
                        inner = val_s[1:].strip()
                        for piece in inner.split(","):
                            item = _strip_yaml_quotes(piece.strip())
                            if item:
                                tools_with_lines.append((lineno, item))
                                current_block_tools += 1
                        mode = "flow"
                elif not val_s:
                    tools_line_numbers.add(lineno)
                    mode = "block"
                else:
                    parse_errors.append(
                        f"{lineno}: agent frontmatter 'tools' must be a list"
                    )

    if mode == "flow":
        tools_line_numbers.update(current_flow_lines)
        parse_errors.append(
            f"{tools_key_lineno}: unclosed flow list for agent frontmatter 'tools'"
        )
    elif mode == "block":
        _check_non_empty()

    parse_err = "; ".join(parse_errors) if parse_errors else None
    return tools_with_lines, tools_line_numbers, parse_err


def _is_allowed_browser_sandbox_read_file(line: str) -> bool:
    if _DISALLOWED_READ_FILE_CONTEXT_RE.search(line):
        return False
    has_ref_anchor = bool(_BROWSER_SANDBOX_REFERENCES_RE.search(line)) or (
        "browser_sandbox" in line
        and bool(_BROWSER_SUBAGENT_RE.search(line))
        and bool(_REFERENCE_STAGING_RE.search(line))
    )
    if not has_ref_anchor:
        return False
    if _READ_FILE_RE.search(line):
        clauses = re.split(r"[,;.]\s+|\b(?:and|or|then)\b", line)
        if not all(
            "browser_sandbox" in clause
            for clause in clauses
            if _READ_FILE_RE.search(clause)
        ):
            return False
    return True


def _iter_layer2_markdown_docs(
    repo_root: Path,
    target_ref: str | None,
    *,
    object_reader: _GitBatchObjectReader | None = None,
) -> list[tuple[str, str]]:
    docs: list[tuple[str, str]] = []
    if target_ref is None:
        readme_path = repo_root / "README.md"
        if readme_path.is_file():
            docs.append(("README.md", readme_path.read_text(encoding="utf-8")))
        for top_dir in ("rules", "agents", "docs", "skills"):
            for rel_posix in _walk_markdown_rel_paths(
                repo_root, top_dir, layer2_only=True
            ):
                docs.append(
                    (rel_posix, (repo_root / rel_posix).read_text(encoding="utf-8"))
                )
        return docs

    proc = _run_git(
        repo_root,
        [
            "-c",
            "core.quotePath=false",
            "ls-tree",
            "-r",
            "-z",
            "--name-only",
            target_ref,
            "--",
            "README.md",
            "rules",
            "agents",
            "docs",
            "skills",
        ],
        check=True,
    )
    rel_paths = [
        rel_posix
        for rel_posix in sorted(p for p in proc.stdout.split("\x00") if p)
        if rel_posix.endswith(".md")
        and not _is_excluded_doc(Path(rel_posix))
        and not (rel_posix.startswith("skills/") and not is_exempt_skill_path(rel_posix))
    ]
    if not rel_paths:
        return docs
    with _use_object_reader(repo_root, object_reader) as active_reader:
        for rel_posix in rel_paths:
            blob = active_reader.read_blob(target_ref, rel_posix)
            if blob is None:
                raise RuntimeError(
                    f"Unable to read markdown blob {target_ref}:{_display_path(rel_posix)}"
                )
            docs.append((rel_posix, blob.decode("utf-8")))
    return docs


def check_antigravity_tool_allowlist(
    *,
    repo_root: Path,
    target_ref: str | None = None,
    object_reader: _GitBatchObjectReader | None = None,
) -> CheckResult:
    """Check 4: Enforce live Antigravity tool allowlist across Layer-2 docs and agents."""
    try:
        docs = _iter_layer2_markdown_docs(
            repo_root, target_ref, object_reader=object_reader
        )
    except RuntimeError as exc:
        return CheckResult(
            name="antigravity_tool_allowlist",
            status=CheckStatus.FAIL,
            summary=str(exc),
            violations=[str(exc)],
        )
    violations: list[str] = []

    for rel_posix, content in docs:
        display_rel = _display_path(rel_posix)
        tools_line_numbers: set[int] = set()
        if rel_posix.startswith("agents/"):
            tools_with_lines, tools_line_numbers, parse_err = _extract_agent_tools(
                content
            )
            if parse_err is not None:
                violations.append(f"{display_rel}:{parse_err}")
            for lineno, tool_name in tools_with_lines:
                if tool_name not in ANTIGRAVITY_TOOL_ALLOWLIST:
                    violations.append(
                        f"{display_rel}:{lineno}: agent frontmatter tool {tool_name!r} "
                        f"is not in ANTIGRAVITY_TOOL_ALLOWLIST"
                    )

        if not any(tok in content for tok in _ANTIGRAVITY_TOOL_PREFILTER_TOKENS):
            continue
        for lineno, line in enumerate(content.splitlines(), 1):
            if lineno in tools_line_numbers:
                continue
            if not any(tok in line for tok in _ANTIGRAVITY_TOOL_PREFILTER_TOKENS):
                continue
            for pattern_name, pattern in BANNED_ANTIGRAVITY_TOOL_PATTERNS:
                match = pattern.search(line)
                if not match:
                    continue
                if (
                    pattern_name == "legacy_read_file_tool"
                    and _is_allowed_browser_sandbox_read_file(line)
                ):
                    continue
                violations.append(
                    f"{display_rel}:{lineno}: disallowed {pattern_name} ({match.group(0)!r})"
                )
                break

    if violations:
        return CheckResult(
            name="antigravity_tool_allowlist",
            status=CheckStatus.FAIL,
            summary=f"{len(violations)} Antigravity tool allowlist violation(s)",
            violations=violations,
        )

    return CheckResult(
        name="antigravity_tool_allowlist",
        status=CheckStatus.PASS,
        summary=(
            f"Verified {len(docs)} Layer-2 markdown files against "
            f"{len(ANTIGRAVITY_TOOL_ALLOWLIST)} allowlisted Antigravity tools"
        ),
    )


_LAYER3_OVERLAY_LEAK_RE = re.compile(
    r"GEMINI\.md"
    r"|Rule 1 and Rule 3"
    r"|Preset 2 operator overlays"
    r'|respawn\b[^\n]*\bModel:\s*"inherit"'
)
_STALE_MODEL_FIELD_OMIT_RE = re.compile(
    r"omits the subagent\s+`?model`?\s+field"
)
_STALE_GEMINI4_PANEL_TRANS_RE = re.compile(
    r"translating Gemini 4 effort-suffixed entries to[^\n]*\binherit\b"
)
_MODEL_OVERLAY_PREFILTER_TOKENS: tuple[str, ...] = (
    "GEMINI.md",
    "Rule 1 and Rule 3",
    "Preset 2 operator overlays",
    "respawn",
    "omits the subagent",
    "translating Gemini 4 effort-suffixed entries to",
)
_PRESET_HEADER_RE = re.compile(r"^\*\*Preset (\d+)\b[^\n]*\*\*")
_NEXT_SECTION_OR_PRESET_RE = re.compile(r"^(?:\*\*Preset \d+\b|#{1,6}\s)")


def _extract_preset_block(skill_text: str, preset_num: int) -> str | None:
    target_num = str(preset_num)
    lines = skill_text.splitlines()
    for idx, line in enumerate(lines):
        match = _PRESET_HEADER_RE.match(line.strip())
        if not match or match.group(1) != target_num:
            continue
        in_fence = False
        collected: list[str] = []
        for inner in lines[idx + 1 :]:
            stripped = inner.strip()
            if not in_fence:
                if _NEXT_SECTION_OR_PRESET_RE.match(stripped):
                    return None
                if stripped.startswith("```"):
                    in_fence = True
                    continue
            else:
                if stripped.startswith("```"):
                    return "\n".join(collected) + ("\n" if collected else "")
                collected.append(inner)
        return None
    return None


def _validate_loaded_setup_runtime(module: Any, source_label: str) -> Any:
    missing_attrs = [
        attr
        for attr in ("parse_model_config", "MODEL_PRESETS", "KNOWN_MODEL_ROLES")
        if not hasattr(module, attr)
    ]
    if missing_attrs:
        raise RuntimeError(
            f"setup_runtime at {source_label} is missing required symbol(s): "
            f"{', '.join(missing_attrs)}"
        )
    return module


def _exec_fresh_setup_runtime(sr_path: Path, source_label: str) -> Any:
    mod_name = f"_purity_setup_runtime_{next(_SETUP_RUNTIME_LOAD_SEQ)}"
    importlib.invalidate_caches()
    spec = importlib.util.spec_from_file_location(mod_name, sr_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load setup_runtime from {source_label}")
    module = importlib.util.module_from_spec(spec)
    prev_dont_write_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise RuntimeError(
            f"Unable to load setup_runtime from {source_label}: {exc}"
        ) from exc
    finally:
        sys.dont_write_bytecode = prev_dont_write_bytecode
    return _validate_loaded_setup_runtime(module, source_label)


def _load_setup_runtime(
    repo_root: Path,
    target_ref: str | None = None,
    *,
    object_reader: _GitBatchObjectReader | None = None,
) -> Any:
    sr_rel = "skills/setup-agystack/scripts/setup_runtime.py"
    if target_ref is not None:
        sr_bytes = _read_target_bytes(
            repo_root, sr_rel, target_ref, object_reader=object_reader
        )
        if sr_bytes is None:
            raise RuntimeError(
                f"Missing {sr_rel} at --target-ref {target_ref!r}"
            )
        source_label = f"{target_ref}:{sr_rel}"
        with tempfile.TemporaryDirectory(prefix="purity-setup-runtime-") as tmp_dir:
            tmp_root = Path(tmp_dir)
            sr_path = tmp_root / sr_rel
            sr_path.parent.mkdir(parents=True, exist_ok=True)
            sr_path.write_bytes(sr_bytes)
            for aux_rel in (
                "skills/cloud-swarm/scripts/worker/partner_engine.py",
                "skills/cloud-swarm/scripts/worker/execution.py",
            ):
                aux_bytes = _read_target_bytes(
                    repo_root, aux_rel, target_ref, object_reader=object_reader
                )
                if aux_bytes is not None:
                    aux_path = tmp_root / aux_rel
                    aux_path.parent.mkdir(parents=True, exist_ok=True)
                    aux_path.write_bytes(aux_bytes)
            return _exec_fresh_setup_runtime(sr_path, source_label)

    candidate = repo_root / sr_rel
    if not candidate.is_file():
        raise RuntimeError(f"Missing {sr_rel} at {candidate}")
    resolved = candidate.resolve()
    return _exec_fresh_setup_runtime(resolved, str(resolved))


def _validate_models_block(
    setup_runtime_mod: Any,
    raw_bytes: bytes,
    *,
    label: str,
    preset_name: str,
    remediation: str,
) -> list[str]:
    violations: list[str] = []
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"{label}: invalid UTF-8 ({exc}); regenerate with: {remediation}"]

    seen_keys: set[str] = set()
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        role_key = stripped.split(":", 1)[0].strip()
        if role_key in seen_keys:
            violations.append(
                f"{label}:{lineno}: duplicate role {role_key!r}; regenerate with: {remediation}"
            )
        seen_keys.add(role_key)

    with tempfile.TemporaryDirectory(prefix="purity-models-") as tmp_dir:
        cfg_path = Path(tmp_dir) / "agystack-models.md"
        cfg_path.write_bytes(raw_bytes)
        parsed = setup_runtime_mod.parse_model_config(config_path=str(cfg_path))
    if not parsed.get("ok") or parsed.get("invalid_entries"):
        detail = (
            parsed.get("error")
            or "; ".join(parsed.get("invalid_entries") or [])
            or "invalid config"
        )
        violations.append(f"{label}: {detail} (regenerate with: {remediation})")
        return violations

    expected_preset = setup_runtime_mod.MODEL_PRESETS.get(preset_name)
    if expected_preset is None:
        violations.append(
            f"{label}: setup_runtime.MODEL_PRESETS missing preset {preset_name!r}"
        )
        return violations
    roles = parsed.get("roles", {})
    for role in setup_runtime_mod.KNOWN_MODEL_ROLES:
        expected = expected_preset[role]
        actual = roles.get(role)
        if actual != expected:
            violations.append(
                f"{label}: role {role!r} is {actual!r}, expected {expected!r} "
                f"(regenerate with: {remediation})"
            )

    unexpected = sorted(seen_keys - set(setup_runtime_mod.KNOWN_MODEL_ROLES))
    if unexpected:
        violations.append(
            f"{label}: unexpected non-canonical role key(s) {unexpected!r} "
            f"(regenerate with: {remediation})"
        )
    return violations


_TOOLS_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_TOOLS_ALLOWED_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {"example.com", "example.test", "example.org", "users.noreply.github.com", "antigravity.google"}
)
_TOOLS_LOCAL_USER_PATH_RE = re.compile(
    r"(?:/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+|[A-Za-z]:[/\\]Users[/\\][A-Za-z0-9._-]+)"
)


def _scan_text_file(rel: str, raw_bytes: bytes) -> list[str]:
    violations: list[str] = []
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return violations
    display_rel = _display_path(rel)
    area = ".github/workflows/" if rel.startswith(".github/workflows/") else "tools/"
    for lineno, line in enumerate(text.splitlines(), 1):
        for match in _TOOLS_EMAIL_RE.finditer(line):
            domain = match.group(1).lower()
            if domain not in _TOOLS_ALLOWED_EMAIL_DOMAINS:
                violations.append(
                    f"{display_rel}:{lineno}: personal/non-synthetic email domain {domain!r} in {area}"
                )
        path_match = _TOOLS_LOCAL_USER_PATH_RE.search(line)
        if path_match:
            violations.append(
                f"{display_rel}:{lineno}: machine-local user path {path_match.group(0)!r} in {area}"
            )
    return violations


def _scan_tools_public_safety(
    repo_root: Path,
    target_ref: str | None,
    *,
    object_reader: _GitBatchObjectReader | None = None,
) -> list[str]:
    violations: list[str] = []
    files: list[tuple[str, bytes]] = []
    allowed_suffixes = (".py", ".sh", ".md", ".json", ".pem", ".yml", ".yaml", ".txt")
    scan_roots = ("tools", ".github/workflows")

    if target_ref is None:
        for scan_rel in scan_roots:
            scan_dir = repo_root / scan_rel
            if (
                _has_symlink_component(repo_root, scan_rel)
                or not scan_dir.is_dir()
                or is_link_or_junction(scan_dir)
            ):
                continue
            for dirpath, dirnames, filenames in os.walk(scan_dir, followlinks=False):
                cur = Path(dirpath)
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if d not in {"__pycache__", ".pytest_cache", "node_modules"}
                    and not is_link_or_junction(cur / d)
                )
                for fname in sorted(filenames):
                    if not fname.endswith(allowed_suffixes):
                        continue
                    fp = cur / fname
                    if is_link_or_junction(fp) or not fp.is_file():
                        continue
                    rel = fp.relative_to(repo_root).as_posix()
                    files.append((rel, fp.read_bytes()))
    else:
        proc = _run_git(
            repo_root,
            [
                "-c",
                "core.quotePath=false",
                "ls-tree",
                "-r",
                "-z",
                "--name-only",
                target_ref,
                "--",
                *scan_roots,
            ],
            check=False,
        )
        if proc.returncode != 0:
            return violations
        rel_paths = [
            p
            for p in sorted(proc.stdout.split("\x00"))
            if p and p.endswith(allowed_suffixes) and "__pycache__" not in p.split("/")
        ]
        with _use_object_reader(repo_root, object_reader) as active_reader:
            for rel in rel_paths:
                blob = active_reader.read_blob(target_ref, rel)
                if blob is not None:
                    files.append((rel, blob))

    for rel, raw_bytes in files:
        violations.extend(_scan_text_file(rel, raw_bytes))
    return violations


def check_model_and_overlay_purity(
    *,
    repo_root: Path,
    target_ref: str | None = None,
    object_reader: _GitBatchObjectReader | None = None,
) -> CheckResult:
    if target_ref is not None:
        probe = _run_git(
            repo_root,
            ["rev-parse", "--verify", f"{target_ref}^{{commit}}"],
            check=False,
        )
        if probe.returncode != 0:
            detail = _display_path(
                probe.stderr.strip() or probe.stdout.strip() or f"exit {probe.returncode}"
            )
            msg = f"Invalid --target-ref {_display_path(target_ref)!r}: {detail}"
            return CheckResult(
                name="model_and_overlay_purity",
                status=CheckStatus.FAIL,
                summary=msg,
                violations=[msg],
            )

    reader_ctx: contextlib.AbstractContextManager[_GitBatchObjectReader | None] = (
        _use_object_reader(repo_root, object_reader)
        if target_ref is not None
        else contextlib.nullcontext(None)
    )
    with reader_ctx as active_reader:
        try:
            setup_runtime_mod = _load_setup_runtime(
                repo_root, target_ref=target_ref, object_reader=active_reader
            )
            docs = _iter_layer2_markdown_docs(
                repo_root, target_ref, object_reader=active_reader
            )
        except RuntimeError as exc:
            return CheckResult(
                name="model_and_overlay_purity",
                status=CheckStatus.FAIL,
                summary=str(exc),
                violations=[str(exc)],
            )

        models_bytes = _read_target_bytes(
            repo_root, "agystack-models.md", target_ref, object_reader=active_reader
        )
        setup_skill_bytes = _read_target_bytes(
            repo_root,
            "skills/setup-agystack/SKILL.md",
            target_ref,
            object_reader=active_reader,
        )

    violations: list[str] = []

    universal_cmd = "python3 skills/setup-agystack/scripts/setup_runtime.py --preset universal"
    cascaded_cmd = "python3 skills/setup-agystack/scripts/setup_runtime.py --preset cascaded"

    if models_bytes is None:
        violations.append(
            f"Missing agystack-models.md; regenerate with: {universal_cmd}"
        )
    else:
        violations.extend(
            _validate_models_block(
                setup_runtime_mod,
                models_bytes,
                label="agystack-models.md",
                preset_name="universal",
                remediation=universal_cmd,
            )
        )

    if setup_skill_bytes is None:
        violations.append("Missing skills/setup-agystack/SKILL.md")
    else:
        try:
            setup_skill_text = setup_skill_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            violations.append(f"skills/setup-agystack/SKILL.md: invalid UTF-8 ({exc})")
        else:
            for preset_num, preset_name, cmd in (
                (1, "universal", universal_cmd),
                (2, "cascaded", cascaded_cmd),
            ):
                block = _extract_preset_block(setup_skill_text, preset_num)
                if block is None:
                    violations.append(
                        f"skills/setup-agystack/SKILL.md: missing Preset {preset_num} "
                        f"fenced code block (sync with: {cmd})"
                    )
                else:
                    violations.extend(
                        _validate_models_block(
                            setup_runtime_mod,
                            block.encode("utf-8"),
                            label=f"skills/setup-agystack/SKILL.md (Preset {preset_num})",
                            preset_name=preset_name,
                            remediation=cmd,
                        )
                    )

    for rel_posix, content in docs:
        if not any(tok in content for tok in _MODEL_OVERLAY_PREFILTER_TOKENS):
            continue
        display_rel = _display_path(rel_posix)
        for lineno, line in enumerate(content.splitlines(), 1):
            if not any(tok in line for tok in _MODEL_OVERLAY_PREFILTER_TOKENS):
                continue
            leak_match = _LAYER3_OVERLAY_LEAK_RE.search(line)
            if leak_match:
                violations.append(
                    f"{display_rel}:{lineno}: personal Layer-3 overlay leakage ({leak_match.group(0)!r}); "
                    "keep personal operator overlays in Layer-3 ~/.gemini/skills/<handle>-mode/SKILL.md "
                    "or agystack-models.md and use N-1 / partial-result dropout rules in Layer 2"
                )
            omit_match = _STALE_MODEL_FIELD_OMIT_RE.search(line)
            if omit_match:
                violations.append(
                    f"{display_rel}:{lineno}: stale model-field omission claim ({omit_match.group(0)!r}); "
                    'document Model: "inherit" via setup_runtime.normalize_model_for_surface'
                )
            panel_match = _STALE_GEMINI4_PANEL_TRANS_RE.search(line)
            if panel_match:
                violations.append(
                    f"{display_rel}:{lineno}: stale Gemini-4 panel translation claim ({panel_match.group(0)!r}); "
                    'delegate to setup_runtime.py --resolve-models (["pro", "pro", "flash"])'
                )

    violations.extend(
        _scan_tools_public_safety(
            repo_root, target_ref, object_reader=object_reader
        )
    )

    if violations:
        return CheckResult(
            name="model_and_overlay_purity",
            status=CheckStatus.FAIL,
            summary=f"{len(violations)} model and overlay purity violation(s)",
            violations=violations,
        )

    return CheckResult(
        name="model_and_overlay_purity",
        status=CheckStatus.PASS,
        summary=(
            f"Verified agystack-models.md, setup-agystack presets, and {len(docs)} "
            "Layer-2 markdown files for overlay leaks and stale model claims"
        ),
    )


def run_purity_checks(
    *,
    repo_root: Path,
    manifest_path: Path | None = None,
    hashes_path: Path | None = None,
    pstack_dir: Path | None = None,
    base_ref: str | None = None,
    target_ref: str | None = None,
    fail_on_skip: bool = False,
) -> PurityReport:
    resolved_manifest = manifest_path or (repo_root / ".agystack-sync" / "manifest.json")
    resolved_hashes = hashes_path or (
        repo_root / ".agystack-sync" / "pstack_base_hashes.json"
    )
    try:
        manifest = _load_json_dict(resolved_manifest, "sync manifest")
    except ValueError as exc:
        return PurityReport(
            checks=[
                CheckResult(
                    name="manifest_load",
                    status=CheckStatus.FAIL,
                    summary=str(exc),
                    violations=[str(exc)],
                )
            ],
            fail_on_skip=fail_on_skip,
        )

    with _GitBatchObjectReader(repo_root) as object_reader:
        checks = [
            check_pstack_base_parity(
                repo_root=repo_root,
                manifest=manifest,
                hashes_path=resolved_hashes,
                pstack_dir=pstack_dir,
                target_ref=target_ref,
                object_reader=object_reader,
            ),
            check_fork_pollution(
                repo_root=repo_root,
                manifest=manifest,
                base_ref=base_ref,
                target_ref=target_ref,
                object_reader=object_reader,
            ),
            check_cursor_leakage(
                repo_root=repo_root,
                target_ref=target_ref,
                object_reader=object_reader,
            ),
            check_antigravity_tool_allowlist(
                repo_root=repo_root,
                target_ref=target_ref,
                object_reader=object_reader,
            ),
            check_model_and_overlay_purity(
                repo_root=repo_root,
                target_ref=target_ref,
                object_reader=object_reader,
            ),
        ]
    return PurityReport(checks=checks, fail_on_skip=fail_on_skip)


def _resolve_repo_root(repo_arg: str | None) -> Path:
    if repo_arg:
        return Path(repo_arg).resolve()
    cwd = Path.cwd().resolve()
    if (cwd / ".agystack-sync" / "manifest.json").is_file():
        return cwd
    return Path(__file__).resolve().parent.parent


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify upstream pstack base purity and agystack ACL isolation."
    )
    parser.add_argument("--repo", default=None, help="Path to agystack repository root.")
    parser.add_argument(
        "--manifest", default=None, help="Path to .agystack-sync/manifest.json."
    )
    parser.add_argument(
        "--hashes", default=None, help="Path to .agystack-sync/pstack_base_hashes.json."
    )
    parser.add_argument(
        "--pstack-dir",
        default=None,
        help="Optional local upstream pstack checkout for live byte-parity cross-check.",
    )
    parser.add_argument(
        "--base-ref",
        default=None,
        help="Override manifest agystack_sha for Check 2 git history audit.",
    )
    parser.add_argument(
        "--target-ref",
        default=None,
        help="Optional git ref/SHA to audit instead of the working tree.",
    )
    parser.add_argument(
        "--fail-on-skip",
        action="store_true",
        help="Exit non-zero if any purity check is skipped (e.g., unavailable git history).",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    repo_root = _resolve_repo_root(args.repo)

    report = run_purity_checks(
        repo_root=repo_root,
        manifest_path=Path(args.manifest).resolve() if args.manifest else None,
        hashes_path=Path(args.hashes).resolve() if args.hashes else None,
        pstack_dir=Path(args.pstack_dir).resolve() if args.pstack_dir else None,
        base_ref=args.base_ref,
        target_ref=args.target_ref,
        fail_on_skip=args.fail_on_skip,
    )

    if args.json_output:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        for check in report.checks:
            tag = check.status.value.upper()
            print(f"[{tag}] {check.name}: {check.summary}")
            for violation in check.violations:
                print(f"  - {violation}", file=sys.stderr)

    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
