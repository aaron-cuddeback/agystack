#!/usr/bin/env python3

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import BinaryIO

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.guardrails.win_compat import (  # noqa: E402
    atomic_replace,
    current_uid_or_none,
    is_link_or_junction,
    rmtree_force,
)

EXPECTED_TLA_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
DEFAULT_MAX_REQUESTS = 25
DEFAULT_IDLE_SECONDS = 120
FALLBACK_EXIT_CODE = 125

OP_SHUTDOWN = -1
OP_PING = -2
FLAG_RECYCLING = 1

MAX_UNIX_SOCKET_BYTES = 104
RUNNER_JAVA = Path(__file__).resolve().parent / "FormalBatchRunner.java"
CLASS_FILE_MAGIC = b"\xca\xfe\xba\xbe"

_SYSTEM_PREFIXES = frozenset(
    {
        Path("/"),
        Path("/tmp"),
        Path("/var"),
        Path("/private"),
        Path("/private/tmp"),
        Path("/private/var"),
    }
)


class WorkerUnavailableError(RuntimeError):
    pass


@dataclass(frozen=True)
class TlcRunResult:
    exit_code: int
    output: str
    used_worker: bool
    worker_pid: int | None
    recycled: bool = False


def is_ci_env(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return source.get("CI", "").strip().lower() in {"true", "1", "yes"}


def is_worker_supported(
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    plat = sys.platform if platform is None else platform
    if not plat.startswith("linux"):
        return False
    if platform is None and not hasattr(socket, "AF_UNIX"):
        return False
    if is_ci_env(env):
        return False
    return True


def is_worker_enabled(
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    source = os.environ if env is None else env
    if source.get("AGYSTACK_TLC_WORKER", "").strip() != "1":
        return False
    return is_worker_supported(platform=platform, env=source)


def resolve_max_requests(
    *,
    env: Mapping[str, str] | None = None,
    override: int | None = None,
) -> int:
    if override is not None:
        return max(1, int(override))
    source = os.environ if env is None else env
    raw = source.get("AGYSTACK_TLC_WORKER_MAX_REQUESTS", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed >= 1:
                return parsed
        except ValueError:
            pass
    return DEFAULT_MAX_REQUESTS


def resolve_idle_seconds(
    *,
    env: Mapping[str, str] | None = None,
    override: int | None = None,
) -> int:
    if override is not None:
        return max(0, int(override))
    source = os.environ if env is None else env
    raw = source.get("AGYSTACK_TLC_WORKER_IDLE_SECONDS", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed >= 0:
                return parsed
        except ValueError:
            pass
    return DEFAULT_IDLE_SECONDS


def resolve_compile_cache_dir(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    explicit = source.get("AGYSTACK_TLC_WORKER_CACHE_DIR", "").strip()
    if explicit:
        return Path(explicit)
    xdg_cache = source.get("XDG_CACHE_HOME", "").strip()
    if xdg_cache:
        return Path(xdg_cache) / "agystack-tlc-worker"
    if sys.platform == "win32":
        local_app_data = source.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data) / "agystack-tlc-worker"
        app_data = source.get("APPDATA", "").strip()
        if app_data:
            return Path(app_data) / "agystack-tlc-worker"
    return Path.home() / ".cache" / "agystack-tlc-worker"


def resolve_tla_jar(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    candidates: list[Path] = []
    env_jar = source.get("TLA2TOOLS_JAR") or source.get("TLA2TOOLS")
    if env_jar:
        candidates.append(Path(env_jar))
    xdg_cache = source.get("XDG_CACHE_HOME", "").strip()
    cache_base = Path(xdg_cache) if xdg_cache else (Path.home() / ".cache")
    candidates.append(cache_base / "h2f-tla" / "tla2tools-1.7.4.jar")
    candidates.append(cache_base / "agystack-tla" / "tla2tools-1.7.4.jar")

    for cand in candidates:
        if cand.is_file():
            digest = hashlib.sha256(cand.read_bytes()).hexdigest()
            if digest == EXPECTED_TLA_SHA256:
                return cand
    raise WorkerUnavailableError(
        "tla2tools-1.7.4.jar matching expected SHA-256 not found; run formal/lib/tlc.sh --ensure-jar"
    )


def _resolve_executable(raw: str, *, search_path: str | None, label: str) -> Path:
    has_sep = os.sep in raw or (os.altsep is not None and os.altsep in raw)
    if has_sep:
        candidate = Path(raw)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
        raise WorkerUnavailableError(f"{label} executable not found: {raw}")
    found = shutil.which(raw, path=search_path)
    if found:
        return Path(found)
    raise WorkerUnavailableError(f"{label} executable not found: {raw}")


def resolve_java_executable(
    *,
    override: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    source = os.environ if env is None else env
    search_path = source.get("PATH") or None
    raw = (override or "").strip() or source.get("JAVA", "").strip() or "java"
    return _resolve_executable(raw, search_path=search_path, label="java")


def resolve_javac_executable(
    *,
    override: str | None = None,
    java_bin: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    source = os.environ if env is None else env
    search_path = source.get("PATH") or None
    raw_override = (override or "").strip()
    if raw_override:
        return _resolve_executable(raw_override, search_path=search_path, label="javac")
    env_javac = source.get("JAVAC", "").strip()
    if env_javac:
        return _resolve_executable(env_javac, search_path=search_path, label="javac")
    raw_java = (java_bin or "").strip() or source.get("JAVA", "").strip()
    if raw_java:
        java_path = resolve_java_executable(override=raw_java, env=source)
        sibling_names = ("javac.exe", "javac") if sys.platform == "win32" else ("javac",)
        for name in sibling_names:
            sibling = java_path.resolve().parent / name
            if sibling.is_file() and os.access(sibling, os.X_OK):
                return sibling
    return _resolve_executable("javac", search_path=search_path, label="javac")


def _resolve_javac_bin(
    javac_bin: str | None = None,
    java_bin: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    return resolve_javac_executable(override=javac_bin, java_bin=java_bin, env=env)


def _javac_fingerprint(javac_exe: Path) -> str:
    try:
        resolved = javac_exe.resolve()
        st = resolved.stat()
    except OSError as exc:
        raise WorkerUnavailableError(f"cannot stat javac {javac_exe}: {exc}") from exc
    return f"{resolved}:{st.st_size}:{st.st_mtime_ns}"


def _is_lstat_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return stat.S_ISLNK(st.st_mode)


def _is_trusted_ancestor_symlink(path: Path) -> bool:
    try:
        lst = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISLNK(lst.st_mode):
        return True
    uid = current_uid_or_none()
    if uid is None:
        return True
    trusted_uids = {0, uid}
    if lst.st_uid not in trusted_uids:
        return False
    try:
        target_st = os.stat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(target_st.st_mode):
        return False
    if target_st.st_uid not in trusted_uids:
        return False
    target_mode = stat.S_IMODE(target_st.st_mode)
    if (target_mode & 0o022 != 0) and not (target_mode & stat.S_ISVTX):
        return False
    return True


def _has_symlink_component(path: Path) -> bool:
    if _is_lstat_symlink(path):
        return True
    for parent in path.parents:
        if parent in _SYSTEM_PREFIXES:
            break
        if _is_lstat_symlink(parent) and not _is_trusted_ancestor_symlink(parent):
            return True
    if not path.is_absolute():
        cur_cwd = Path.cwd()
        for parent in (cur_cwd, *cur_cwd.parents):
            if parent in _SYSTEM_PREFIXES:
                break
            if _is_lstat_symlink(parent) and not _is_trusted_ancestor_symlink(parent):
                return True
    return False


def _validate_private_dir(path: Path) -> os.stat_result:
    if _has_symlink_component(path):
        raise WorkerUnavailableError(f"refusing symlinked cache path: {path}")
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise WorkerUnavailableError(f"cannot lstat cache dir {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise WorkerUnavailableError(f"cache path is not a regular directory: {path}")
    if sys.platform != "win32" and os.name == "posix":
        if st.st_uid != os.getuid():
            raise WorkerUnavailableError(f"cache dir not owned by current user: {path}")
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o022 != 0:
            raise WorkerUnavailableError(
                f"cache dir has unsafe group/world write permissions ({oct(mode)}): {path}"
            )
    return st


def _validate_private_file(path: Path) -> os.stat_result:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise WorkerUnavailableError(f"cannot lstat cache file {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise WorkerUnavailableError(f"cache entry is not a regular file: {path}")
    if sys.platform != "win32" and os.name == "posix":
        if st.st_uid != os.getuid():
            raise WorkerUnavailableError(f"cache file not owned by current user: {path}")
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o022 != 0:
            raise WorkerUnavailableError(
                f"cache file has unsafe group/world write permissions ({oct(mode)}): {path}"
            )
    return st


def _ensure_secure_cache_root(cache_root: Path) -> None:
    if _has_symlink_component(cache_root):
        raise WorkerUnavailableError(f"refusing symlinked cache path: {cache_root}")
    try:
        os.lstat(cache_root)
        exists = True
    except FileNotFoundError:
        exists = False
    except OSError as exc:
        raise WorkerUnavailableError(f"cannot inspect cache dir {cache_root}: {exc}") from exc

    if not exists:
        parent = cache_root.parent
        if os.name == "posix":
            try:
                pst = os.stat(parent)
                pmode = stat.S_IMODE(pst.st_mode)
                if (pmode & 0o002 != 0) and not (pmode & stat.S_ISVTX):
                    raise WorkerUnavailableError(
                        f"cache parent dir is world-writable without sticky bit ({oct(pmode)}): {parent}"
                    )
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise WorkerUnavailableError(f"cannot inspect cache parent {parent}: {exc}") from exc
        try:
            parent.mkdir(parents=True, exist_ok=True)
            cache_root.mkdir(mode=0o700, exist_ok=True)
        except OSError as exc:
            raise WorkerUnavailableError(f"unable to create cache dir {cache_root}: {exc}") from exc

    st = _validate_private_dir(cache_root)
    if os.name == "posix" and stat.S_IMODE(st.st_mode) != 0o700:
        try:
            os.chmod(cache_root, 0o700)
        except OSError as exc:
            raise WorkerUnavailableError(f"unable to enforce 0700 on {cache_root}: {exc}") from exc
        _validate_private_dir(cache_root)


def _check_compiled_dir(target_dir: Path, expected_sha256: str) -> bool:
    try:
        os.lstat(target_dir)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise WorkerUnavailableError(f"cannot inspect compiled dir {target_dir}: {exc}") from exc

    st = _validate_private_dir(target_dir)
    if os.name == "posix" and stat.S_IMODE(st.st_mode) != 0o700:
        try:
            os.chmod(target_dir, 0o700)
        except OSError as exc:
            raise WorkerUnavailableError(f"unable to enforce 0700 on {target_dir}: {exc}") from exc

    try:
        entries = list(target_dir.iterdir())
    except OSError as exc:
        raise WorkerUnavailableError(f"cannot read compiled dir {target_dir}: {exc}") from exc
    for entry in entries:
        _validate_private_file(entry)

    marker = target_dir / ".compiled.ok"
    class_file = target_dir / "FormalBatchRunner.class"
    if not marker.is_file() or not class_file.is_file():
        return False
    try:
        marker_text = marker.read_text(encoding="utf-8").strip()
        with open(class_file, "rb") as handle:
            magic = handle.read(4)
    except (OSError, UnicodeDecodeError):
        return False
    return marker_text == expected_sha256 and magic == CLASS_FILE_MAGIC


def ensure_runner_compiled(
    *,
    cache_dir: Path | None = None,
    javac_bin: str | None = None,
    java_bin: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    if not RUNNER_JAVA.is_file():
        raise WorkerUnavailableError(f"missing runner source: {RUNNER_JAVA}")

    cache_root = cache_dir if cache_dir is not None else resolve_compile_cache_dir(env)
    _ensure_secure_cache_root(cache_root)

    try:
        source_bytes = RUNNER_JAVA.read_bytes()
    except OSError as exc:
        raise WorkerUnavailableError(f"cannot read runner source {RUNNER_JAVA}: {exc}") from exc
    source_sha256 = hashlib.sha256(source_bytes).hexdigest()

    javac_exe = resolve_javac_executable(override=javac_bin, java_bin=java_bin, env=env)
    ver_tag = _javac_fingerprint(javac_exe)
    key = hashlib.sha256(f"{source_sha256}:{ver_tag}".encode("utf-8")).hexdigest()[:16]
    target_dir = cache_root / key

    if _check_compiled_dir(target_dir, source_sha256):
        return target_dir

    try:
        build_dir = Path(tempfile.mkdtemp(prefix=".build-", dir=str(cache_root)))
    except OSError as exc:
        raise WorkerUnavailableError(f"unable to create build dir in {cache_root}: {exc}") from exc
    try:
        if os.name == "posix":
            os.chmod(build_dir, 0o700)
        proc = subprocess.run(
            [str(javac_exe), "-d", str(build_dir), str(RUNNER_JAVA)],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise WorkerUnavailableError(f"javac failed ({proc.returncode}): {detail[:400]}")
        (build_dir / ".compiled.ok").write_text(f"{source_sha256}\n", encoding="utf-8")
        if os.name == "posix":
            for built_file in build_dir.iterdir():
                os.chmod(built_file, 0o600)
            os.chmod(build_dir, 0o700)
        try:
            os.rename(build_dir, target_dir)
        except OSError:
            if _check_compiled_dir(target_dir, source_sha256):
                rmtree_force(build_dir, ignore_errors=True)
                return target_dir
            _validate_private_dir(target_dir)
            stale_dir = Path(tempfile.mkdtemp(prefix=".stale-", dir=str(cache_root)))
            stale_dir.rmdir()
            try:
                os.rename(target_dir, stale_dir)
            except FileNotFoundError:
                pass
            try:
                os.rename(build_dir, target_dir)
            except OSError:
                if _check_compiled_dir(target_dir, source_sha256):
                    rmtree_force(build_dir, ignore_errors=True)
                    return target_dir
                raise
            finally:
                rmtree_force(stale_dir, ignore_errors=True)
        if not _check_compiled_dir(target_dir, source_sha256):
            raise WorkerUnavailableError(f"compiled cache verification failed for {target_dir}")
        return target_dir
    except WorkerUnavailableError:
        rmtree_force(build_dir, ignore_errors=True)
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        rmtree_force(build_dir, ignore_errors=True)
        raise WorkerUnavailableError(f"runner compilation failed: {exc}") from exc
    except Exception:
        rmtree_force(build_dir, ignore_errors=True)
        raise


def _encode_str(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack(">i", len(raw)) + raw


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    chunks: list[bytes] = []
    remaining = count
    while remaining > 0:
        part = sock.recv(remaining)
        if not part:
            raise EOFError("unexpected EOF from FormalBatchRunner socket")
        chunks.append(part)
        remaining -= len(part)
    return b"".join(chunks)


def _check_socket_path(socket_path: Path) -> bytes:
    raw = os.fsencode(socket_path)
    if len(raw) > MAX_UNIX_SOCKET_BYTES:
        raise WorkerUnavailableError(
            f"AF_UNIX socket path exceeds {MAX_UNIX_SOCKET_BYTES} bytes: {socket_path}"
        )
    return raw


def _connect_unix(socket_path: Path, timeout: float) -> socket.socket:
    if not hasattr(socket, "AF_UNIX"):
        raise WorkerUnavailableError("AF_UNIX sockets unavailable on this platform")
    _check_socket_path(socket_path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(str(socket_path))
        return sock
    except OSError as exc:
        sock.close()
        raise WorkerUnavailableError(f"cannot connect to {socket_path}: {exc}") from exc


def _read_response(sock: socket.socket) -> tuple[int, int, int, bytes]:
    header = _recv_exact(sock, 16)
    exit_code, worker_pid, flags, payload_len = struct.unpack(">iiii", header)
    if payload_len < 0 or payload_len > 64 * 1024 * 1024:
        raise WorkerUnavailableError(f"invalid payload length: {payload_len}")
    payload = _recv_exact(sock, payload_len) if payload_len > 0 else b""
    return exit_code, worker_pid, flags, payload


def ping_worker(socket_path: Path, *, timeout: float = 2.0) -> tuple[int, int, int] | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        sock = _connect_unix(socket_path, timeout=timeout)
    except WorkerUnavailableError:
        return None
    try:
        sock.sendall(struct.pack(">i", OP_PING))
        exit_code, worker_pid, _flags, payload = _read_response(sock)
        if exit_code != 0:
            return None
        parts = payload.decode("utf-8", errors="replace").strip().split()
        if len(parts) >= 3:
            return int(parts[0]), int(parts[1]), int(parts[2])
        return worker_pid, 0, DEFAULT_MAX_REQUESTS
    except (OSError, EOFError, ValueError, struct.error, WorkerUnavailableError):
        return None
    finally:
        sock.close()


def _write_pid_file(pid_file: Path, pid: int) -> None:
    tmp_path: Path | None = None
    try:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(pid_file.parent),
            prefix=f".{pid_file.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(f"{pid}\n")
            handle.flush()
        atomic_replace(tmp_path, pid_file)
        tmp_path = None
    except OSError as exc:
        raise WorkerUnavailableError(f"cannot write pid file {pid_file}: {exc}") from exc
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _read_pid(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip().splitlines()
        if raw:
            val = int(raw[0].strip())
            return val if val > 0 else None
    except (OSError, ValueError):
        return None
    return None


def _pid_alive(pid: int) -> bool:
    if pid <= 0 or not sys.platform.startswith("linux"):
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            text = stat_path.read_text(encoding="utf-8", errors="replace")
            rparen = text.rfind(")")
            if rparen != -1:
                fields = text[rparen + 2 :].split()
                if fields and fields[0] == "Z":
                    return False
        except OSError:
            pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _is_worker_process(pid: int, socket_path: Path | None = None) -> bool:
    if pid <= 0 or pid == os.getpid() or not sys.platform.startswith("linux"):
        return False
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    if cmdline_path.is_file():
        try:
            raw = cmdline_path.read_bytes()
        except OSError:
            return False
        if not raw:
            return False
        args = raw.split(b"\x00")
        if b"FormalBatchRunner" not in args:
            return False
        if socket_path is not None:
            sock_bytes = os.fsencode(socket_path)
            resolved_bytes = os.fsencode(socket_path.resolve(strict=False))
            if sock_bytes not in args and resolved_bytes not in args:
                return False
        return True
    if Path("/proc").is_dir():
        return False
    return any(proc.pid == pid and proc.poll() is None for proc in _ACTIVE_PROCS)


def _signal_pid(pid: int, sig: int) -> None:
    if not sys.platform.startswith("linux") or pid <= 0:
        return
    try:
        os.kill(pid, sig)
    except OSError:
        pass


_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.Lock] = {}


class _FileLockHandle:
    def __init__(self, handle: BinaryIO, thread_lock: threading.Lock) -> None:
        self.handle = handle
        self.thread_lock = thread_lock


def _get_thread_lock(lock_path: Path) -> threading.Lock:
    key = lock_path.parent.resolve(strict=False) / lock_path.name
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _acquire_file_lock(lock_path: Path) -> _FileLockHandle:
    thread_lock = _get_thread_lock(lock_path)
    thread_lock.acquire()
    try:
        handle = open(lock_path, "a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.lockf(handle.fileno(), fcntl.LOCK_EX)
        except Exception:
            handle.close()
            raise
        return _FileLockHandle(handle, thread_lock)
    except Exception:
        thread_lock.release()
        raise


def _release_file_lock(lock: _FileLockHandle) -> None:
    try:
        try:
            if sys.platform == "win32":
                import msvcrt

                lock.handle.seek(0)
                msvcrt.locking(lock.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.lockf(lock.handle.fileno(), fcntl.LOCK_UN)
        finally:
            lock.handle.close()
    finally:
        lock.thread_lock.release()


_ACTIVE_PROCS: list[subprocess.Popen[bytes]] = []


def _reap_active_procs(target_pids: set[int] | None = None, wait_timeout: float = 0.0) -> None:
    remaining: list[subprocess.Popen[bytes]] = []
    for proc in _ACTIVE_PROCS:
        if proc.poll() is not None:
            continue
        if target_pids and proc.pid in target_pids and wait_timeout > 0.0:
            try:
                proc.wait(timeout=wait_timeout)
                continue
            except subprocess.TimeoutExpired:
                pass
        remaining.append(proc)
    _ACTIVE_PROCS[:] = remaining


def _terminate_pids(
    pids: set[int],
    *,
    socket_path: Path | None = None,
    timeout: float = 3.0,
    grace: float = 0.0,
) -> None:
    tracked_pids = {pid for pid in pids if _is_worker_process(pid, socket_path)}
    if not tracked_pids:
        return
    remaining = set(tracked_pids)
    if grace > 0.0:
        grace_deadline = time.monotonic() + grace
        while remaining and time.monotonic() < grace_deadline:
            _reap_active_procs(tracked_pids)
            remaining = {
                pid
                for pid in remaining
                if _pid_alive(pid) and _is_worker_process(pid, socket_path)
            }
            if not remaining:
                break
            time.sleep(0.02)

    _reap_active_procs(tracked_pids)
    remaining = {
        pid for pid in remaining if _pid_alive(pid) and _is_worker_process(pid, socket_path)
    }
    if remaining:
        for pid in list(remaining):
            if _is_worker_process(pid, socket_path):
                _signal_pid(pid, signal.SIGTERM)
        term_deadline = time.monotonic() + max(0.5, timeout - grace)
        while remaining and time.monotonic() < term_deadline:
            _reap_active_procs(tracked_pids)
            remaining = {
                pid
                for pid in remaining
                if _pid_alive(pid) and _is_worker_process(pid, socket_path)
            }
            if not remaining:
                break
            time.sleep(0.02)

    if remaining:
        kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
        for pid in list(remaining):
            if _is_worker_process(pid, socket_path):
                _signal_pid(pid, kill_sig)
        kill_deadline = time.monotonic() + 1.0
        while remaining and time.monotonic() < kill_deadline:
            _reap_active_procs(tracked_pids)
            remaining = {
                pid
                for pid in remaining
                if _pid_alive(pid) and _is_worker_process(pid, socket_path)
            }
            if not remaining:
                break
            time.sleep(0.02)

    _reap_active_procs(tracked_pids, wait_timeout=0.5)


def start_worker(
    socket_path: Path,
    jar_path: Path,
    *,
    max_requests: int | None = None,
    parent_pid: int | None = None,
    idle_seconds: int | None = None,
    pid_file: Path | None = None,
    cache_dir: Path | None = None,
    java_bin: str | None = None,
    javac_bin: str | None = None,
    startup_timeout: float = 15.0,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    _reap_active_procs()
    if not sys.platform.startswith("linux") or not is_worker_supported(platform=platform, env=env):
        raise WorkerUnavailableError("warm TLC worker disabled on this platform or CI environment")
    if is_link_or_junction(socket_path.parent) or not socket_path.parent.is_dir():
        raise WorkerUnavailableError(f"invalid socket parent directory: {socket_path.parent}")
    try:
        resolved_parent = socket_path.parent.resolve(strict=True)
    except OSError as exc:
        raise WorkerUnavailableError(
            f"invalid socket parent directory: {socket_path.parent}"
        ) from exc
    if not resolved_parent.is_dir():
        raise WorkerUnavailableError(f"invalid socket parent directory: {socket_path.parent}")
    socket_path = resolved_parent / socket_path.name
    _check_socket_path(socket_path)
    if not jar_path.is_file():
        raise WorkerUnavailableError(f"tla2tools jar does not exist: {jar_path}")

    class_dir = ensure_runner_compiled(
        cache_dir=cache_dir,
        javac_bin=javac_bin,
        java_bin=java_bin,
        env=env,
    )
    java_exe = resolve_java_executable(override=java_bin, env=env)
    max_req = resolve_max_requests(env=env, override=max_requests)
    idle_sec = resolve_idle_seconds(env=env, override=idle_seconds)
    ppid = 0 if parent_pid is None else max(0, int(parent_pid))

    lock_path = Path(f"{socket_path}.lock")
    ready_path = Path(f"{socket_path}.ready")

    try:
        lock_handle = _acquire_file_lock(lock_path)
    except OSError as exc:
        raise WorkerUnavailableError(f"cannot lock {lock_path}: {exc}") from exc

    try:
        existing = ping_worker(socket_path, timeout=1.0)
        if existing is not None:
            if pid_file is not None:
                _write_pid_file(pid_file, existing[0])
            return existing[0]

        stale_pids: set[int] = set()
        for p_path in (ready_path, pid_file):
            if p_path is not None:
                found = _read_pid(p_path)
                if found is not None and found != os.getpid():
                    stale_pids.add(found)
        if stale_pids:
            _terminate_pids(stale_pids, socket_path=socket_path, timeout=2.0, grace=0.05)

        for stale in (ready_path, socket_path):
            try:
                stale.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise WorkerUnavailableError(f"cannot remove stale path {stale}: {exc}") from exc

        cmd = [
            str(java_exe),
            "-XX:+UseParallelGC",
            "-XX:TieredStopAtLevel=1",
            "-Djava.security.manager=allow",
            "-cp",
            str(class_dir),
            "FormalBatchRunner",
            str(socket_path),
            str(jar_path),
            str(max_req),
            str(ppid),
            str(idle_sec),
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        except OSError as exc:
            raise WorkerUnavailableError(f"failed to launch FormalBatchRunner: {exc}") from exc

        deadline = time.monotonic() + startup_timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise WorkerUnavailableError(
                    f"FormalBatchRunner exited early with code {proc.returncode}"
                )
            if ready_path.is_file():
                pong = ping_worker(socket_path, timeout=1.0)
                if pong is not None:
                    worker_pid = pong[0]
                    if pid_file is not None:
                        try:
                            _write_pid_file(pid_file, worker_pid)
                        except WorkerUnavailableError:
                            try:
                                proc.terminate()
                                proc.wait(timeout=2.0)
                            except (OSError, subprocess.SubprocessError):
                                try:
                                    proc.kill()
                                    proc.wait(timeout=1.0)
                                except (OSError, subprocess.SubprocessError):
                                    pass
                            raise
                    _ACTIVE_PROCS.append(proc)
                    return worker_pid
            time.sleep(0.015)

        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except (OSError, subprocess.SubprocessError):
                pass
        raise WorkerUnavailableError(
            f"FormalBatchRunner did not become ready within {startup_timeout:.1f}s"
        )
    finally:
        _release_file_lock(lock_handle)


def stop_worker(
    socket_path: Path,
    *,
    pid_file: Path | None = None,
    timeout: float = 5.0,
) -> None:
    if not sys.platform.startswith("linux"):
        return

    try:
        resolved_parent = socket_path.parent.resolve(strict=True)
    except OSError:
        return
    if not resolved_parent.is_dir():
        return

    resolved_socket = resolved_parent / socket_path.name
    ready_path = Path(f"{resolved_socket}.ready")
    lock_path = Path(f"{resolved_socket}.lock")
    try:
        lock_handle = _acquire_file_lock(lock_path)
    except OSError:
        return

    try:
        pids: set[int] = set()
        for p_path in (ready_path, pid_file):
            if p_path is not None:
                found = _read_pid(p_path)
                if found is not None and found != os.getpid():
                    pids.add(found)

        try:
            sock = _connect_unix(resolved_socket, timeout=1.5)
        except WorkerUnavailableError:
            sock = None

        if sock is not None:
            try:
                sock.sendall(struct.pack(">i", OP_SHUTDOWN))
                _exit_code, worker_pid, _flags, _payload = _read_response(sock)
                if worker_pid > 0 and worker_pid != os.getpid():
                    pids.add(worker_pid)
            except (OSError, EOFError, struct.error, WorkerUnavailableError):
                pass
            finally:
                sock.close()

        _terminate_pids(
            pids,
            socket_path=resolved_socket,
            timeout=timeout,
            grace=min(timeout, 2.0),
        )

        for path in (ready_path, resolved_socket, pid_file):
            if path is not None:
                try:
                    path.unlink()
                except OSError:
                    pass
    finally:
        _release_file_lock(lock_handle)


def _send_tlc_once(
    *,
    socket_path: Path,
    cwd: Path,
    tmpdir: Path,
    tlc_args: Sequence[str],
    tla_lib: Path | None,
    request_timeout: float,
) -> TlcRunResult:
    sock = _connect_unix(socket_path, timeout=5.0)
    try:
        sock.settimeout(request_timeout)
        fields = [
            str(cwd.resolve()),
            "" if tla_lib is None else str(tla_lib.resolve()),
            str(tmpdir.resolve()),
            *[str(a) for a in tlc_args],
        ]
        packet = bytearray(struct.pack(">i", len(fields)))
        for field in fields:
            packet.extend(_encode_str(field))
        sock.sendall(packet)
        exit_code, worker_pid, flags, payload = _read_response(sock)
        return TlcRunResult(
            exit_code=exit_code,
            output=payload.decode("utf-8", errors="replace"),
            used_worker=True,
            worker_pid=worker_pid,
            recycled=bool(flags & FLAG_RECYCLING),
        )
    except (OSError, EOFError, struct.error, UnicodeError) as exc:
        raise WorkerUnavailableError(f"worker request failed on {socket_path}: {exc}") from exc
    finally:
        sock.close()


def run_tlc_via_worker(
    *,
    socket_path: Path,
    jar_path: Path,
    cwd: Path,
    tmpdir: Path,
    tlc_args: Sequence[str],
    tla_lib: Path | None = None,
    auto_start: bool = False,
    max_requests: int | None = None,
    parent_pid: int | None = None,
    idle_seconds: int | None = None,
    pid_file: Path | None = None,
    cache_dir: Path | None = None,
    java_bin: str | None = None,
    javac_bin: str | None = None,
    request_timeout: float = 300.0,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> TlcRunResult:
    if not sys.platform.startswith("linux") or not is_worker_supported(platform=platform, env=env):
        raise WorkerUnavailableError("warm TLC worker disabled on this platform or CI environment")

    if not auto_start:
        return _send_tlc_once(
            socket_path=socket_path,
            cwd=cwd,
            tmpdir=tmpdir,
            tlc_args=tlc_args,
            tla_lib=tla_lib,
            request_timeout=request_timeout,
        )

    last_err: Exception | None = None
    for attempt in range(2):
        if attempt == 0 and not socket_path.exists():
            start_worker(
                socket_path,
                jar_path,
                max_requests=max_requests,
                parent_pid=parent_pid,
                idle_seconds=idle_seconds,
                pid_file=pid_file,
                cache_dir=cache_dir,
                java_bin=java_bin,
                javac_bin=javac_bin,
                platform=platform,
                env=env,
            )
        try:
            return _send_tlc_once(
                socket_path=socket_path,
                cwd=cwd,
                tmpdir=tmpdir,
                tlc_args=tlc_args,
                tla_lib=tla_lib,
                request_timeout=request_timeout,
            )
        except WorkerUnavailableError as exc:
            last_err = exc
            if attempt == 0:
                start_worker(
                    socket_path,
                    jar_path,
                    max_requests=max_requests,
                    parent_pid=parent_pid,
                    idle_seconds=idle_seconds,
                    pid_file=pid_file,
                    cache_dir=cache_dir,
                    java_bin=java_bin,
                    javac_bin=javac_bin,
                    platform=platform,
                    env=env,
                )
                continue
            raise
    raise WorkerUnavailableError(f"worker failed after retry: {last_err}")


def run_tlc_cold(
    *,
    jar_path: Path,
    cwd: Path,
    tmpdir: Path,
    tlc_args: Sequence[str],
    tla_lib: Path | None = None,
    java_bin: str | None = None,
    env: Mapping[str, str] | None = None,
) -> TlcRunResult:
    source = os.environ if env is None else env
    java_exe = resolve_java_executable(override=java_bin, env=source)
    cmd = [
        str(java_exe),
        "-XX:+UseParallelGC",
        f"-Djava.io.tmpdir={tmpdir}",
    ]
    if tla_lib is not None:
        cmd.append(f"-DTLA-Library={tla_lib}")
    cmd.extend(["-cp", str(jar_path), "tlc2.TLC", *[str(a) for a in tlc_args]])
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    return TlcRunResult(
        exit_code=proc.returncode,
        output=output,
        used_worker=False,
        worker_pid=None,
        recycled=False,
    )


def run_tlc(
    *,
    jar_path: Path,
    cwd: Path,
    tmpdir: Path,
    tlc_args: Sequence[str],
    tla_lib: Path | None = None,
    socket_path: Path | None = None,
    auto_start: bool | None = None,
    max_requests: int | None = None,
    parent_pid: int | None = None,
    idle_seconds: int | None = None,
    pid_file: Path | None = None,
    cache_dir: Path | None = None,
    java_bin: str | None = None,
    javac_bin: str | None = None,
    request_timeout: float = 300.0,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> TlcRunResult:
    source = os.environ if env is None else env
    if is_worker_enabled(platform=platform, env=source):
        sock = socket_path
        if sock is None:
            env_sock = source.get("AGYSTACK_TLC_WORKER_SOCKET", "").strip()
            sock = Path(env_sock) if env_sock else None
        if sock is not None:
            managed = (
                auto_start
                if auto_start is not None
                else source.get("AGYSTACK_TLC_WORKER_MANAGED", "").strip() == "1"
            )
            eff_pid_file = pid_file
            if eff_pid_file is None:
                raw_pf = source.get("AGYSTACK_TLC_WORKER_PID_FILE", "").strip()
                eff_pid_file = Path(raw_pf) if raw_pf else None
            eff_ppid = parent_pid
            if eff_ppid is None:
                raw_ppid = source.get("AGYSTACK_TLC_WORKER_PARENT_PID", "").strip()
                if raw_ppid.isdigit():
                    eff_ppid = int(raw_ppid)
            try:
                return run_tlc_via_worker(
                    socket_path=sock,
                    jar_path=jar_path,
                    cwd=cwd,
                    tmpdir=tmpdir,
                    tlc_args=tlc_args,
                    tla_lib=tla_lib,
                    auto_start=managed,
                    max_requests=max_requests,
                    parent_pid=eff_ppid,
                    idle_seconds=idle_seconds,
                    pid_file=eff_pid_file,
                    cache_dir=cache_dir,
                    java_bin=java_bin,
                    javac_bin=javac_bin,
                    request_timeout=request_timeout,
                    platform=platform,
                    env=source,
                )
            except (WorkerUnavailableError, OSError, subprocess.SubprocessError):
                pass
    return run_tlc_cold(
        jar_path=jar_path,
        cwd=cwd,
        tmpdir=tmpdir,
        tlc_args=tlc_args,
        tla_lib=tla_lib,
        java_bin=java_bin,
        env=source,
    )


def _create_short_socket_dir(env: Mapping[str, str] | None = None) -> Path:
    candidates: list[str] = []
    source = os.environ if env is None else env
    env_tmp = source.get("TMPDIR", "").strip()
    if env_tmp and len(os.fsencode(env_tmp)) <= 70 and Path(env_tmp).is_dir():
        candidates.append(env_tmp)
    sys_tmp = tempfile.gettempdir()
    if sys_tmp not in candidates and len(os.fsencode(sys_tmp)) <= 70 and Path(sys_tmp).is_dir():
        candidates.append(sys_tmp)
    if sys.platform.startswith("linux") and "/tmp" not in candidates and Path("/tmp").is_dir():
        candidates.append("/tmp")
    for base in candidates:
        cand = Path(tempfile.mkdtemp(prefix="agy-tlc-", dir=base))
        if len(os.fsencode(cand / "tlc.sock")) <= MAX_UNIX_SOCKET_BYTES:
            return cand
        rmtree_force(cand, ignore_errors=True)
    return Path(tempfile.mkdtemp(prefix="agy-tlc-"))


class TlcWorkerClient:
    def __init__(
        self,
        *,
        jar_path: Path,
        socket_path: Path | None = None,
        max_requests: int | None = None,
        parent_pid: int | None = None,
        idle_seconds: int | None = None,
        cache_dir: Path | None = None,
        java_bin: str | None = None,
        javac_bin: str | None = None,
        auto_start: bool = True,
        platform: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.jar_path = jar_path
        self.max_requests = max_requests
        self.parent_pid = os.getpid() if parent_pid is None else parent_pid
        self.idle_seconds = idle_seconds
        self.cache_dir = cache_dir
        self.java_bin = java_bin
        self.javac_bin = javac_bin
        self.auto_start = auto_start
        self.platform = platform
        self.env = env
        self._owned_dir: Path | None = None
        if socket_path is None:
            if sys.platform.startswith("linux") and is_worker_supported(platform=platform, env=env):
                try:
                    self._owned_dir = _create_short_socket_dir(env=env)
                    self.socket_path: Path | None = self._owned_dir / "tlc.sock"
                    self.pid_file: Path | None = self._owned_dir / "worker.pid"
                except OSError:
                    self._owned_dir = None
                    self.socket_path = None
                    self.pid_file = None
            else:
                self.socket_path = None
                self.pid_file = None
        else:
            self.socket_path = socket_path
            self.pid_file = None
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def __enter__(self) -> TlcWorkerClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def run_tlc(
        self,
        *,
        cwd: Path,
        tmpdir: Path,
        tlc_args: Sequence[str],
        tla_lib: Path | None = None,
        fallback_to_cold: bool = True,
        request_timeout: float = 300.0,
        platform: str | None = None,
    ) -> TlcRunResult:
        if self._closed:
            raise WorkerUnavailableError("TlcWorkerClient is already closed")
        effective_platform = self.platform if platform is None else platform
        try:
            if self.socket_path is None:
                raise WorkerUnavailableError(
                    "warm TLC worker disabled on this platform or CI environment"
                )
            return run_tlc_via_worker(
                socket_path=self.socket_path,
                jar_path=self.jar_path,
                cwd=cwd,
                tmpdir=tmpdir,
                tlc_args=tlc_args,
                tla_lib=tla_lib,
                auto_start=self.auto_start,
                max_requests=self.max_requests,
                parent_pid=self.parent_pid,
                idle_seconds=self.idle_seconds,
                pid_file=self.pid_file,
                cache_dir=self.cache_dir,
                java_bin=self.java_bin,
                javac_bin=self.javac_bin,
                request_timeout=request_timeout,
                platform=effective_platform,
                env=self.env,
            )
        except (WorkerUnavailableError, OSError, subprocess.SubprocessError):
            if not fallback_to_cold:
                raise
            return run_tlc_cold(
                jar_path=self.jar_path,
                cwd=cwd,
                tmpdir=tmpdir,
                tlc_args=tlc_args,
                tla_lib=tla_lib,
                java_bin=self.java_bin,
                env=self.env,
            )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.socket_path is not None:
                stop_worker(self.socket_path, pid_file=self.pid_file)
        finally:
            if self._owned_dir is not None:
                rmtree_force(self._owned_dir, ignore_errors=True)


def _parse_cli(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Opt-in warm FormalBatchRunner client")
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", help="Compile if needed and start warm JVM worker")
    p_start.add_argument("--socket", type=Path, required=True)
    p_start.add_argument("--jar", type=Path, default=None)
    p_start.add_argument("--pid-file", type=Path, default=None)
    p_start.add_argument("--parent-pid", type=int, default=None)
    p_start.add_argument("--max-requests", type=int, default=None)
    p_start.add_argument("--idle-seconds", type=int, default=None)

    p_stop = sub.add_parser("stop", help="Stop warm JVM worker and remove socket files")
    p_stop.add_argument("--socket", type=Path, required=True)
    p_stop.add_argument("--pid-file", type=Path, default=None)

    p_ping = sub.add_parser("ping", help="Check whether warm JVM worker is alive")
    p_ping.add_argument("--socket", type=Path, required=True)

    p_run = sub.add_parser("run", help="Run a TLC command via warm JVM worker")
    p_run.add_argument("--socket", type=Path, required=True)
    p_run.add_argument("--jar", type=Path, required=True)
    p_run.add_argument("--cwd", type=Path, required=True)
    p_run.add_argument("--tmpdir", type=Path, required=True)
    p_run.add_argument("--tla-lib", type=Path, default=None)
    p_run.add_argument("--managed", action="store_true")
    p_run.add_argument("--pid-file", type=Path, default=None)
    p_run.add_argument("--parent-pid", type=int, default=None)
    p_run.add_argument("tlc_args", nargs=argparse.REMAINDER)

    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_cli(sys.argv[1:] if argv is None else argv)

    if args.command == "start":
        if not is_worker_supported():
            return FALLBACK_EXIT_CODE
        try:
            jar = args.jar if args.jar is not None else resolve_tla_jar()
            pid = start_worker(
                args.socket,
                jar,
                max_requests=args.max_requests,
                parent_pid=args.parent_pid,
                idle_seconds=args.idle_seconds,
                pid_file=args.pid_file,
            )
        except (WorkerUnavailableError, OSError, subprocess.SubprocessError):
            return FALLBACK_EXIT_CODE
        sys.stdout.write(f"{pid}\n")
        return 0

    if args.command == "stop":
        if not sys.platform.startswith("linux"):
            return 0
        stop_worker(args.socket, pid_file=args.pid_file)
        return 0

    if args.command == "ping":
        pong = ping_worker(args.socket)
        if pong is None:
            return 1
        sys.stdout.write(f"{pong[0]} {pong[1]} {pong[2]}\n")
        return 0

    if args.command == "run":
        if not is_worker_supported():
            return FALLBACK_EXIT_CODE
        tlc_args = list(args.tlc_args)
        if tlc_args and tlc_args[0] == "--":
            tlc_args = tlc_args[1:]
        if not tlc_args:
            return FALLBACK_EXIT_CODE
        managed = args.managed or os.environ.get("AGYSTACK_TLC_WORKER_MANAGED", "").strip() == "1"
        pid_file = args.pid_file
        if pid_file is None:
            raw_pf = os.environ.get("AGYSTACK_TLC_WORKER_PID_FILE", "").strip()
            pid_file = Path(raw_pf) if raw_pf else None
        parent_pid = args.parent_pid
        if parent_pid is None:
            raw_ppid = os.environ.get("AGYSTACK_TLC_WORKER_PARENT_PID", "").strip()
            if raw_ppid.isdigit():
                parent_pid = int(raw_ppid)
        try:
            result = run_tlc_via_worker(
                socket_path=args.socket,
                jar_path=args.jar,
                cwd=args.cwd,
                tmpdir=args.tmpdir,
                tlc_args=tlc_args,
                tla_lib=args.tla_lib,
                auto_start=managed,
                pid_file=pid_file,
                parent_pid=parent_pid,
            )
        except (WorkerUnavailableError, OSError, subprocess.SubprocessError):
            return FALLBACK_EXIT_CODE
        sys.stdout.write(result.output)
        sys.stdout.flush()
        return 1 if result.exit_code == FALLBACK_EXIT_CODE else result.exit_code

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
