#!/usr/bin/env python3

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO, IO

from _git_sync_common import run_git
from tools.guardrails.git_index import StagedIndexSnapshot

AGYSTACK_ONLY_SKILLS = frozenset(
    {"agystack", "agystack-help", "cloud-swarm", "setup-agystack"}
)
EXEMPT_SKILL_FILES = frozenset(
    {"skills/poteto-mode/references/antigravity-tools.md"}
)
EXEMPT_SKILL_PREFIXES = (
    "skills/poteto-mode/scripts/watch-pr/",
    "skills/poteto-mode/scripts/hooks/",
)
_LAYER2_SKILL_TOP_DIRS = AGYSTACK_ONLY_SKILLS | frozenset(
    p.split("/")[1]
    for p in (*EXEMPT_SKILL_FILES, *EXEMPT_SKILL_PREFIXES)
    if p.startswith("skills/")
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



_HEX_OID_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
_GIT_OBJECT_TYPES = frozenset({"blob", "tree", "commit", "tag"})




def _run_git(
    repo: Path, args: Sequence[str], *, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return run_git(
        repo,
        args,
        check=check,
        encoding="utf-8",
        errors="surrogateescape",
        format_display=True,
    )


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
    staged_index: StagedIndexSnapshot | None = None,
) -> bytes | None:
    if staged_index is not None:
        return staged_index.read_blob(rel_posix)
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


def _load_json_dict_from_staged(
    staged_index: StagedIndexSnapshot, rel_posix: str, label: str
) -> dict[str, Any]:
    if staged_index.is_staged_symlink(rel_posix):
        raise ValueError(f"Symlinked {label} not allowed: {rel_posix}")
    raw = staged_index.read_blob(rel_posix)
    if raw is None:
        raise ValueError(f"Missing {label}: {rel_posix}")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON in {label} ({rel_posix}): {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{label} root must be a JSON object: {rel_posix}")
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


def _discover_principle_files(
    repo_root: Path,
    target_ref: str | None,
    *,
    staged_index: StagedIndexSnapshot | None = None,
) -> list[str]:
    if staged_index is not None:
        return sorted(
            rel_posix
            for rel_posix in staged_index.entries
            if re.fullmatch(r"skills/principle-[^/]+/SKILL\.md", rel_posix)
        )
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
