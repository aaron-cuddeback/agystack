#!/usr/bin/env python3
"""Cross-platform stdlib helpers for atomic file ops, links/junctions, and locking."""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO

IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
_UMASK_LOCK = threading.Lock()
_CACHED_UMASK: int | None = None


def _current_umask() -> int:
    global _CACHED_UMASK
    if sys.platform.startswith("linux"):
        try:
            for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
                if line.startswith("Umask:"):
                    return int(line.split(":", 1)[1].strip(), 8)
        except (OSError, ValueError):
            pass
    with _UMASK_LOCK:
        if _CACHED_UMASK is None:
            umask = os.umask(0o022)
            os.umask(umask)
            _CACHED_UMASK = umask
        return _CACHED_UMASK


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
            umask = _current_umask()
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
    func: Callable[[str], object],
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


def _legacy_onerror(func: Callable[[str], object], path_str: str, exc_info: object) -> None:
    exc = (
        exc_info[1]
        if isinstance(exc_info, tuple) and len(exc_info) > 1 and isinstance(exc_info[1], BaseException)
        else OSError()
    )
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
    file_obj: IO[bytes] | IO[str],
    *,
    exclusive: bool = True,
    blocking: bool = True,
) -> Iterator[None]:
    fd = file_obj.fileno()
    if os.name == "nt":
        import ctypes
        import msvcrt

        class _OverlappedOffset(ctypes.Structure):
            _fields_ = [
                ("Offset", ctypes.c_uint32),
                ("OffsetHigh", ctypes.c_uint32),
            ]

        class _OverlappedUnion(ctypes.Union):
            _anonymous_ = ("_offset",)
            _fields_ = [
                ("_offset", _OverlappedOffset),
                ("Pointer", ctypes.c_void_p),
            ]

        class _Overlapped(ctypes.Structure):
            _anonymous_ = ("_u",)
            _fields_ = [
                ("Internal", ctypes.c_size_t),
                ("InternalHigh", ctypes.c_size_t),
                ("_u", _OverlappedUnion),
                ("hEvent", ctypes.c_void_p),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        lock_file_ex = kernel32.LockFileEx
        lock_file_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.POINTER(_Overlapped),
        ]
        lock_file_ex.restype = ctypes.c_int

        unlock_file_ex = kernel32.UnlockFileEx
        unlock_file_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.POINTER(_Overlapped),
        ]
        unlock_file_ex.restype = ctypes.c_int

        lockfile_fail_immediately = 0x00000001
        lockfile_exclusive_lock = 0x00000002
        flags = lockfile_exclusive_lock if exclusive else 0
        if not blocking:
            flags |= lockfile_fail_immediately

        handle = ctypes.c_void_p(msvcrt.get_osfhandle(fd))
        overlapped = _Overlapped()
        if not lock_file_ex(handle, flags, 0, 1, 0, ctypes.byref(overlapped)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                unlock_file_ex(handle, 0, 1, 0, ctypes.byref(overlapped))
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
