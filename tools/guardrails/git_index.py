#!/usr/bin/env python3
"""Read-only staged git index snapshot with lazy batched blob reader."""

from __future__ import annotations

import contextlib
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import BinaryIO, IO

_HEX_OID_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
_GIT_OBJECT_TYPES = frozenset({"blob", "tree", "commit", "tag"})


def _normalize_rel_posix(raw_path: str) -> str:
    cleaned = raw_path.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/") if cleaned != "/" else cleaned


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


@dataclass(frozen=True)
class IndexEntry:
    mode: str
    oid: str
    stage: int
    path: str


@dataclass
class StagedIndexSnapshot:
    repo_root: Path
    entries: dict[str, IndexEntry]
    symlinks: frozenset[str]
    changed_paths: frozenset[str]
    all_diff_paths: frozenset[str]
    unmerged_paths: frozenset[str] = field(default_factory=frozenset)
    _git_bin: str = field(default="git", repr=False)
    _proc: subprocess.Popen[bytes] | None = field(default=None, init=False, repr=False)
    _stderr_file: IO[bytes] | None = field(default=None, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    _blob_cache: dict[str, bytes] = field(default_factory=dict, init=False, repr=False)

    @classmethod
    def from_repo(cls, repo_root: Path) -> StagedIndexSnapshot:
        resolved_root = repo_root.resolve()
        git_bin = shutil.which("git") or "git"

        ls_proc = subprocess.run(
            [git_bin, "-C", str(resolved_root), "-c", "core.quotePath=false", "ls-files", "-s", "-z"],
            capture_output=True,
            check=False,
        )
        if ls_proc.returncode != 0:
            detail = ls_proc.stderr.decode("utf-8", errors="replace").strip() or ls_proc.stdout.decode(
                "utf-8", errors="replace"
            ).strip()
            raise RuntimeError(f"git ls-files -s -z failed in {resolved_root}: {detail}")

        entries: dict[str, IndexEntry] = {}
        symlinks: set[str] = set()
        unmerged: set[str] = set()
        for raw_rec in ls_proc.stdout.split(b"\x00"):
            if not raw_rec:
                continue
            meta_bytes, sep, path_bytes = raw_rec.partition(b"\t")
            if not sep:
                raise RuntimeError(f"Malformed git ls-files -s -z record: {raw_rec!r}")
            parts = meta_bytes.decode("ascii").split(" ")
            if len(parts) != 3:
                raise RuntimeError(f"Malformed git ls-files -s -z metadata: {meta_bytes!r}")
            mode, oid, stage_raw = parts
            stage = int(stage_raw)
            rel_posix = path_bytes.decode("utf-8", errors="surrogateescape")
            if stage != 0:
                unmerged.add(rel_posix)
                if rel_posix not in entries:
                    entries[rel_posix] = IndexEntry(mode=mode, oid=oid, stage=stage, path=rel_posix)
            else:
                entries[rel_posix] = IndexEntry(mode=mode, oid=oid, stage=stage, path=rel_posix)
            if mode == "120000":
                symlinks.add(rel_posix)

        head_probe = subprocess.run(
            [git_bin, "-C", str(resolved_root), "rev-parse", "--verify", "HEAD^{commit}"],
            capture_output=True,
            check=False,
        )
        if head_probe.returncode != 0:
            changed_paths = frozenset(entries.keys())
            all_diff_paths = frozenset(entries.keys())
        else:
            diff_proc = subprocess.run(
                [
                    git_bin,
                    "-C",
                    str(resolved_root),
                    "-c",
                    "core.quotePath=false",
                    "diff",
                    "--cached",
                    "--name-status",
                    "-z",
                    "HEAD",
                ],
                capture_output=True,
                check=False,
            )
            if diff_proc.returncode != 0:
                detail = diff_proc.stderr.decode("utf-8", errors="replace").strip() or diff_proc.stdout.decode(
                    "utf-8", errors="replace"
                ).strip()
                raise RuntimeError(f"git diff --cached --name-status -z HEAD failed: {detail}")
            tokens = diff_proc.stdout.split(b"\x00")
            if tokens and tokens[-1] == b"":
                tokens = tokens[:-1]
            changed: set[str] = set()
            all_diff: set[str] = set()
            idx = 0
            while idx < len(tokens):
                status = tokens[idx].decode("utf-8", errors="surrogateescape")
                idx += 1
                if not status:
                    continue
                if status.startswith(("R", "C")):
                    if idx + 1 >= len(tokens):
                        raise RuntimeError("Truncated rename/copy record in git diff --cached --name-status -z")
                    old_path = tokens[idx].decode("utf-8", errors="surrogateescape")
                    new_path = tokens[idx + 1].decode("utf-8", errors="surrogateescape")
                    idx += 2
                    all_diff.add(old_path)
                    all_diff.add(new_path)
                    if new_path in entries:
                        changed.add(new_path)
                else:
                    if idx >= len(tokens):
                        raise RuntimeError("Truncated path record in git diff --cached --name-status -z")
                    path = tokens[idx].decode("utf-8", errors="surrogateescape")
                    idx += 1
                    all_diff.add(path)
                    if not status.startswith("D") and path in entries:
                        changed.add(path)
            changed_paths = frozenset(changed)
            all_diff_paths = frozenset(all_diff)

        return cls(
            repo_root=resolved_root,
            entries=entries,
            symlinks=frozenset(symlinks),
            changed_paths=changed_paths,
            all_diff_paths=all_diff_paths,
            unmerged_paths=frozenset(unmerged),
            _git_bin=git_bin,
        )

    def __enter__(self) -> StagedIndexSnapshot:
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
            raise RuntimeError("StagedIndexSnapshot is closed")
        if self._proc is None:
            stderr_file = tempfile.TemporaryFile()
            try:
                self._proc = subprocess.Popen(
                    [self._git_bin, "-C", str(self.repo_root), "cat-file", "--batch"],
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

    def has_path(self, rel_posix: str) -> bool:
        return _normalize_rel_posix(rel_posix) in self.entries

    def has_prefix(self, rel_prefix: str) -> bool:
        norm = _normalize_rel_posix(rel_prefix)
        if not norm:
            return bool(self.entries)
        slash_prefix = f"{norm}/"
        return any(path == norm or path.startswith(slash_prefix) for path in self.entries)

    def is_staged_symlink(self, rel_posix: str) -> bool:
        norm = _normalize_rel_posix(rel_posix)
        if not norm or not self.symlinks:
            return False
        if norm in self.symlinks:
            return True
        idx = norm.find("/")
        while idx != -1:
            if norm[:idx] in self.symlinks:
                return True
            idx = norm.find("/", idx + 1)
        return False

    def is_symlink(self, rel_posix: str) -> bool:
        return self.is_staged_symlink(rel_posix)

    def read_blob(self, rel_posix: str) -> bytes | None:
        norm = _normalize_rel_posix(rel_posix)
        entry = self.entries.get(norm)
        if entry is None or self.is_staged_symlink(norm):
            return None
        cached = self._blob_cache.get(entry.oid)
        if cached is not None:
            return cached

        proc = self._ensure_started()
        assert proc.stdin is not None and proc.stdout is not None
        io_err: OSError | None = None
        spec_bytes = entry.oid.encode("ascii")
        try:
            proc.stdin.write(spec_bytes + b"\n")
            proc.stdin.flush()
            header_bytes = proc.stdout.readline()
        except OSError as exc:
            io_err = exc
            header_bytes = b""

        if not header_bytes:
            stderr_text = self._shutdown_proc(proc, terminate_first=True, read_stderr=True)
            detail = stderr_text or (str(io_err) if io_err is not None else f"exit {proc.returncode}")
            raise RuntimeError(f"git cat-file --batch failed: {detail}") from io_err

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
            raise RuntimeError(f"Unexpected git cat-file --batch record delimiter: {delimiter!r}")
        if obj_type != "blob":
            return None
        self._blob_cache[entry.oid] = payload
        return payload

    def iter_paths(
        self,
        *,
        prefixes: Sequence[str] = (),
        suffixes: Sequence[str] = (),
        changed_only: bool = False,
    ) -> list[str]:
        pool: Iterable[str] = self.changed_paths if changed_only else self.entries.keys()
        raw_prefixes = tuple(_normalize_rel_posix(p) for p in prefixes if _normalize_rel_posix(p))
        slash_prefixes = tuple(f"{p}/" for p in raw_prefixes)
        norm_suffixes = tuple(suffixes)
        matched: list[str] = []
        for path in pool:
            if raw_prefixes and not (path in raw_prefixes or path.startswith(slash_prefixes)):
                continue
            if norm_suffixes and not path.endswith(norm_suffixes):
                continue
            matched.append(path)
        matched.sort()
        return matched
