"""Tests for opt-in warm FormalBatchRunner JVM worker, recycling, and cold fallbacks."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FORMAL_LIB = REPO_ROOT / "formal" / "lib"
FORMAL_MAILBOX = REPO_ROOT / "formal" / "mailbox"
for _dir in (FORMAL_LIB, FORMAL_MAILBOX):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import tlc_worker_client
import trace_conformance_test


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
    assert not tlc_worker_client.is_worker_enabled(env={}, platform="linux")
    assert tlc_worker_client.is_worker_enabled(env={"AGYSTACK_TLC_WORKER": "1"}, platform="linux")
    assert not tlc_worker_client.is_worker_enabled(
        env={"AGYSTACK_TLC_WORKER": "1"}, platform="win32"
    )
    for ci_val in ("true", "TRUE", "1", "yes"):
        assert not tlc_worker_client.is_worker_enabled(
            env={"AGYSTACK_TLC_WORKER": "1", "CI": ci_val}, platform="linux"
        )

    sock_path = tmp_path / "should-not-exist.sock"
    win_res = tlc_worker_client.run_tlc(
        jar_path=stub_tla_jar,
        cwd=tmp_path,
        tmpdir=tmp_path,
        tlc_args=["-workers", "1", "Spec.tla"],
        socket_path=sock_path,
        auto_start=True,
        platform="win32",
        env={"AGYSTACK_TLC_WORKER": "1"},
    )
    assert not win_res.used_worker
    assert win_res.worker_pid is None
    assert win_res.exit_code == 0
    assert "No error has been found" in win_res.output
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

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("CI", raising=False)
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
    assert not sock_path.exists()


def test_compile_cache_uses_xdg_cache_home_and_keeps_repo_clean(tmp_path: Path) -> None:
    xdg = tmp_path / "xdg-cache"
    first_dir = tlc_worker_client.ensure_runner_compiled(env={"XDG_CACHE_HOME": str(xdg)})
    assert first_dir.parent == xdg / "agystack-tlc-worker"
    assert (first_dir / "FormalBatchRunner.class").is_file()
    assert (first_dir / ".compiled.ok").is_file()

    second_dir = tlc_worker_client.ensure_runner_compiled(env={"XDG_CACHE_HOME": str(xdg)})
    assert second_dir == first_dir
    assert list((REPO_ROOT / "formal").rglob("*.class")) == []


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
    assert not client.socket_path.exists()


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


def test_parent_pid_watchdog_exits_when_parent_dies(
    tmp_path: Path,
    stub_tla_jar: Path,
) -> None:
    cache_dir = tmp_path / "runner-cache"
    sock_dir = Path("/tmp") / f"agy-wd-{os.getpid()}-{int(time.time() * 1000) % 100000}"
    sock_dir.mkdir(parents=True, exist_ok=True)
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
        if sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink(missing_ok=True)
            sock_dir.rmdir()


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
        ["sh", str(FORMAL_MAILBOX / "check.sh"), "--allow-open-bugs"],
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
    proof = json.loads(proof_path.read_text(encoding="utf-8"))
    assert proof["kind"] == "formal-check"
    assert proof["model"] == "mailbox"
    assert proof["status"] == "PASS"
    assert isinstance(proof["clean_worktree"], bool)
    assert proof["tlc_holds_passed"] >= 1
    assert proof["mutation_checks_passed"] >= 1
    assert proof["trace_checks_passed"] >= 1
    assert set(_proc_matches_arg("FormalBatchRunner")) <= before_pids

    sig_tmp = tmp_path / "sig-tmp"
    sig_tmp.mkdir()
    sig_env = dict(env)
    sig_env["TMPDIR"] = str(sig_tmp)
    sig_env.pop("FORMAL_PROOF_DIR", None)

    child = subprocess.Popen(
        ["sh", str(FORMAL_MAILBOX / "check.sh"), "--allow-open-bugs"],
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
        os.killpg(child.pid, signal.SIGTERM)
        child.wait(timeout=10.0)
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5.0)

    cleanup_deadline = time.monotonic() + 5.0
    while time.monotonic() < cleanup_deadline:
        if not _proc_matches_arg(str(child.pid)):
            break
        time.sleep(0.05)
    assert _proc_matches_arg(str(child.pid)) == []
