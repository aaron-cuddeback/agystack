from __future__ import annotations

import builtins
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import zipfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Literal, TypedDict

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FORMAL_LIB = REPO_ROOT / "formal" / "lib"
FORMAL_MAILBOX = REPO_ROOT / "formal" / "mailbox"
for _dir in (REPO_ROOT, FORMAL_LIB, FORMAL_MAILBOX):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import tla_trace
import tlc_worker_client
import trace_conformance_test
from tools.guardrails.win_compat import rmtree_force

NON_LINUX_SKIP = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Warm AF_UNIX worker is Linux-only",
)


class FormalCheckProof(TypedDict):
    kind: Literal["formal-check"]
    model: str
    status: str
    clean_worktree: bool
    tlc_holds_passed: int
    mutation_checks_passed: int
    trace_checks_passed: int


def _require_non_bool_int(raw: Mapping[str, object], key: str) -> int:
    val = raw.get(key)
    if isinstance(val, bool) or not isinstance(val, int):
        raise TypeError(f"{key} must be an int, got {type(val).__name__}")
    return val


def parse_formal_check_proof(text: str) -> FormalCheckProof:
    loaded: object = json.loads(text)
    if not isinstance(loaded, dict):
        raise TypeError("formal-check proof must be a JSON object")
    kind = loaded.get("kind")
    if kind != "formal-check":
        raise ValueError(f"unexpected proof kind: {kind!r}")
    model = loaded.get("model")
    status = loaded.get("status")
    clean_worktree = loaded.get("clean_worktree")
    if not isinstance(model, str):
        raise TypeError("model must be a str")
    if not isinstance(status, str):
        raise TypeError("status must be a str")
    if not isinstance(clean_worktree, bool):
        raise TypeError("clean_worktree must be a bool")
    return {
        "kind": "formal-check",
        "model": model,
        "status": status,
        "clean_worktree": clean_worktree,
        "tlc_holds_passed": _require_non_bool_int(loaded, "tlc_holds_passed"),
        "mutation_checks_passed": _require_non_bool_int(loaded, "mutation_checks_passed"),
        "trace_checks_passed": _require_non_bool_int(loaded, "trace_checks_passed"),
    }


def _short_sock_dir(tmp_path: Path, prefix: str) -> tuple[Path, bool]:
    if len(os.fsencode(tmp_path / "tlc.sock")) <= tlc_worker_client.MAX_UNIX_SOCKET_BYTES:
        return tmp_path, False
    return Path(tempfile.mkdtemp(prefix=prefix)), True


def _find_cached_tla_jar() -> Path | None:
    try:
        return tlc_worker_client.resolve_tla_jar()
    except tlc_worker_client.WorkerUnavailableError:
        return None


CACHED_TLA_JAR = _find_cached_tla_jar()


def _proc_matches_arg(needle: str) -> list[int]:
    pids: list[int] = []
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return pids
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().decode("utf-8", errors="replace")
        except OSError:
            continue
        if "FormalBatchRunner" in cmdline and needle in cmdline:
            stat_path = entry / "stat"
            try:
                stat_text = stat_path.read_text(encoding="utf-8", errors="replace")
                rparen = stat_text.rfind(")")
                if rparen != -1 and stat_text[rparen + 2 :].split()[0] == "Z":
                    continue
            except OSError:
                continue
            pids.append(int(entry.name))
    return pids


