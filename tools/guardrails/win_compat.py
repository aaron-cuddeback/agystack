#!/usr/bin/env python3
"""Cross-platform stdlib helpers for atomic file ops, links/junctions, and locking."""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO, Any

IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def _is_windows() -> bool:
    return os.name == "nt" or sys.platform == "win32"


def is_junction(path: str | os.PathLike[str]) -> bool:
    target = Path(path)
    is_junc = getattr(os.path, "isjunction", None)
    if callable(is_junc):
        try:
            return bool(is_junc(target))
        except (OSError, ValueError):
            return False
    checker = getattr(target, "is_junction", None)
    if callable(checker):
        try:
            return bool(checker())
        except (OSError, ValueError):
            return False
    try:
        st = os.lstat(target)
    except (OSError, ValueError):
        return False
    return bool(getattr(st, "st_reparse_tag", 0) == IO_REPARSE_TAG_MOUNT_POINT)


def is_link_or_junction(path: str | os.PathLike[str]) -> bool:
    target = Path(path)
    try:
        return target.is_symlink() or is_junction(target)
    except (OSError, ValueError):
        return False


def has_symlink_or_junction_component(root: str | os.PathLike[str], rel_posix: str) -> bool:
    cur = Path(root)
    for part in Path(rel_posix).parts:
        cur = cur / part
        if is_link_or_junction(cur):
            return True
    return False


def atomic_replace(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    max_attempts: int = 10,
    base_delay: float = 0.005,
) -> None:
    src_path = Path(src)
    dst_path = Path(dst)
    attempts = max(1, max_attempts) if _is_windows() else 1
    for attempt in range(attempts):
        try:
            os.replace(src_path, dst_path)
            return
        except PermissionError:
            is_ro = False
            if dst_path.exists():
                try:
                    is_ro = not os.access(dst_path, os.W_OK)
                except OSError:
                    is_ro = False
            if not _is_windows() or attempt >= attempts - 1 or is_ro:
                raise
            time.sleep(base_delay * (attempt + 1))


def atomic_write_bytes(target: str | os.PathLike[str], payload: bytes) -> None:
    dst = Path(target)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dst.parent,
            prefix=f".{dst.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            umask = os.umask(0o022)
            os.umask(umask)
            os.chmod(tmp_path, 0o666 & ~umask)
        atomic_replace(tmp_path, dst)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def atomic_write_text(
    target: str | os.PathLike[str],
    content: str,
    *,
    normalize_lf: bool = False,
) -> None:
    text = content.replace("\r\n", "\n").replace("\r", "\n") if normalize_lf else content
    atomic_write_bytes(target, text.encode("utf-8"))


def _make_writable_and_retry(
    func: Callable[[str], Any],
    path_str: str,
    _exc: BaseException,
) -> None:
    mode = (stat.S_IWRITE | stat.S_IREAD) if _is_windows() else stat.S_IRWXU
    with contextlib.suppress(OSError):
        os.chmod(path_str, mode)
    try:
        func(path_str)
    except PermissionError:
        parent = os.path.dirname(path_str)
        if parent and not _is_windows():
            with contextlib.suppress(OSError):
                os.chmod(parent, stat.S_IRWXU)
        func(path_str)


def _legacy_onerror(func: Callable[[str], Any], path_str: str, exc_info: Any) -> None:
    exc = exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) > 1 else OSError()
    _make_writable_and_retry(func, path_str, exc)


def rmtree_force(path: str | os.PathLike[str], *, ignore_errors: bool = False) -> None:
    target = Path(path)
    if not os.path.lexists(target):
        if ignore_errors:
            return
        raise FileNotFoundError(target)

    try:
        if target.is_symlink():
            target.unlink()
            return
        if is_junction(target):
            os.rmdir(target)
            return
        if sys.version_info >= (3, 12):
            shutil.rmtree(target, onexc=_make_writable_and_retry)
        else:
            shutil.rmtree(target, onerror=_legacy_onerror)
    except OSError:
        if not ignore_errors:
            raise


def current_uid_or_none() -> int | None:
    if os.name == "nt":
        return None
    getter = getattr(os, "getuid", None)
    if callable(getter):
        return int(getter())
    return None


@contextlib.contextmanager
def shared_file_lock(
    file_obj: IO[Any],
    *,
    exclusive: bool = True,
    blocking: bool = True,
) -> Iterator[None]:
    fd = file_obj.fileno()
    if os.name == "nt":
        import msvcrt

        saved_pos = 0
        with contextlib.suppress(OSError):
            saved_pos = file_obj.tell()
            file_obj.seek(0)
        mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
        msvcrt.locking(fd, mode, 1)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                file_obj.seek(0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                file_obj.seek(saved_pos)
        return

    import fcntl

    flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    if not blocking:
        flags |= fcntl.LOCK_NB
    fcntl.flock(fd, flags)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