def _build_stub_tla_jar(dest_dir: Path) -> Path:
    src_dir = dest_dir / "stub_src"
    cls_dir = dest_dir / "stub_cls"
    (src_dir / "util").mkdir(parents=True, exist_ok=True)
    (src_dir / "tlc2" / "output").mkdir(parents=True, exist_ok=True)
    cls_dir.mkdir(parents=True, exist_ok=True)

    (src_dir / "util" / "ToolIO.java").write_text(
        """package util;
import java.io.PrintStream;
public class ToolIO {
    public static PrintStream out = System.out;
    public static PrintStream err = System.err;
    private static String userDir = "";
    public static void setUserDir(String dir) { userDir = dir; }
    public static String getUserDir() { return userDir; }
}
""",
        encoding="utf-8",
    )

    (src_dir / "tlc2" / "output" / "EC.java").write_text(
        """package tlc2.output;
public class EC {
    public static class ExitStatus {
        public static int errorConstantToExitStatus(int code) {
            if (code == 2110) {
                return 12;
            }
            return code;
        }
    }
}
""",
        encoding="utf-8",
    )

    (src_dir / "tlc2" / "TLC.java").write_text(
        """package tlc2;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Arrays;
import util.ToolIO;
public class TLC {
    private static int staticInvocations = 0;
    private String[] captured = new String[0];
    private boolean badParams = false;

    public boolean handleParameters(String[] args) {
        this.captured = args == null ? new String[0] : args;
        for (String a : this.captured) {
            if ("--bad-params".equals(a)) {
                ToolIO.err.println("Error: bad parameters");
                this.badParams = true;
                return false;
            }
        }
        return true;
    }

    public int process() {
        staticInvocations++;
        ToolIO.out.println("STATIC_COUNT=" + staticInvocations);
        for (int i = 0; i < captured.length; i++) {
            String a = captured[i];
            if ("--trigger-exit".equals(a) && i + 1 < captured.length) {
                int code = Integer.parseInt(captured[i + 1]);
                ToolIO.out.println("TRIGGERING_EXIT=" + code);
                System.exit(code);
            }
            if ("--throw-oom".equals(a)) {
                throw new OutOfMemoryError("simulated OOM");
            }
            if ("--throw-stackoverflow".equals(a)) {
                throw new StackOverflowError("simulated SOE");
            }
            if ("--throw-wrapped-oom".equals(a)) {
                RuntimeException ex = new RuntimeException("wrapped");
                ex.initCause(new OutOfMemoryError("simulated wrapped OOM"));
                throw ex;
            }
            if ("--throw-suppressed-soe".equals(a)) {
                RuntimeException ex = new RuntimeException("suppressed");
                ex.addSuppressed(new StackOverflowError("simulated suppressed SOE"));
                throw ex;
            }
            if ("--throw-cycle-oom".equals(a)) {
                RuntimeException first = new RuntimeException("cycle-a");
                RuntimeException second = new RuntimeException("cycle-b", first);
                first.initCause(second);
                second.addSuppressed(new OutOfMemoryError("simulated cyclic OOM"));
                throw first;
            }
            if ("--throw-cycle-nonfatal".equals(a)) {
                RuntimeException first = new RuntimeException("cycle-nonfatal-a");
                RuntimeException second = new RuntimeException("cycle-nonfatal-b", first);
                first.initCause(second);
                throw first;
            }
            if ("--touch-file".equals(a) && i + 1 < captured.length) {
                try {
                    Files.writeString(Path.of(captured[++i]), "ready\\n", StandardCharsets.UTF_8);
                } catch (IOException exc) {
                    throw new RuntimeException(exc);
                }
            }
            if ("--sleep-ms".equals(a) && i + 1 < captured.length) {
                long ms = Long.parseLong(captured[++i]);
                try {
                    Thread.sleep(ms);
                } catch (InterruptedException ignored) {
                    Thread.currentThread().interrupt();
                }
            }
            if ("--raw-ec".equals(a) && i + 1 < captured.length) {
                ToolIO.out.println("Error: Invariant StubRule is violated.");
                return Integer.parseInt(captured[i + 1]);
            }
            if ("--echo-env".equals(a)) {
                ToolIO.out.println("USER_DIR=" + ToolIO.getUserDir());
                ToolIO.out.println("TLA_LIB=" + System.getProperty("TLA-Library", ""));
                ToolIO.out.println("TMPDIR=" + System.getProperty("java.io.tmpdir", ""));
                ToolIO.out.println("ARGS=" + String.join("|", Arrays.asList(captured)));
            }
        }
        ToolIO.out.println("Model checking completed. No error has been found.");
        ToolIO.out.println("1 distinct states found.");
        return 0;
    }

    public static void main(String[] args) {
        TLC tlc = new TLC();
        if (!tlc.handleParameters(args)) {
            System.exit(1);
        }
        int raw = tlc.process();
        System.exit(tlc2.output.EC.ExitStatus.errorConstantToExitStatus(raw));
    }
}
""",
        encoding="utf-8",
    )

    javac_res = subprocess.run(
        [
            "javac",
            "-d",
            str(cls_dir),
            str(src_dir / "util" / "ToolIO.java"),
            str(src_dir / "tlc2" / "output" / "EC.java"),
            str(src_dir / "tlc2" / "TLC.java"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert javac_res.returncode == 0, javac_res.stderr

    jar_path = dest_dir / "stub-tla2tools.jar"
    with zipfile.ZipFile(jar_path, "w") as zf:
        for fp in sorted(cls_dir.rglob("*.class")):
            zf.write(fp, fp.relative_to(cls_dir).as_posix())
    return jar_path


@pytest.fixture(scope="module")
def stub_tla_jar(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _build_stub_tla_jar(tmp_path_factory.mktemp("stub-tla-jar"))


def test_policy_flags_default_windows_and_ci_disable_worker(
    tmp_path: Path,
    stub_tla_jar: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert isinstance(tlc_worker_client.resolve_java_executable(), Path)
    assert isinstance(tlc_worker_client.resolve_javac_executable(), Path)

    assert not tlc_worker_client.is_worker_enabled(env={}, platform="linux")
    assert tlc_worker_client.is_worker_enabled(env={"AGYSTACK_TLC_WORKER": "1"}, platform="linux")
    for unsupported_plat in ("win32", "darwin"):
        assert not tlc_worker_client.is_worker_enabled(
            env={"AGYSTACK_TLC_WORKER": "1"}, platform=unsupported_plat
        )
    for ci_val in ("true", "TRUE", "1", "yes"):
        assert not tlc_worker_client.is_worker_enabled(
            env={"AGYSTACK_TLC_WORKER": "1", "CI": ci_val}, platform="linux"
        )

    with tlc_worker_client.TlcWorkerClient(
        jar_path=stub_tla_jar,
        platform="win32",
        env={"AGYSTACK_TLC_WORKER": "1"},
    ) as win_client:
        assert win_client._owned_dir is None
        assert win_client.socket_path is None
        cold_via_client = win_client.run_tlc(
            cwd=tmp_path,
            tmpdir=tmp_path,
            tlc_args=["-workers", "1", "Spec.tla"],
            fallback_to_cold=True,
        )
        assert not cold_via_client.used_worker
        assert cold_via_client.exit_code == 0

    sock_path = tmp_path / "should-not-exist.sock"
    for unsupported_plat in ("win32", "darwin"):
        res = tlc_worker_client.run_tlc(
            jar_path=stub_tla_jar,
            cwd=tmp_path,
            tmpdir=tmp_path,
            tlc_args=["-workers", "1", "Spec.tla"],
            socket_path=sock_path,
            auto_start=True,
            platform=unsupported_plat,
            env={"AGYSTACK_TLC_WORKER": "1"},
        )
        assert not res.used_worker
        assert res.worker_pid is None
        assert res.exit_code == 0
        assert "No error has been found" in res.output
        assert not sock_path.exists()

    ci_res = tlc_worker_client.run_tlc(
        jar_path=stub_tla_jar,
        cwd=tmp_path,
        tmpdir=tmp_path,
        tlc_args=["-workers", "1", "Spec.tla"],
        socket_path=sock_path,
        auto_start=True,
        platform="linux",
        env={"AGYSTACK_TLC_WORKER": "1", "CI": "true"},
    )
    assert not ci_res.used_worker
    assert ci_res.worker_pid is None
    assert ci_res.exit_code == 0
    assert not sock_path.exists()

    monkeypatch.delenv("CI", raising=False)
    kill_calls: list[tuple[int, int]] = []

    def _forbid_kill(pid: int, sig: int) -> None:
        kill_calls.append((pid, sig))
        raise AssertionError(f"os.kill unexpectedly called: ({pid}, {sig})")

    monkeypatch.setattr(tlc_worker_client.os, "kill", _forbid_kill)
    lock_file = tmp_path / "should-not-exist.sock.lock"
    decoy = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdin.read()",
            "FormalBatchRunner",
            str(sock_path),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for non_linux in ("win32", "darwin"):
            monkeypatch.setattr(sys, "platform", non_linux)
            with pytest.raises(tlc_worker_client.WorkerUnavailableError):
                tlc_worker_client.start_worker(
                    sock_path,
                    stub_tla_jar,
                    platform="linux",
                    env={"AGYSTACK_TLC_WORKER": "1"},
                )
            with pytest.raises(tlc_worker_client.WorkerUnavailableError):
                tlc_worker_client.run_tlc_via_worker(
                    socket_path=sock_path,
                    jar_path=stub_tla_jar,
                    cwd=tmp_path,
                    tmpdir=tmp_path,
                    tlc_args=["-workers", "1", "Spec.tla"],
                    platform="linux",
                    env={"AGYSTACK_TLC_WORKER": "1"},
                )
            with tlc_worker_client.TlcWorkerClient(
                jar_path=stub_tla_jar,
                platform="linux",
                socket_path=None,
                env={"AGYSTACK_TLC_WORKER": "1"},
            ) as host_blocked_client:
                assert host_blocked_client.socket_path is None
                assert host_blocked_client._owned_dir is None
            assert tlc_worker_client._pid_alive(os.getpid()) is False
            assert tlc_worker_client._is_worker_process(decoy.pid) is False
            tlc_worker_client._signal_pid(os.getpid(), signal.SIGTERM)
            assert tlc_worker_client.ping_worker(sock_path) is None
            tlc_worker_client.stop_worker(sock_path)
            assert lock_file.exists() is False
            assert (
                tlc_worker_client.main(["stop", "--socket", str(sock_path)])
                == 0
            )
            assert lock_file.exists() is False
            assert (
                tlc_worker_client.main(["ping", "--socket", str(sock_path)])
                == 1
            )
            assert (
                tlc_worker_client.main(
                    [
                        "run",
                        "--socket",
                        str(sock_path),
                        "--jar",
                        str(stub_tla_jar),
                        "--cwd",
                        str(tmp_path),
                        "--tmpdir",
                        str(tmp_path),
                        "--",
                        "Spec.tla",
                    ]
                )
                == tlc_worker_client.FALLBACK_EXIT_CODE
            )
            assert (
                tlc_worker_client.main(["start", "--socket", str(sock_path), "--jar", str(stub_tla_jar)])
                == tlc_worker_client.FALLBACK_EXIT_CODE
            )
            assert kill_calls == []
            assert sock_path.exists() is False

            long_base = tmp_path / f"long-{non_linux}-" / ("segment_" * 10)
            long_base.mkdir(parents=True, exist_ok=True)
            monkeypatch.setattr(tempfile, "gettempdir", lambda b=long_base: str(b))
            mkdtemp_dirs: list[str | None] = []
            orig_mkdtemp = tempfile.mkdtemp

            def _spy_mkdtemp(
                prefix: str = "tmp",
                dir: str | None = None,
                _orig: Callable[..., str] = orig_mkdtemp,
                _target: Path = tmp_path,
                _dirs: list[str | None] = mkdtemp_dirs,
            ) -> str:
                _dirs.append(dir)
                return str(_orig(prefix=prefix, dir=str(_target) if dir is None else dir))

            monkeypatch.setattr(tempfile, "mkdtemp", _spy_mkdtemp)
            fallback_dir = tlc_worker_client._create_short_socket_dir(env={})
            try:
                assert mkdtemp_dirs == [None]
                assert "/tmp" not in mkdtemp_dirs
            finally:
                rmtree_force(fallback_dir, ignore_errors=True)
            monkeypatch.setattr(tempfile, "mkdtemp", orig_mkdtemp)
    finally:
        if decoy.stdin is not None:
            decoy.stdin.close()
        decoy.wait(timeout=5.0)


def test_file_lock_uses_msvcrt_without_fcntl_on_win32(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_calls: list[tuple[int, int, int]] = []

    class _FakeMsvcrt(types.ModuleType):
        LK_LOCK = 1
        LK_UNLCK = 0

        @staticmethod
        def locking(fd: int, mode: int, nbytes: int) -> None:
            lock_calls.append((fd, mode, nbytes))

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", _FakeMsvcrt("msvcrt"))
    monkeypatch.delitem(sys.modules, "fcntl", raising=False)

    orig_import = builtins.__import__

    def _forbid_fcntl(
        name: str,
        globals: Mapping[str, object] | None = None,
        locals: Mapping[str, object] | None = None,
        fromlist: Sequence[str] = (),
        level: int = 0,
    ) -> object:
        if name == "fcntl":
            raise AssertionError("fcntl must not be imported on win32")
        return orig_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _forbid_fcntl)
    lock_path = tmp_path / "win.lock"
    handle = tlc_worker_client._acquire_file_lock(lock_path)
    try:
        assert lock_path.read_bytes() == b"\x00"
    finally:
        tlc_worker_client._release_file_lock(handle)
    assert [mode for _, mode, _ in lock_calls] == [1, 0]


@NON_LINUX_SKIP
def test_tla_trace_dispatches_worker_and_falls_back_cold(
    tmp_path: Path,
    stub_tla_jar: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jar_bytes = stub_tla_jar.read_bytes()
    monkeypatch.setattr(tla_trace, "EXPECTED_TLA_SHA256", hashlib.sha256(jar_bytes).hexdigest())
    monkeypatch.setenv("TLA2TOOLS_JAR", str(stub_tla_jar))
    monkeypatch.delenv("TLA2TOOLS", raising=False)
    monkeypatch.setenv("AGYSTACK_TLC_WORKER", "1")
    monkeypatch.delenv("CI", raising=False)

    forwarded_calls: list[dict[str, object]] = []

    def _fake_run_tlc_via_worker(**kwargs: object) -> tlc_worker_client.TlcRunResult:
        forwarded_calls.append(dict(kwargs))
        return tlc_worker_client.TlcRunResult(
            exit_code=12,
            output="Error: Invariant TraceNotComplete is violated.\n",
            used_worker=True,
            worker_pid=4242,
        )

    sock_path = tmp_path / "trace.sock"
    pid_path = tmp_path / "trace.pid"
    monkeypatch.setenv("AGYSTACK_TLC_WORKER_SOCKET", str(sock_path))
    monkeypatch.delenv("AGYSTACK_TLC_WORKER_MANAGED", raising=False)
    monkeypatch.delenv("AGYSTACK_TLC_WORKER_PID_FILE", raising=False)
    monkeypatch.delenv("AGYSTACK_TLC_WORKER_PARENT_PID", raising=False)
    monkeypatch.setattr(tla_trace.tlc_worker_client, "run_tlc_via_worker", _fake_run_tlc_via_worker)

    ok_warm, out_warm = tla_trace.validate_tla_trace(
        model_dir=tmp_path,
        module_name="Demo",
        constants={},
        steps=[{"action": "Init"}],
    )
    assert ok_warm is True
    assert "TraceNotComplete" in out_warm
    assert len(forwarded_calls) == 1
    first_call = forwarded_calls[0]
    assert first_call["auto_start"] is False
    assert first_call["pid_file"] is None
    assert first_call["parent_pid"] is None

    monkeypatch.setenv("AGYSTACK_TLC_WORKER_MANAGED", "1")
    monkeypatch.setenv("AGYSTACK_TLC_WORKER_PID_FILE", str(pid_path))
    monkeypatch.setenv("AGYSTACK_TLC_WORKER_PARENT_PID", "4242")
    tla_trace.validate_tla_trace(
        model_dir=tmp_path,
        module_name="Demo",
        constants={},
        steps=[{"action": "Init"}],
    )
    assert len(forwarded_calls) == 2
    second_call = forwarded_calls[1]
    assert second_call["auto_start"] is True
    assert second_call["pid_file"] == pid_path
    assert second_call["parent_pid"] == 4242
    assert second_call["socket_path"] == sock_path
    assert second_call["jar_path"] == stub_tla_jar.resolve()
    assert second_call["tla_lib"] == tmp_path
    assert second_call["request_timeout"] == 180.0
    tlc_args = second_call["tlc_args"]
    assert isinstance(tlc_args, list) and tlc_args[:2] == ["-workers", "1"]

    monkeypatch.setenv("AGYSTACK_TLC_WORKER_PARENT_PID", "nope")
    tla_trace.validate_tla_trace(
        model_dir=tmp_path,
        module_name="Demo",
        constants={},
        steps=[{"action": "Init"}],
    )
    assert forwarded_calls[2]["parent_pid"] is None

    for err in (
        tlc_worker_client.WorkerUnavailableError("socket down"),
        OSError("io crash"),
        subprocess.TimeoutExpired(cmd="javac", timeout=60),
    ):
        def _failing_worker(*_args: object, _err: BaseException = err, **_kwargs: object) -> tlc_worker_client.TlcRunResult:
            raise _err

        monkeypatch.setattr(tla_trace.tlc_worker_client, "run_tlc_via_worker", _failing_worker)

        class _FakeProc:
            returncode = 0
            stdout = "Model checking completed. No error has been found."
            stderr = ""

        cold_cmds: list[list[str]] = []

        def _fake_cold_run(
            cmd: list[str], _cmds: list[list[str]] = cold_cmds, **_kwargs: object
        ) -> _FakeProc:
            _cmds.append(cmd)
            return _FakeProc()

        monkeypatch.setattr(tla_trace.subprocess, "run", _fake_cold_run)
        ok_cold, _ = tla_trace.validate_tla_trace(
            model_dir=tmp_path,
            module_name="Demo",
            constants={},
            steps=[{"action": "Init"}],
        )
        assert ok_cold is False
        assert len(cold_cmds) == 1
        assert "tlc2.TLC" in cold_cmds[0]

    monkeypatch.delenv("AGYSTACK_TLC_WORKER_SOCKET", raising=False)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    recorded_clients: list[tlc_worker_client.TlcWorkerClient] = []
    recorded_run_kwargs: list[dict[str, object]] = []
    closed_instances: list[tlc_worker_client.TlcWorkerClient] = []

    class _SpyClient(tlc_worker_client.TlcWorkerClient):
        def __init__(self, *, jar_path: Path, auto_start: bool = True) -> None:
            super().__init__(jar_path=jar_path, auto_start=auto_start)
            recorded_clients.append(self)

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
        ) -> tlc_worker_client.TlcRunResult:
            recorded_run_kwargs.append(
                {
                    "cwd": cwd,
                    "tmpdir": tmpdir,
                    "tlc_args": list(tlc_args),
                    "tla_lib": tla_lib,
                    "fallback_to_cold": fallback_to_cold,
                    "request_timeout": request_timeout,
                    "platform": platform,
                }
            )
            return tlc_worker_client.TlcRunResult(
                exit_code=12,
                output="Error: Invariant TraceNotComplete is violated.\n",
                used_worker=True,
                worker_pid=4242,
            )

        def close(self) -> None:
            closed_instances.append(self)
            super().close()

    monkeypatch.setattr(tla_trace.tlc_worker_client, "TlcWorkerClient", _SpyClient)

    try:
        tla_trace._shutdown_standalone_worker()
        tla_trace.validate_tla_trace(
            model_dir=tmp_path,
            module_name="Demo",
            constants={},
            steps=[{"action": "Init"}],
        )
        tla_trace.validate_tla_trace(
            model_dir=tmp_path,
            module_name="Demo",
            constants={},
            steps=[{"action": "Init"}],
        )
        assert len(recorded_clients) == 1
        assert recorded_clients[0].closed is False
        assert recorded_run_kwargs[0]["fallback_to_cold"] is False
        assert recorded_run_kwargs[0]["tla_lib"] == tmp_path
        assert recorded_run_kwargs[0]["request_timeout"] == 180.0

        recorded_clients[0]._closed = True
        tla_trace.validate_tla_trace(
            model_dir=tmp_path,
            module_name="Demo",
            constants={},
            steps=[{"action": "Init"}],
        )
        assert len(recorded_clients) == 2
        assert closed_instances == [recorded_clients[0]]

        alt_jar = tmp_path / "alt-tla.jar"
        alt_jar.write_bytes(jar_bytes)
        monkeypatch.setattr(tla_trace, "resolve_tla_jar", lambda: alt_jar)
        tla_trace.validate_tla_trace(
            model_dir=tmp_path,
            module_name="Demo",
            constants={},
            steps=[{"action": "Init"}],
        )
        assert len(recorded_clients) == 3
        assert closed_instances == [recorded_clients[0], recorded_clients[1]]
    finally:
        tla_trace._shutdown_standalone_worker()


def test_tla_trace_non_linux_always_uses_cold_java(
    tmp_path: Path,
    stub_tla_jar: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jar_bytes = stub_tla_jar.read_bytes()
    monkeypatch.setattr(tla_trace, "EXPECTED_TLA_SHA256", hashlib.sha256(jar_bytes).hexdigest())
    monkeypatch.setenv("TLA2TOOLS_JAR", str(stub_tla_jar))
    monkeypatch.delenv("TLA2TOOLS", raising=False)
    monkeypatch.setenv("AGYSTACK_TLC_WORKER", "1")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")

    class _FakeProc:
        returncode = 0
        stdout = "Error: Invariant TraceNotComplete is violated."
        stderr = ""

    cold_cmds: list[list[str]] = []

    def _fake_cold_run(cmd: list[str], **kwargs: object) -> _FakeProc:
        cold_cmds.append(cmd)
        return _FakeProc()

    monkeypatch.setattr(tla_trace.subprocess, "run", _fake_cold_run)
    ok, _ = tla_trace.validate_tla_trace(
        model_dir=tmp_path,
        module_name="Demo",
        constants={},
        steps=[{"action": "Init"}],
    )
    assert ok is True
    assert len(cold_cmds) == 1
    assert "tlc2.TLC" in cold_cmds[0]


def test_parse_formal_check_proof_validates_types() -> None:
    valid = parse_formal_check_proof(
        json.dumps(
            {
                "kind": "formal-check",
                "model": "mailbox",
                "status": "PASS",
                "clean_worktree": True,
                "tlc_holds_passed": 1,
                "mutation_checks_passed": 1,
                "trace_checks_passed": 1,
            }
        )
    )
    assert valid["model"] == "mailbox"
    with pytest.raises(TypeError):
        parse_formal_check_proof("[]")
    with pytest.raises(TypeError):
        parse_formal_check_proof(
            json.dumps(
                {
                    "kind": "formal-check",
                    "model": "mailbox",
                    "status": "PASS",
                    "clean_worktree": True,
                    "tlc_holds_passed": True,
                    "mutation_checks_passed": 1,
                    "trace_checks_passed": 1,
                }
            )
        )


def test_resolve_executable_ignores_cwd_binary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_java = tmp_path / "java"
    fake_javac = tmp_path / "javac"
    for fake in (fake_java, fake_javac):
        fake.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        if os.name == "posix":
            os.chmod(fake, 0o755)

    monkeypatch.chdir(tmp_path)
    resolved_java = tlc_worker_client.resolve_java_executable()
    resolved_javac = tlc_worker_client.resolve_javac_executable()
    assert resolved_java.resolve() != fake_java.resolve()
    assert resolved_javac.resolve() != fake_javac.resolve()

    if os.name == "posix":
        assert tlc_worker_client.resolve_java_executable(override=str(fake_java)) == fake_java
        with pytest.raises(tlc_worker_client.WorkerUnavailableError):
            tlc_worker_client.resolve_java_executable(override=str(tmp_path / "missing-java"))


def test_compile_cache_uses_private_dir_and_keeps_repo_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    monkeypatch.setattr(tlc_worker_client.Path, "home", classmethod(lambda cls: fake_home))

    if sys.platform != "win32":
        default_dir = tlc_worker_client.resolve_compile_cache_dir(env={})
        assert default_dir == fake_home / ".cache" / "agystack-tlc-worker"

    local_app_data = tmp_path / "LocalAppData"
    roaming_app_data = tmp_path / "RoamingAppData"
    monkeypatch.setattr(sys, "platform", "win32")
    assert (
        tlc_worker_client.resolve_compile_cache_dir(
            env={"LOCALAPPDATA": str(local_app_data), "APPDATA": str(roaming_app_data)}
        )
        == local_app_data / "agystack-tlc-worker"
    )
    assert (
        tlc_worker_client.resolve_compile_cache_dir(env={"APPDATA": str(roaming_app_data)})
        == roaming_app_data / "agystack-tlc-worker"
    )
    assert (
        tlc_worker_client.resolve_compile_cache_dir(env={"HOME": "/c/msys-ignored"})
        == fake_home / ".cache" / "agystack-tlc-worker"
    )
    monkeypatch.undo()

    xdg = tmp_path / "xdg-cache"
    first_dir = tlc_worker_client.ensure_runner_compiled(env={"XDG_CACHE_HOME": str(xdg)})
    assert first_dir.parent == xdg / "agystack-tlc-worker"
    assert (first_dir / "FormalBatchRunner.class").is_file()
    assert (first_dir / ".compiled.ok").is_file()
    expected_sha256 = hashlib.sha256(tlc_worker_client.RUNNER_JAVA.read_bytes()).hexdigest()
    assert (first_dir / ".compiled.ok").read_text(encoding="utf-8").strip() == expected_sha256
    if os.name == "posix":
        assert stat.S_IMODE(os.lstat(first_dir.parent).st_mode) == 0o700
        assert stat.S_IMODE(os.lstat(first_dir).st_mode) == 0o700

    second_dir = tlc_worker_client.ensure_runner_compiled(env={"XDG_CACHE_HOME": str(xdg)})
    assert second_dir == first_dir
    assert list((REPO_ROOT / "formal").rglob("*.class")) == []


@NON_LINUX_SKIP
def test_compile_cache_rejects_symlink_world_writable_non_owner_and_spoofed_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_sha256 = hashlib.sha256(tlc_worker_client.RUNNER_JAVA.read_bytes()).hexdigest()

    for bad_mode in (0o777, 0o775):
        bad_cache = tmp_path / f"bad-mode-{oct(bad_mode)}"
        bad_cache.mkdir(mode=0o700)
        os.chmod(bad_cache, bad_mode)
        with pytest.raises(tlc_worker_client.WorkerUnavailableError):
            tlc_worker_client.ensure_runner_compiled(cache_dir=bad_cache)

    attacker_dir = tmp_path / "attacker-dir"
    attacker_dir.mkdir(mode=0o700)
    symlink_root = tmp_path / "symlink-cache"
    symlink_root.symlink_to(attacker_dir)
    with pytest.raises(tlc_worker_client.WorkerUnavailableError):
        tlc_worker_client.ensure_runner_compiled(cache_dir=symlink_root)

    xdg_with_symlink_child = tmp_path / "xdg-symlink-child"
    xdg_with_symlink_child.mkdir(mode=0o700)
    (xdg_with_symlink_child / "agystack-tlc-worker").symlink_to(attacker_dir)
    with pytest.raises(tlc_worker_client.WorkerUnavailableError):
        tlc_worker_client.ensure_runner_compiled(
            env={"XDG_CACHE_HOME": str(xdg_with_symlink_child)}
        )

    world_writable_target = tmp_path / "world-writable-target"
    world_writable_target.mkdir(mode=0o700)
    os.chmod(world_writable_target, 0o777)
    untrusted_parent_symlink = tmp_path / "untrusted-xdg-link"
    untrusted_parent_symlink.symlink_to(world_writable_target)
    with pytest.raises(tlc_worker_client.WorkerUnavailableError):
        tlc_worker_client.ensure_runner_compiled(
            env={"XDG_CACHE_HOME": str(untrusted_parent_symlink)}
        )

    trusted_parent_target = tmp_path / "trusted-xdg-target"
    trusted_parent_target.mkdir(mode=0o700)
    trusted_parent_symlink = tmp_path / "trusted-xdg-link"
    trusted_parent_symlink.symlink_to(trusted_parent_target)
    trusted_compiled = tlc_worker_client.ensure_runner_compiled(
        env={"XDG_CACHE_HOME": str(trusted_parent_symlink)}
    )
    assert (trusted_compiled / "FormalBatchRunner.class").is_file()

    foreign_cache = tmp_path / "foreign-cache"
    foreign_cache.mkdir(mode=0o700)
    if os.name != "nt":
        real_uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
        with pytest.raises(tlc_worker_client.WorkerUnavailableError):
            tlc_worker_client.ensure_runner_compiled(cache_dir=foreign_cache)
        monkeypatch.setattr(os, "getuid", lambda: real_uid)

    safe_cache = tmp_path / "safe-cache"
    compiled_dir = tlc_worker_client.ensure_runner_compiled(cache_dir=safe_cache)
    class_file = compiled_dir / "FormalBatchRunner.class"
    marker_file = compiled_dir / ".compiled.ok"
    class_file.write_bytes(b"SPOOFED_BYTECODE")
    marker_file.write_text("spoofed\n", encoding="utf-8")

    with pytest.raises(tlc_worker_client.WorkerUnavailableError):
        tlc_worker_client.ensure_runner_compiled(
            cache_dir=safe_cache,
            javac_bin=str(tmp_path / "missing-javac"),
        )

    rebuilt_dir = tlc_worker_client.ensure_runner_compiled(cache_dir=safe_cache)
    assert rebuilt_dir == compiled_dir
    assert (rebuilt_dir / "FormalBatchRunner.class").read_bytes()[:4] == b"\xca\xfe\xba\xbe"
    assert (rebuilt_dir / ".compiled.ok").read_text(encoding="utf-8").strip() == expected_sha256

    decoy = tmp_path / "decoy.class"
    decoy.write_bytes(b"\xca\xfe\xba\xbe")
    (rebuilt_dir / "FormalBatchRunner.class").unlink()
    (rebuilt_dir / "FormalBatchRunner.class").symlink_to(decoy)
    with pytest.raises(tlc_worker_client.WorkerUnavailableError):
        tlc_worker_client.ensure_runner_compiled(cache_dir=safe_cache)


@NON_LINUX_SKIP
def test_stop_worker_respects_exclusive_lock_and_preserves_lock_file(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)

    sock_path = real_dir / "tlc.sock"
    lock_path = Path(f"{sock_path}.lock")
    ready_path = Path(f"{sock_path}.ready")
    pid_file = real_dir / "worker.pid"

    for target_sock in (sock_path, link_dir / "tlc.sock"):
        ready_path.write_text("99999999\n", encoding="utf-8")
        pid_file.write_text("99999999\n", encoding="utf-8")

        lock_handle = tlc_worker_client._acquire_file_lock(lock_path)
        orig_ino = os.stat(lock_path).st_ino
        finished = threading.Event()

        def _run_stop(sock_arg: Path = target_sock, done: threading.Event = finished) -> None:
            tlc_worker_client.stop_worker(sock_arg, pid_file=pid_file, timeout=1.0)
            done.set()

        stopper = threading.Thread(target=_run_stop, daemon=True)
        stopper.start()
        try:
            assert not finished.wait(timeout=0.25)
            assert ready_path.exists()
            assert pid_file.exists()
            assert lock_path.exists()
        finally:
            tlc_worker_client._release_file_lock(lock_handle)

        stopper.join(timeout=5.0)
        assert finished.is_set()
        assert not ready_path.exists()
        assert not pid_file.exists()
        assert lock_path.exists()
        assert os.stat(lock_path).st_ino == orig_ino

    err_dir = tmp_path / "lock-open-error"
    err_dir.mkdir()
    err_sock = err_dir / "tlc.sock"
    err_ready = Path(f"{err_sock}.ready")
    err_pid = err_dir / "worker.pid"
    err_ready.write_text("99999999\n", encoding="utf-8")
    err_pid.write_text("99999999\n", encoding="utf-8")
    Path(f"{err_sock}.lock").mkdir()
    tlc_worker_client.stop_worker(err_sock, pid_file=err_pid, timeout=1.0)
    assert err_ready.exists()
    assert err_pid.exists()


@NON_LINUX_SKIP
def test_stale_non_worker_pid_is_not_killed(
    tmp_path: Path,
    stub_tla_jar: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "runner-cache"
    clean_env = {k: v for k, v in os.environ.items() if k != "CI"}
    sock_dir, created_dir = _short_sock_dir(tmp_path, f"agy-pid-{os.getpid()}-")
    sock_path = sock_dir / "tlc.sock"
    ready_path = Path(f"{sock_path}.ready")
    pid_file = sock_dir / "worker.pid"
    other_sock = sock_dir / "other.sock"
    decoy = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    other_worker_decoy = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdin.read()",
            "FormalBatchRunner",
            str(other_sock),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for proc in (decoy, other_worker_decoy):
            ready_path.write_text(f"{proc.pid}\n", encoding="utf-8")
            pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
            tlc_worker_client.stop_worker(sock_path, pid_file=pid_file, timeout=1.0)
            assert proc.poll() is None

        ready_path.write_text(f"{decoy.pid}\n", encoding="utf-8")
        pid_file.write_text(f"{other_worker_decoy.pid}\n", encoding="utf-8")
        worker_pid = tlc_worker_client.start_worker(
            sock_path,
            stub_tla_jar,
            pid_file=pid_file,
            parent_pid=os.getpid(),
            cache_dir=cache_dir,
            env=clean_env,
        )
        assert worker_pid not in {decoy.pid, other_worker_decoy.pid}
        assert decoy.poll() is None
        assert other_worker_decoy.poll() is None
        tlc_worker_client.stop_worker(sock_path, pid_file=pid_file)

        monkeypatch.chdir(sock_dir)
        rel_pid = tlc_worker_client.start_worker(
            Path("tlc.sock"),
            stub_tla_jar,
            pid_file=pid_file,
            parent_pid=os.getpid(),
            cache_dir=cache_dir,
            env=clean_env,
        )
        assert tlc_worker_client._is_worker_process(rel_pid, sock_path) is True
        tlc_worker_client.stop_worker(sock_path, pid_file=pid_file)
        assert tlc_worker_client._pid_alive(rel_pid) is False
    finally:
        tlc_worker_client.stop_worker(sock_path, pid_file=pid_file)
        for proc in (decoy, other_worker_decoy):
            if proc.stdin is not None:
                proc.stdin.close()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=5.0)
        if created_dir and sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink(missing_ok=True)
            sock_dir.rmdir()


@NON_LINUX_SKIP
def test_worker_isolation_system_exit_trap_and_exit_status_mapping(
    tmp_path: Path,
    stub_tla_jar: Path,
) -> None:
    cache_dir = tmp_path / "runner-cache"
    tla_lib = tmp_path / "lib_dir"
    req_tmp = tmp_path / "req_tmp"
    tla_lib.mkdir()
    req_tmp.mkdir()

    clean_env = {k: v for k, v in os.environ.items() if k != "CI"}
    with tlc_worker_client.TlcWorkerClient(
        jar_path=stub_tla_jar,
        max_requests=25,
        cache_dir=cache_dir,
        env=clean_env,
    ) as client:
        assert client.socket_path is not None
        sock_marker = str(client.socket_path)
        r1 = client.run_tlc(cwd=tmp_path, tmpdir=req_tmp, tlc_args=["Spec.tla"])
        assert r1.used_worker
        assert r1.exit_code == 0
        assert r1.worker_pid is not None
        assert "STATIC_COUNT=1" in r1.output

        r2 = client.run_tlc(cwd=tmp_path, tmpdir=req_tmp, tlc_args=["Spec.tla"])
        assert r2.used_worker
        assert r2.worker_pid == r1.worker_pid
        assert "STATIC_COUNT=1" in r2.output

        r_exit = client.run_tlc(
            cwd=tmp_path, tmpdir=req_tmp, tlc_args=["--trigger-exit", "12", "Spec.tla"]
        )
        assert r_exit.used_worker
        assert r_exit.exit_code == 12
        assert r_exit.worker_pid == r1.worker_pid
        assert "TRIGGERING_EXIT=12" in r_exit.output

        r_ec = client.run_tlc(cwd=tmp_path, tmpdir=req_tmp, tlc_args=["--raw-ec", "2110", "Spec.tla"])
        assert r_ec.used_worker
        assert r_ec.exit_code == 12
        assert r_ec.worker_pid == r1.worker_pid

        r_bad = client.run_tlc(cwd=tmp_path, tmpdir=req_tmp, tlc_args=["--bad-params"])
        assert r_bad.used_worker
        assert r_bad.exit_code == 1
        assert r_bad.worker_pid == r1.worker_pid

        r_env = client.run_tlc(
            cwd=tmp_path,
            tmpdir=req_tmp,
            tla_lib=tla_lib,
            tlc_args=["--echo-env", "-config", "Rel.cfg", "Rel.tla"],
        )
        assert r_env.used_worker
        assert r_env.exit_code == 0
        assert r_env.worker_pid == r1.worker_pid
        assert f"USER_DIR={tmp_path.resolve()}" in r_env.output
        assert f"TLA_LIB={tla_lib.resolve()}" in r_env.output
        assert f"TMPDIR={req_tmp.resolve()}" in r_env.output
        assert str((tmp_path / "Rel.cfg").resolve()) in r_env.output
        assert str((tmp_path / "Rel.tla").resolve()) in r_env.output

    assert _proc_matches_arg(sock_marker) == []
    assert client.socket_path is not None and not client.socket_path.exists()


@NON_LINUX_SKIP
def test_wrapped_virtual_machine_error_recycles_worker(
    tmp_path: Path,
    stub_tla_jar: Path,
) -> None:
    cache_dir = tmp_path / "runner-cache"
    clean_env = {k: v for k, v in os.environ.items() if k != "CI"}

    with tlc_worker_client.TlcWorkerClient(
        jar_path=stub_tla_jar,
        max_requests=25,
        cache_dir=cache_dir,
        env=clean_env,
    ) as client:
        assert client.socket_path is not None
        sock_marker = str(client.socket_path)
        r_ok = client.run_tlc(
            cwd=tmp_path,
            tmpdir=tmp_path,
            tlc_args=["Spec.tla"],
            fallback_to_cold=False,
        )
        assert r_ok.used_worker and r_ok.exit_code == 0 and not r_ok.recycled
        current_pid = r_ok.worker_pid
        assert current_pid is not None

        r_nonfatal_cycle = client.run_tlc(
            cwd=tmp_path,
            tmpdir=tmp_path,
            tlc_args=["--throw-cycle-nonfatal", "Spec.tla"],
            fallback_to_cold=False,
        )
        assert r_nonfatal_cycle.used_worker
        assert r_nonfatal_cycle.exit_code == 1
        assert r_nonfatal_cycle.worker_pid == current_pid
        assert not r_nonfatal_cycle.recycled

        retired_pids: list[int] = []
        seen_pids: set[int] = {current_pid}
        for flag, expected_err in (
            ("--throw-oom", "OutOfMemoryError"),
            ("--throw-wrapped-oom", "OutOfMemoryError"),
            ("--throw-suppressed-soe", "StackOverflowError"),
            ("--throw-cycle-oom", "OutOfMemoryError"),
        ):
            r_fatal = client.run_tlc(
                cwd=tmp_path,
                tmpdir=tmp_path,
                tlc_args=[flag, "Spec.tla"],
                fallback_to_cold=False,
            )
            assert r_fatal.used_worker
            assert r_fatal.exit_code == 1
            assert r_fatal.worker_pid == current_pid
            assert r_fatal.recycled
            assert expected_err in r_fatal.output
            retired_pids.append(current_pid)

            r_next = client.run_tlc(
                cwd=tmp_path,
                tmpdir=tmp_path,
                tlc_args=["Spec.tla"],
                fallback_to_cold=False,
            )
            assert r_next.used_worker and r_next.exit_code == 0 and not r_next.recycled
            assert r_next.worker_pid is not None
            assert r_next.worker_pid not in seen_pids
            current_pid = r_next.worker_pid
            seen_pids.add(current_pid)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            tlc_worker_client._reap_active_procs()
            if all(not tlc_worker_client._pid_alive(pid) for pid in retired_pids):
                break
            time.sleep(0.05)
        for pid in retired_pids:
            assert not tlc_worker_client._pid_alive(pid)

    assert _proc_matches_arg(sock_marker) == []


@NON_LINUX_SKIP
def test_start_worker_stops_busy_worker_and_java_cleanup_preserves_replacement_socket(
    tmp_path: Path,
    stub_tla_jar: Path,
) -> None:
    cache_dir = tmp_path / "runner-cache"
    clean_env = {k: v for k, v in os.environ.items() if k != "CI"}
    sock_dir, created_dir = _short_sock_dir(tmp_path, f"agy-busy-{os.getpid()}-")
    sock_path = sock_dir / "tlc.sock"
    pid_file = sock_dir / "worker.pid"
    busy_marker = tmp_path / "busy.marker"
    sock2 = sock_dir / "tlc2.sock"
    ready2 = Path(f"{sock2}.ready")
    try:
        pid_a = tlc_worker_client.start_worker(
            sock_path,
            stub_tla_jar,
            pid_file=pid_file,
            parent_pid=os.getpid(),
            cache_dir=cache_dir,
            env=clean_env,
        )

        busy_errors: list[Exception] = []

        def _busy_req() -> None:
            try:
                tlc_worker_client._send_tlc_once(
                    socket_path=sock_path,
                    cwd=tmp_path,
                    tmpdir=tmp_path,
                    tlc_args=[
                        "--touch-file",
                        str(busy_marker),
                        "--sleep-ms",
                        "2500",
                        "Spec.tla",
                    ],
                    tla_lib=None,
                    request_timeout=5.0,
                )
            except tlc_worker_client.WorkerUnavailableError as exc:
                busy_errors.append(exc)

        worker_thread = threading.Thread(target=_busy_req, daemon=True)
        worker_thread.start()
        marker_deadline = time.monotonic() + 5.0
        while time.monotonic() < marker_deadline and not busy_marker.exists():
            time.sleep(0.01)
        assert busy_marker.exists()

        pid_b = tlc_worker_client.start_worker(
            sock_path,
            stub_tla_jar,
            pid_file=pid_file,
            parent_pid=os.getpid(),
            cache_dir=cache_dir,
            env=clean_env,
        )
        worker_thread.join(timeout=5.0)
        assert len(busy_errors) == 1
        assert type(busy_errors[0]) is tlc_worker_client.WorkerUnavailableError
        assert pid_b != pid_a
        assert not tlc_worker_client._pid_alive(pid_a)
        pong = tlc_worker_client.ping_worker(sock_path)
        assert pong is not None and pong[0] == pid_b

        pid_c = tlc_worker_client.start_worker(
            sock2,
            stub_tla_jar,
            parent_pid=os.getpid(),
            cache_dir=cache_dir,
            env=clean_env,
        )
        sock2.unlink()
        sock2.write_text("replacement-socket\n", encoding="utf-8")
        ready2.write_text("99999999\n", encoding="utf-8")
        os.kill(pid_c, signal.SIGTERM)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            tlc_worker_client._reap_active_procs()
            if not tlc_worker_client._pid_alive(pid_c):
                break
            time.sleep(0.05)
        assert not tlc_worker_client._pid_alive(pid_c)
        assert sock2.is_file()
        assert sock2.read_text(encoding="utf-8") == "replacement-socket\n"
        assert ready2.is_file()
        assert ready2.read_text(encoding="utf-8") == "99999999\n"

        sock3 = sock_dir / "tlc3.sock"
        ready3 = Path(f"{sock3}.ready")
        lock3 = Path(f"{sock3}.lock")
        pid_d = tlc_worker_client.start_worker(
            sock3,
            stub_tla_jar,
            parent_pid=os.getpid(),
            cache_dir=cache_dir,
            env=clean_env,
        )
        sock_ino = sock3.lstat().st_ino
        held_lock = tlc_worker_client._acquire_file_lock(lock3)
        try:
            os.kill(pid_d, signal.SIGTERM)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                tlc_worker_client._reap_active_procs()
                if not tlc_worker_client._pid_alive(pid_d):
                    break
                time.sleep(0.05)
            assert tlc_worker_client._pid_alive(pid_d) is False
            assert sock3.exists() is True
            assert sock3.lstat().st_ino == sock_ino
            assert ready3.read_text(encoding="utf-8") == f"{pid_d}\n"
        finally:
            tlc_worker_client._release_file_lock(held_lock)
    finally:
        tlc_worker_client.stop_worker(sock_path, pid_file=pid_file)
        tlc_worker_client.stop_worker(sock2)
        tlc_worker_client.stop_worker(sock_dir / "tlc3.sock")
        if created_dir and sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink(missing_ok=True)
            sock_dir.rmdir()


@NON_LINUX_SKIP
def test_worker_25_request_recycle_changes_pid_and_avoids_oom(
    tmp_path: Path,
    stub_tla_jar: Path,
) -> None:
    cache_dir = tmp_path / "runner-cache"
    clean_env = {k: v for k, v in os.environ.items() if k != "CI"}
    clean_env["AGYSTACK_TLC_WORKER_MAX_REQUESTS"] = "25"

    pids: list[int] = []
    recycled_indices: list[int] = []

    with tlc_worker_client.TlcWorkerClient(
        jar_path=stub_tla_jar,
        cache_dir=cache_dir,
        env=clean_env,
    ) as client:
        assert client.socket_path is not None
        sock_marker = str(client.socket_path)
        for idx in range(60):
            res = client.run_tlc(
                cwd=tmp_path,
                tmpdir=tmp_path,
                tlc_args=[f"Spec_{idx}.tla"],
                fallback_to_cold=False,
            )
            assert res.used_worker
            assert res.exit_code == 0
            assert res.worker_pid is not None
            assert "OutOfMemoryError" not in res.output
            pids.append(res.worker_pid)
            if res.recycled:
                recycled_indices.append(idx)

    assert len(set(pids)) == 3
    assert len(set(pids[:25])) == 1
    assert len(set(pids[25:50])) == 1
    assert len(set(pids[50:60])) == 1
    assert pids[0] != pids[25]
    assert pids[25] != pids[50]
    assert pids[0] != pids[50]
    assert recycled_indices == [24, 49]
    assert _proc_matches_arg(sock_marker) == []


def test_dead_socket_falls_back_to_cold_java(
    tmp_path: Path,
    stub_tla_jar: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CI", raising=False)
    for dead_sock in (
        tmp_path / "nonexistent-parent" / "dead.sock",
        tmp_path / "unbound-dead.sock",
    ):
        res = tlc_worker_client.run_tlc(
            jar_path=stub_tla_jar,
            cwd=tmp_path,
            tmpdir=tmp_path,
            tlc_args=["Spec.tla"],
            env={
                "AGYSTACK_TLC_WORKER": "1",
                "AGYSTACK_TLC_WORKER_SOCKET": str(dead_sock),
            },
        )
        assert not res.used_worker
        assert res.worker_pid is None
        assert res.exit_code == 0
        assert "No error has been found" in res.output
        assert _proc_matches_arg(str(dead_sock)) == []

        cli_rc = tlc_worker_client.main(
            [
                "run",
                "--socket",
                str(dead_sock),
                "--jar",
                str(stub_tla_jar),
                "--cwd",
                str(tmp_path),
                "--tmpdir",
                str(tmp_path),
                "--",
                "Spec.tla",
            ]
        )
        assert cli_rc == tlc_worker_client.FALLBACK_EXIT_CODE


@NON_LINUX_SKIP
def test_parent_pid_watchdog_exits_when_parent_dies(
    tmp_path: Path,
    stub_tla_jar: Path,
) -> None:
    cache_dir = tmp_path / "runner-cache"
    sock_dir, created_dir = _short_sock_dir(tmp_path, f"agy-wd-{os.getpid()}-")
    sock_path = sock_dir / "tlc.sock"
    try:
        clean_env = {k: v for k, v in os.environ.items() if k != "CI"}
        launcher = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import os, sys; from pathlib import Path; "
                    f"sys.path.insert(0, {str(FORMAL_LIB)!r}); "
                    "import tlc_worker_client as twc; "
                    f"pid = twc.start_worker(Path({str(sock_path)!r}), Path({str(stub_tla_jar)!r}), "
                    f"parent_pid=os.getpid(), cache_dir=Path({str(cache_dir)!r})); "
                    "print(pid)"
                ),
            ],
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert launcher.returncode == 0, launcher.stderr
        worker_pid = int(launcher.stdout.strip())
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not tlc_worker_client._pid_alive(worker_pid):
                break
            time.sleep(0.05)
        assert not tlc_worker_client._pid_alive(worker_pid)
        assert _proc_matches_arg(str(sock_path)) == []
    finally:
        tlc_worker_client.stop_worker(sock_path)
        if created_dir and sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink(missing_ok=True)
            sock_dir.rmdir()


@NON_LINUX_SKIP
def test_idle_watchdog_exits_and_removes_socket_when_idle_expires(
    tmp_path: Path,
    stub_tla_jar: Path,
) -> None:
    cache_dir = tmp_path / "runner-cache"
    sock_dir, created_dir = _short_sock_dir(tmp_path, f"agy-idle-{os.getpid()}-")
    sock_path = sock_dir / "tlc.sock"
    ready_path = Path(f"{sock_path}.ready")
    try:
        clean_env = {k: v for k, v in os.environ.items() if k != "CI"}
        worker_pid = tlc_worker_client.start_worker(
            sock_path,
            stub_tla_jar,
            idle_seconds=1,
            parent_pid=os.getpid(),
            cache_dir=cache_dir,
            env=clean_env,
        )
        assert worker_pid > 0
        assert tlc_worker_client._pid_alive(worker_pid)
        assert sock_path.exists()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            tlc_worker_client._reap_active_procs()
            if not tlc_worker_client._pid_alive(worker_pid):
                break
            time.sleep(0.05)
        assert not tlc_worker_client._pid_alive(worker_pid)
        assert not sock_path.exists()
        assert not ready_path.exists()
        assert _proc_matches_arg(str(sock_path)) == []
    finally:
        tlc_worker_client.stop_worker(sock_path)
        if created_dir and sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink(missing_ok=True)
            sock_dir.rmdir()


@NON_LINUX_SKIP
@pytest.mark.skipif(CACHED_TLA_JAR is None, reason="tla2tools-1.7.4.jar not cached locally")
def test_real_tlc_60_requests_recycle_at_25_with_zero_oom(tmp_path: Path) -> None:
    assert CACHED_TLA_JAR is not None
    spec_dir = tmp_path / "tiny_spec"
    spec_dir.mkdir()
    (spec_dir / "TinySpec.tla").write_text(
        """---- MODULE TinySpec ----
VARIABLE x
Init == x = FALSE
Next == x' = ~x
Inv == x \\in BOOLEAN
====
""",
        encoding="utf-8",
    )
    (spec_dir / "TinySpec.cfg").write_text(
        """INIT Init
NEXT Next
INVARIANTS
  Inv
""",
        encoding="utf-8",
    )

    cache_dir = tmp_path / "runner-cache"
    clean_env = {k: v for k, v in os.environ.items() if k != "CI"}
    clean_env["AGYSTACK_TLC_WORKER_MAX_REQUESTS"] = "25"

    pids: list[int] = []
    with tlc_worker_client.TlcWorkerClient(
        jar_path=CACHED_TLA_JAR,
        cache_dir=cache_dir,
        env=clean_env,
    ) as client:
        assert client.socket_path is not None
        sock_marker = str(client.socket_path)
        for idx in range(60):
            run_tmp = tmp_path / f"run_{idx}"
            run_tmp.mkdir()
            res = client.run_tlc(
                cwd=spec_dir,
                tmpdir=run_tmp,
                tlc_args=[
                    "-workers",
                    "1",
                    "-metadir",
                    str(run_tmp / "states"),
                    "-config",
                    "TinySpec.cfg",
                    "TinySpec.tla",
                ],
                fallback_to_cold=False,
            )
            assert res.used_worker
            assert res.exit_code == 0, res.output
            assert "No error has been found" in res.output
            assert "OutOfMemoryError" not in res.output
            assert res.worker_pid is not None
            pids.append(res.worker_pid)

    assert len(set(pids)) == 3
    assert len(set(pids[:25])) == 1
    assert len(set(pids[25:50])) == 1
    assert len(set(pids[50:60])) == 1
    assert _proc_matches_arg(sock_marker) == []


@NON_LINUX_SKIP
@pytest.mark.skipif(CACHED_TLA_JAR is None, reason="tla2tools-1.7.4.jar not cached locally")
def test_standalone_trace_conformance_optin_worker_and_cleanup(tmp_path: Path) -> None:
    assert CACHED_TLA_JAR is not None
    xdg_cache = tmp_path / "xdg-cache"
    work_tmp = tmp_path / "work-tmp"
    work_tmp.mkdir()

    env = {k: v for k, v in os.environ.items() if k not in {"CI", "AGYSTACK_TLC_WORKER_SOCKET"}}
    env["AGYSTACK_TLC_WORKER"] = "1"
    env["TLA2TOOLS_JAR"] = str(CACHED_TLA_JAR)
    env["XDG_CACHE_HOME"] = str(xdg_cache)
    env["TMPDIR"] = str(work_tmp)

    before_pids = set(_proc_matches_arg("FormalBatchRunner"))
    proc = subprocess.run(
        [sys.executable, str(FORMAL_MAILBOX / "trace_conformance_test.py"), "-v"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = proc.stdout + "\n" + proc.stderr
    assert proc.returncode == 0, combined
    assert "OK" in combined
    assert (xdg_cache / "agystack-tlc-worker").is_dir()
    assert set(_proc_matches_arg("FormalBatchRunner")) <= before_pids


@NON_LINUX_SKIP
@pytest.mark.skipif(CACHED_TLA_JAR is None, reason="tla2tools-1.7.4.jar not cached locally")
def test_dead_socket_and_ci_cold_fallback_in_tlc_sh_and_trace_conformance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert CACHED_TLA_JAR is not None
    dead_sock = tmp_path / "missing-dir" / "dead.sock"

    for extra_env in (
        {"AGYSTACK_TLC_WORKER": "1", "AGYSTACK_TLC_WORKER_SOCKET": str(dead_sock)},
        {"AGYSTACK_TLC_WORKER": "1", "CI": "true", "AGYSTACK_TLC_WORKER_SOCKET": str(dead_sock)},
    ):
        env = {k: v for k, v in os.environ.items() if k != "CI"}
        env.update(extra_env)
        env["TLA2TOOLS_JAR"] = str(CACHED_TLA_JAR)
        proc = subprocess.run(
            [
                "sh",
                str(FORMAL_LIB / "tlc.sh"),
                str(FORMAL_MAILBOX),
                "MailboxProtocol",
                "MailboxProtocol-mut-no-cas.cfg",
                "breaks:SteerSeqUnique",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "breaks SteerSeqUnique, as it must" in proc.stdout

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("AGYSTACK_TLC_WORKER", "1")
    monkeypatch.setenv("AGYSTACK_TLC_WORKER_SOCKET", str(dead_sock))
    monkeypatch.delenv("AGYSTACK_TLC_WORKER_MANAGED", raising=False)
    monkeypatch.setenv("TLA2TOOLS_JAR", str(CACHED_TLA_JAR))

    ok, output = trace_conformance_test.validate_tla_trace(
        model_dir=FORMAL_MAILBOX,
        module_name="MailboxProtocol",
        constants=trace_conformance_test.TestMailboxTraceConformance.BASE_CONSTANTS,
        steps=[
            {
                "action": "SendSteer(1)",
                "post": 'inboxSteer\'[1] = "pending"',
            }
        ],
    )
    assert ok, output


@NON_LINUX_SKIP
@pytest.mark.skipif(CACHED_TLA_JAR is None, reason="tla2tools-1.7.4.jar not cached locally")
def test_check_sh_warm_proof_contract_and_sigterm_cleanup(tmp_path: Path) -> None:
    assert CACHED_TLA_JAR is not None
    proof_dir = tmp_path / "proofs"
    work_tmp = tmp_path / "check-tmp"
    xdg_cache = tmp_path / "xdg-cache"
    work_tmp.mkdir()

    env = {k: v for k, v in os.environ.items() if k not in {"CI", "AGYSTACK_TLC_WORKER_SOCKET"}}
    env["AGYSTACK_TLC_WORKER"] = "1"
    env["TLA2TOOLS_JAR"] = str(CACHED_TLA_JAR)
    env["FORMAL_PROOF_DIR"] = str(proof_dir)
    env["TMPDIR"] = str(work_tmp)
    env["XDG_CACHE_HOME"] = str(xdg_cache)

    before_pids = set(_proc_matches_arg("FormalBatchRunner"))
    proc = subprocess.run(
        ["sh", str(FORMAL_MAILBOX / "check.sh")],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "RESULT: PASS" in proc.stdout

    proof_path = proof_dir / "mailbox.proof.json"
    assert proof_path.is_file()
    proof = parse_formal_check_proof(proof_path.read_text(encoding="utf-8"))
    assert proof["kind"] == "formal-check"
    assert proof["model"] == "mailbox"
    assert proof["status"] == "PASS"
    assert isinstance(proof["clean_worktree"], bool)
    assert proof["tlc_holds_passed"] >= 1
    assert proof["mutation_checks_passed"] >= 3
    assert proof["trace_checks_passed"] >= 1
    assert set(_proc_matches_arg("FormalBatchRunner")) <= before_pids

    sig_tmp = tmp_path / "sig-tmp"
    sig_tmp.mkdir()
    sig_env = dict(env)
    sig_env["TMPDIR"] = str(sig_tmp)
    sig_env.pop("FORMAL_PROOF_DIR", None)

    child = subprocess.Popen(
        ["sh", str(FORMAL_MAILBOX / "check.sh")],
        cwd=str(REPO_ROOT),
        env=sig_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        child_pid_arg = str(child.pid)
        deadline = time.monotonic() + 15.0
        saw_worker = False
        while time.monotonic() < deadline and child.poll() is None:
            if _proc_matches_arg(child_pid_arg):
                saw_worker = True
                break
            time.sleep(0.05)
        assert saw_worker, "expected check.sh to launch FormalBatchRunner"
        child.terminate()
        child.wait(timeout=10.0)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5.0)

    cleanup_deadline = time.monotonic() + 5.0
    while time.monotonic() < cleanup_deadline:
        if not _proc_matches_arg(str(child.pid)):
            break
        time.sleep(0.05)
    assert _proc_matches_arg(str(child.pid)) == []


@NON_LINUX_SKIP
@pytest.mark.skipif(CACHED_TLA_JAR is None, reason="tla2tools-1.7.4.jar not cached locally")
def test_shell_scripts_gate_non_linux_and_long_tmpdir(tmp_path: Path) -> None:
    assert CACHED_TLA_JAR is not None
    real_mktemp = shutil.which("mktemp")
    real_python3 = shutil.which("python3")
    assert real_mktemp is not None and real_python3 is not None

    darwin_bin = tmp_path / "darwin-bin"
    darwin_bin.mkdir()
    py_log = tmp_path / "darwin-py.log"
    mktemp_log = tmp_path / "darwin-mktemp.log"
    (darwin_bin / "uname").write_text("#!/bin/sh\necho Darwin\n", encoding="utf-8")
    (darwin_bin / "python3").write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{py_log}"\nexec "{real_python3}" "$@"\n',
        encoding="utf-8",
    )
    (darwin_bin / "mktemp").write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{mktemp_log}"\nexec "{real_mktemp}" "$@"\n',
        encoding="utf-8",
    )
    for tool in ("uname", "python3", "mktemp"):
        os.chmod(darwin_bin / tool, 0o755)

    darwin_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"CI", "AGYSTACK_TLC_WORKER_SOCKET"}
    }
    darwin_env["PATH"] = f"{darwin_bin}:{darwin_env.get('PATH', '')}"
    darwin_env["AGYSTACK_TLC_WORKER"] = "1"
    darwin_env["TLA2TOOLS_JAR"] = str(CACHED_TLA_JAR)

    tlc_env = dict(darwin_env)
    tlc_env["AGYSTACK_TLC_WORKER_SOCKET"] = str(tmp_path / "dead.sock")
    tlc_proc = subprocess.run(
        [
            "sh",
            str(FORMAL_LIB / "tlc.sh"),
            str(FORMAL_MAILBOX),
            "MailboxProtocol",
            "MailboxProtocol-mut-no-cas.cfg",
            "breaks:SteerSeqUnique",
        ],
        cwd=str(REPO_ROOT),
        env=tlc_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert tlc_proc.returncode == 0, tlc_proc.stdout + tlc_proc.stderr
    assert not py_log.exists()

    darwin_tmp = tmp_path / "darwin-tmp"
    darwin_tmp.mkdir()
    check_darwin_env = dict(darwin_env)
    check_darwin_env["TMPDIR"] = str(darwin_tmp)
    check_darwin = subprocess.run(
        ["sh", str(FORMAL_MAILBOX / "check.sh")],
        cwd=str(REPO_ROOT),
        env=check_darwin_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert check_darwin.returncode == 0, check_darwin.stdout + check_darwin.stderr
    assert "RESULT: PASS" in check_darwin.stdout
    assert list(darwin_tmp.glob("agy-tlc.*")) == []
    if py_log.exists():
        assert "tlc_worker_client.py" not in py_log.read_text(encoding="utf-8")

    long_bin = tmp_path / "long-bin"
    long_bin.mkdir()
    long_mktemp_log = tmp_path / "long-mktemp.log"
    (long_bin / "mktemp").write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{long_mktemp_log}"\nexec "{real_mktemp}" "$@"\n',
        encoding="utf-8",
    )
    os.chmod(long_bin / "mktemp", 0o755)

    long_tmp = tmp_path / ("long_tmpdir_segment_" * 4)
    long_tmp.mkdir(parents=True)
    assert len(str(long_tmp)) >= 76
    xdg_cache = tmp_path / "long-xdg"
    long_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"CI", "AGYSTACK_TLC_WORKER_SOCKET"}
    }
    long_env["PATH"] = f"{long_bin}:{long_env.get('PATH', '')}"
    long_env["AGYSTACK_TLC_WORKER"] = "1"
    long_env["TLA2TOOLS_JAR"] = str(CACHED_TLA_JAR)
    long_env["TMPDIR"] = str(long_tmp)
    long_env["XDG_CACHE_HOME"] = str(xdg_cache)

    before_pids = set(_proc_matches_arg("FormalBatchRunner"))
    long_proc = subprocess.run(
        ["sh", str(FORMAL_MAILBOX / "check.sh")],
        cwd=str(REPO_ROOT),
        env=long_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert long_proc.returncode == 0, long_proc.stdout + long_proc.stderr
    assert "RESULT: PASS" in long_proc.stdout
    logged_calls = long_mktemp_log.read_text(encoding="utf-8").splitlines()
    assert "-d" in logged_calls
    assert not any("agy-tlc.XXXXXX" in line for line in logged_calls)
    assert set(_proc_matches_arg("FormalBatchRunner")) <= before_pids


@NON_LINUX_SKIP
def test_acquire_file_lock_releases_thread_lock_when_lockf_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name == "nt":
        return
    import fcntl

    lock_path = tmp_path / "tlc.sock.lock"
    orig_lockf = fcntl.lockf
    calls = {"count": 0}

    def _fail_first_lockf(
        fd: int, cmd: int, length: int = 0, start: int = 0, whence: int = 0
    ) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError("simulated lockf failure")
        orig_lockf(fd, cmd, length, start, whence)

    monkeypatch.setattr(fcntl, "lockf", _fail_first_lockf)
    with pytest.raises(OSError, match="simulated lockf failure"):
        tlc_worker_client._acquire_file_lock(lock_path)

    monkeypatch.setattr(fcntl, "lockf", orig_lockf)
    acquired: list[tlc_worker_client._FileLockHandle] = []

    def _second_acquire() -> None:
        acquired.append(tlc_worker_client._acquire_file_lock(lock_path))

    thread = threading.Thread(target=_second_acquire, daemon=True)
    thread.start()
    thread.join(timeout=2.0)
    assert thread.is_alive() is False
    assert len(acquired) == 1
    tlc_worker_client._release_file_lock(acquired[0])


@NON_LINUX_SKIP
def test_start_worker_rejects_invalid_socket_parent_and_blank_java_tmpdir(
    tmp_path: Path,
    stub_tla_jar: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock_dir = tmp_path / "sock-dir"
    sock_dir.mkdir()
    sock_path = sock_dir / "tlc.sock"
    clean_env = {k: v for k, v in os.environ.items() if k != "CI"}
    orig_resolve = Path.resolve

    def _resolve_oserror(self: Path, strict: bool = False) -> Path:
        if self == sock_dir and strict:
            raise OSError("simulated resolve failure")
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _resolve_oserror)
    with pytest.raises(tlc_worker_client.WorkerUnavailableError) as exc_info:
        tlc_worker_client.start_worker(sock_path, stub_tla_jar, env=clean_env)
    assert isinstance(exc_info.value.__cause__, OSError)

    regular_file = tmp_path / "regular-parent"
    regular_file.write_text("not a dir\n", encoding="utf-8")

    def _resolve_to_file(self: Path, strict: bool = False) -> Path:
        if self == sock_dir and strict:
            return regular_file
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _resolve_to_file)
    with pytest.raises(tlc_worker_client.WorkerUnavailableError):
        tlc_worker_client.start_worker(sock_path, stub_tla_jar, env=clean_env)
    monkeypatch.setattr(Path, "resolve", orig_resolve)

    cache_dir = tmp_path / "runner-cache"
    class_dir = tlc_worker_client.ensure_runner_compiled(cache_dir=cache_dir, env=clean_env)
    java_exe = tlc_worker_client.resolve_java_executable(env=clean_env)
    bad_tmp_proc = subprocess.run(
        [
            str(java_exe),
            "-Djava.io.tmpdir=",
            "-cp",
            str(class_dir),
            "FormalBatchRunner",
            str(sock_path),
            str(stub_tla_jar),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_tmp_proc.returncode == 2
    assert "Missing java.io.tmpdir" in bad_tmp_proc.stderr
    assert sock_path.exists() is False


@NON_LINUX_SKIP
def test_client_crash_and_timeout_always_fall_back_to_cold(
    tmp_path: Path,
    stub_tla_jar: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock_dir, created_dir = _short_sock_dir(tmp_path, f"agy-fb-{os.getpid()}-")
    sock_path = sock_dir / "tlc.sock"
    pid_path = sock_dir / "worker.pid"
    cache_dir = tmp_path / "runner-cache"
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("AGYSTACK_TLC_WORKER", "1")
    monkeypatch.setenv("AGYSTACK_TLC_WORKER_CACHE_DIR", str(cache_dir))

    def _timeout_javac(cmd: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd and Path(cmd[0]).name.startswith("javac"):
            raise subprocess.TimeoutExpired(cmd=list(cmd), timeout=60)
        raise AssertionError(f"unexpected subprocess.run call: {cmd!r}")

    monkeypatch.setattr(tlc_worker_client.subprocess, "run", _timeout_javac)
    with pytest.raises(tlc_worker_client.WorkerUnavailableError):
        tlc_worker_client.ensure_runner_compiled(cache_dir=cache_dir)
    assert (
        tlc_worker_client.main(["start", "--socket", str(sock_path), "--jar", str(stub_tla_jar)])
        == tlc_worker_client.FALLBACK_EXIT_CODE
    )
    assert (
        tlc_worker_client.main(
            [
                "run",
                "--managed",
                "--socket",
                str(sock_path),
                "--jar",
                str(stub_tla_jar),
                "--cwd",
                str(tmp_path),
                "--tmpdir",
                str(tmp_path),
                "--",
                "Spec.tla",
            ]
        )
        == tlc_worker_client.FALLBACK_EXIT_CODE
    )
    monkeypatch.undo()
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("AGYSTACK_TLC_WORKER", "1")
    monkeypatch.setenv("AGYSTACK_TLC_WORKER_CACHE_DIR", str(cache_dir))

    cold_res = tlc_worker_client.run_tlc(
        jar_path=stub_tla_jar,
        cwd=tmp_path,
        tmpdir=tmp_path,
        tlc_args=["-workers", "1", "Spec.tla"],
        socket_path=sock_path,
        auto_start=True,
        cache_dir=cache_dir,
        javac_bin=str(tmp_path / "missing-javac"),
        env={"AGYSTACK_TLC_WORKER": "1"},
    )
    assert cold_res.used_worker is False
    assert cold_res.exit_code == 0

    def _oserror_replace(_src: object, _dst: object) -> None:
        raise OSError("simulated pid-file write failure")

    monkeypatch.setattr(tlc_worker_client.os, "replace", _oserror_replace)
    try:
        with pytest.raises(tlc_worker_client.WorkerUnavailableError):
            tlc_worker_client._write_pid_file(pid_path, 12345)
        with pytest.raises(tlc_worker_client.WorkerUnavailableError):
            tlc_worker_client.start_worker(
                sock_path,
                stub_tla_jar,
                pid_file=pid_path,
                cache_dir=cache_dir,
            )
        assert _proc_matches_arg(str(sock_path)) == []
        assert (
            tlc_worker_client.main(
                [
                    "start",
                    "--socket",
                    str(sock_path),
                    "--jar",
                    str(stub_tla_jar),
                    "--pid-file",
                    str(pid_path),
                ]
            )
            == tlc_worker_client.FALLBACK_EXIT_CODE
        )
        assert _proc_matches_arg(str(sock_path)) == []
    finally:
        monkeypatch.undo()
        tlc_worker_client.stop_worker(sock_path, pid_file=pid_path)
        if created_dir and sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink(missing_ok=True)
            sock_dir.rmdir()


@NON_LINUX_SKIP
@pytest.mark.skipif(CACHED_TLA_JAR is None, reason="tla2tools-1.7.4.jar not cached locally")
def test_tlc_sh_accepts_high_tlc_exit_codes_and_falls_back_on_crash(tmp_path: Path) -> None:
    assert CACHED_TLA_JAR is not None
    fake_bin = tmp_path / "tlc-sh-bin"
    fake_bin.mkdir()
    for code in (150, 255):
        (fake_bin / "python3").write_text(
            f'#!/bin/sh\necho "Error: Invariant SteerSeqUnique is violated."\nexit {code}\n',
            encoding="utf-8",
        )
        os.chmod(fake_bin / "python3", 0o755)
        fake_java = fake_bin / "fail-java"
        fake_java.write_text('#!/bin/sh\necho "unexpected cold fallback" >&2\nexit 99\n', encoding="utf-8")
        os.chmod(fake_java, 0o755)

        high_env = {k: v for k, v in os.environ.items() if k != "CI"}
        high_env["PATH"] = f"{fake_bin}:{high_env.get('PATH', '')}"
        high_env["JAVA"] = str(fake_java)
        high_env["AGYSTACK_TLC_WORKER"] = "1"
        high_env["AGYSTACK_TLC_WORKER_SOCKET"] = str(tmp_path / "unused.sock")
        high_env["TLA2TOOLS_JAR"] = str(CACHED_TLA_JAR)

        high_proc = subprocess.run(
            [
                "sh",
                str(FORMAL_LIB / "tlc.sh"),
                str(FORMAL_MAILBOX),
                "MailboxProtocol",
                "MailboxProtocol-mut-no-cas.cfg",
                "breaks:SteerSeqUnique",
            ],
            cwd=str(REPO_ROOT),
            env=high_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert high_proc.returncode == 0, high_proc.stdout + high_proc.stderr
        assert "breaks SteerSeqUnique, as it must" in high_proc.stdout
        assert "unexpected cold fallback" not in high_proc.stderr

    (fake_bin / "python3").write_text(
        '#!/bin/sh\necho "Traceback (most recent call last):" >&2\necho "RuntimeError: boom" >&2\nexit 1\n',
        encoding="utf-8",
    )
    os.chmod(fake_bin / "python3", 0o755)

    env = {k: v for k, v in os.environ.items() if k != "CI"}
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    env["AGYSTACK_TLC_WORKER"] = "1"
    env["AGYSTACK_TLC_WORKER_SOCKET"] = str(tmp_path / "unused.sock")
    env["TLA2TOOLS_JAR"] = str(CACHED_TLA_JAR)

    proc = subprocess.run(
        [
            "sh",
            str(FORMAL_LIB / "tlc.sh"),
            str(FORMAL_MAILBOX),
            "MailboxProtocol",
            "MailboxProtocol-mut-no-cas.cfg",
            "breaks:SteerSeqUnique",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "breaks SteerSeqUnique, as it must" in proc.stdout


@NON_LINUX_SKIP
def test_tlc_sh_fallback_rejects_bad_worker_outcomes_and_cleans_states(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "fallback-bin"
    fake_bin.mkdir()
    for hasher in ("sha256sum", "shasum"):
        hasher_path = fake_bin / hasher
        hasher_path.write_text(
            '#!/bin/sh\necho "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88  stub.jar"\n',
            encoding="utf-8",
        )
        os.chmod(hasher_path, 0o755)
    dummy_jar = tmp_path / "dummy-tla2tools.jar"
    dummy_jar.write_bytes(b"stub")

    fake_java_ok = fake_bin / "ok-java"
    fake_java_ok.write_text(
        '#!/bin/sh\necho "Error: Invariant SteerSeqUnique is violated."\nexit 0\n',
        encoding="utf-8",
    )
    os.chmod(fake_java_ok, 0o755)

    base_env = {k: v for k, v in os.environ.items() if k != "CI"}
    base_env["PATH"] = f"{fake_bin}:{base_env.get('PATH', '')}"
    base_env["JAVA"] = str(fake_java_ok)
    base_env["AGYSTACK_TLC_WORKER"] = "1"
    base_env["AGYSTACK_TLC_WORKER_SOCKET"] = str(tmp_path / "unused.sock")
    base_env["TLA2TOOLS_JAR"] = str(dummy_jar)

    for worker_rc, worker_stdout in (
        (126, "worker-only"),
        (127, "worker-only"),
        (0, ""),
        (2, "usage: tlc_worker_client.py"),
    ):
        script = (
            f'#!/bin/sh\nprintf "%s\\n" "{worker_stdout}"\nexit {worker_rc}\n'
            if worker_stdout
            else f"#!/bin/sh\nexit {worker_rc}\n"
        )
        (fake_bin / "python3").write_text(script, encoding="utf-8")
        os.chmod(fake_bin / "python3", 0o755)

        proc = subprocess.run(
            [
                "sh",
                str(FORMAL_LIB / "tlc.sh"),
                str(FORMAL_MAILBOX),
                "MailboxProtocol",
                "MailboxProtocol-mut-no-cas.cfg",
                "breaks:SteerSeqUnique",
            ],
            cwd=str(REPO_ROOT),
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"rc={worker_rc} stdout={worker_stdout!r}: {proc.stdout}{proc.stderr}"
        assert "breaks SteerSeqUnique, as it must" in proc.stdout

    (fake_bin / "python3").write_text(
        """#!/bin/sh
tmpdir=""
while [ "$#" -gt 0 ]; do
  if [ "$1" = "--tmpdir" ] && [ "$#" -ge 2 ]; then
    tmpdir="$2"
    shift 2
    continue
  fi
  shift
done
mkdir -p "${tmpdir}/states/poison"
echo "Traceback (most recent call last):" >&2
exit 1
""",
        encoding="utf-8",
    )
    os.chmod(fake_bin / "python3", 0o755)

    clean_check_java = fake_bin / "clean-check-java"
    clean_check_java.write_text(
        """#!/bin/sh
metadir=""
while [ "$#" -gt 0 ]; do
  if [ "$1" = "-metadir" ] && [ "$#" -ge 2 ]; then
    metadir="$2"
    shift 2
    continue
  fi
  shift
done
if [ -n "${metadir}" ] && [ -e "${metadir}" ]; then
  echo "states-not-cleaned"
  exit 99
fi
echo "Error: Invariant SteerSeqUnique is violated."
exit 0
""",
        encoding="utf-8",
    )
    os.chmod(clean_check_java, 0o755)

    clean_env = dict(base_env)
    clean_env["JAVA"] = str(clean_check_java)
    clean_proc = subprocess.run(
        [
            "sh",
            str(FORMAL_LIB / "tlc.sh"),
            str(FORMAL_MAILBOX),
            "MailboxProtocol",
            "MailboxProtocol-mut-no-cas.cfg",
            "breaks:SteerSeqUnique",
        ],
        cwd=str(REPO_ROOT),
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert clean_proc.returncode == 0, clean_proc.stdout + clean_proc.stderr
    assert "breaks SteerSeqUnique, as it must" in clean_proc.stdout
    assert "states-not-cleaned" not in clean_proc.stdout + clean_proc.stderr


@NON_LINUX_SKIP
def test_compile_read_and_mkdtemp_oserrors_fall_back_cleanly(
    tmp_path: Path,
    stub_tla_jar: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock_dir, created_dir = _short_sock_dir(tmp_path, f"agy-oserr-{os.getpid()}-")
    sock_path = sock_dir / "tlc.sock"
    cache_dir = tmp_path / "fresh-cache"
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("AGYSTACK_TLC_WORKER", "1")
    monkeypatch.setenv("AGYSTACK_TLC_WORKER_CACHE_DIR", str(cache_dir))

    orig_read_bytes = Path.read_bytes

    def _failing_read_bytes(self: Path) -> bytes:
        if self == tlc_worker_client.RUNNER_JAVA:
            raise OSError("simulated read error")
        return orig_read_bytes(self)

    try:
        monkeypatch.setattr(Path, "read_bytes", _failing_read_bytes)
        with pytest.raises(tlc_worker_client.WorkerUnavailableError, match="cannot read runner source"):
            tlc_worker_client.ensure_runner_compiled(cache_dir=cache_dir)
        assert (
            tlc_worker_client.main(["start", "--socket", str(sock_path), "--jar", str(stub_tla_jar)])
            == tlc_worker_client.FALLBACK_EXIT_CODE
        )
        assert _proc_matches_arg(str(sock_path)) == []
        monkeypatch.undo()

        monkeypatch.delenv("CI", raising=False)
        monkeypatch.setenv("AGYSTACK_TLC_WORKER", "1")
        monkeypatch.setenv("AGYSTACK_TLC_WORKER_CACHE_DIR", str(cache_dir))

        def _failing_mkdtemp(*_args: object, **_kwargs: object) -> str:
            raise OSError("simulated mkdtemp error")

        monkeypatch.setattr(tlc_worker_client.tempfile, "mkdtemp", _failing_mkdtemp)
        with pytest.raises(tlc_worker_client.WorkerUnavailableError, match="unable to create build dir"):
            tlc_worker_client.ensure_runner_compiled(cache_dir=cache_dir)
        assert (
            tlc_worker_client.main(["start", "--socket", str(sock_path), "--jar", str(stub_tla_jar)])
            == tlc_worker_client.FALLBACK_EXIT_CODE
        )
        assert _proc_matches_arg(str(sock_path)) == []
    finally:
        monkeypatch.undo()
        if created_dir and sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink(missing_ok=True)
            sock_dir.rmdir()


def test_send_tlc_once_unicode_error_becomes_worker_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _DummySocket:
        def __init__(self) -> None:
            self.closed = False
            self.timeout: float | None = None

        def settimeout(self, value: float | None) -> None:
            self.timeout = value

        def sendall(self, data: bytes) -> None:
            raise AssertionError(f"unexpected sendall of {len(data)} bytes")

        def close(self) -> None:
            self.closed = True

    dummy = _DummySocket()

    def _fake_connect_unix(_socket_path: Path, timeout: float = 5.0) -> _DummySocket:
        _ = timeout
        return dummy

    monkeypatch.setattr(tlc_worker_client, "_connect_unix", _fake_connect_unix)
    with pytest.raises(tlc_worker_client.WorkerUnavailableError, match="worker request failed"):
        tlc_worker_client._send_tlc_once(
            socket_path=tmp_path / "dummy.sock",
            cwd=tmp_path,
            tmpdir=tmp_path,
            tlc_args=["\udc80"],
            tla_lib=None,
            request_timeout=5.0,
        )
    assert dummy.closed is True


@NON_LINUX_SKIP
def test_client_short_socket_dir_oserror_leaves_uninitialized_worker(
    stub_tla_jar: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CI", raising=False)

    def _failing_socket_dir(*_args: object, **_kwargs: object) -> Path:
        raise OSError("simulated socket dir error")

    monkeypatch.setattr(tlc_worker_client, "_create_short_socket_dir", _failing_socket_dir)
    with tlc_worker_client.TlcWorkerClient(
        jar_path=stub_tla_jar,
        socket_path=None,
        env={"AGYSTACK_TLC_WORKER": "1"},
    ) as client:
        assert client._owned_dir is None
        assert client.socket_path is None
        assert client.pid_file is None
    assert client.closed is True
