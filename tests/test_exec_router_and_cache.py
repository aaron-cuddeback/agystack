from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "cloud-swarm" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import action_cache  # noqa: E402
import cloud_worker  # noqa: E402
import exec_router  # noqa: E402
import spot_runner  # noqa: E402
from worker import partner_engine  # noqa: E402


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self, _n: int = -1) -> bytes:
        return self._body if _n < 0 else self._body[:_n]

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


class _RateLimitError(RuntimeError):
    def __init__(self, msg: str, *, status_code: int = 429, headers: dict[str, str] | None = None) -> None:
        super().__init__(msg)
        self.status_code = status_code
        self.headers = headers or {}


def test_allocate_worker_repo_dir_isolates_per_run_and_guards_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_dir = cloud_worker.allocate_worker_repo_dir(
        task_index=2,
        session_id="sess/with spaces",
        work_base=tmp_path,
    )
    assert repo_dir.parent.name == f"run-sess-with-spaces-{os.getpid()}"
    assert repo_dir.name == "repo-task-2"

    # Under pytest without AGYSTACK_WORK_BASE, avoid /workspace and use tempdir.
    monkeypatch.delenv("AGYSTACK_WORK_BASE", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_exec_router_and_cache.py::test_x")
    pytest_dir = cloud_worker.allocate_worker_repo_dir(task_index=0, session_id="s1")
    assert not str(pytest_dir).startswith("/workspace/")

    # Refuse deleting CWD, ancestor of CWD, or /workspace.
    active = tmp_path / "active" / "sub"
    active.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="active working directory or ancestor"):
        cloud_worker._assert_safe_rmtree_target(active, cwd=active)
    with pytest.raises(RuntimeError, match="active working directory or ancestor"):
        cloud_worker._assert_safe_rmtree_target(active.parent, cwd=active)
    with pytest.raises(RuntimeError, match="protected workspace directory"):
        cloud_worker._assert_safe_rmtree_target(Path("/workspace"), cwd=active)

    # Safe sibling directory cleans up normally.
    disposable = tmp_path / "run-disposable" / "repo-task-0"
    disposable.mkdir(parents=True)
    (disposable / "a.txt").write_text("hi", encoding="utf-8")
    cloud_worker._safe_cleanup_repo_dir(disposable, cwd=active)
    assert not disposable.exists()


def test_rate_limit_retry_backoff_retry_after_and_model_fallback() -> None:
    sleeps: list[float] = []
    seen_models: list[str] = []

    def flaky(model: str) -> str:
        seen_models.append(model)
        if model == "gemini-helium":
            hdrs = {"Retry-After": "4"} if len(seen_models) == 1 else {}
            raise _RateLimitError("HTTP 429 RESOURCE_EXHAUSTED", status_code=429, headers=hdrs)
        if model == "gemini-4-hydrogen" and seen_models.count("gemini-4-hydrogen") == 1:
            raise _RateLimitError("HTTP 429 RESOURCE_EXHAUSTED", status_code=429)
        return f"ok:{model}"

    result, effective = partner_engine.call_with_rate_limit_retry(
        flaky,
        primary_model="gemini-helium",
        backoff_schedule=(2.0, 5.0),
        sleep_fn=sleeps.append,
        jitter_fn=lambda: 1.0,
    )
    assert result == "ok:gemini-4-hydrogen"
    assert effective == "gemini-4-hydrogen"
    # Attempt 1 honored Retry-After=4 (> base 2.0), attempt 2 used base 5.0, then fallback to hydrogen retried once at 2.0.
    assert sleeps == [4.0, 5.0, 2.0]
    assert seen_models == [
        "gemini-helium",
        "gemini-helium",
        "gemini-helium",
        "gemini-4-hydrogen",
        "gemini-4-hydrogen",
    ]


def test_rate_limit_retry_falls_back_through_hydrogen_to_carbon() -> None:
    seen: list[str] = []

    def always_429_until_carbon(model: str) -> str:
        seen.append(model)
        if model != "gemini-4-carbon":
            raise _RateLimitError("RESOURCE_EXHAUSTED", status_code=429)
        return "carbon-ok"

    res, effective = partner_engine.call_with_rate_limit_retry(
        always_429_until_carbon,
        primary_model="gemini-helium",
        backoff_schedule=(1.0,),
        sleep_fn=lambda _s: None,
        jitter_fn=lambda: 1.0,
    )
    assert res == "carbon-ok"
    assert effective == "gemini-4-carbon"
    assert seen == [
        "gemini-helium",
        "gemini-helium",
        "gemini-4-hydrogen",
        "gemini-4-hydrogen",
        "gemini-4-carbon",
    ]


def test_openai_compat_auth_gate_and_tool_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert partner_engine.is_openai_compat_model("openai-compat:qwen3-coder")
    assert not partner_engine.is_partner_model("openai-compat:qwen3-coder")
    assert cloud_worker.resolve_use_vertex("openai-compat:qwen3-coder", {"GCP_PROJECT": "p"}) is False

    telemetry_path = tmp_path / "telemetry.json"
    monkeypatch.setenv("AGYSTACK_TELEMETRY_LOG", str(telemetry_path))

    responses = [
        {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call-1",
                                "type": "function",
                                "function": {
                                    "name": "write_file",
                                    "arguments": json.dumps({"path": "hello.txt", "content": "world\n"}),
                                },
                            },
                            {
                                "id": "call-2",
                                "type": "function",
                                "function": {
                                    "name": "run_command",
                                    "arguments": json.dumps({"command": "rm -rf /"}),
                                },
                            },
                        ],
                    }
                }
            ],
            "usage": {
                "prompt_tokens": 120,
                "completion_tokens": 30,
                "prompt_tokens_details": {"cached_tokens": 80},
            },
        },
        {
            "choices": [
                {
                    "message": {
                        "content": "Wrote hello.txt cleanly.\n[STATUS: PASS]",
                    }
                }
            ],
            "usage": {"prompt_tokens": 150, "completion_tokens": 15},
        },
    ]
    req_log: list[dict[str, object]] = []

    def fake_urlopen(req: object, timeout: float = 120) -> _FakeHTTPResponse:
        del timeout
        data = getattr(req, "data", b"{}")
        req_log.append(json.loads(data.decode("utf-8")))
        return _FakeHTTPResponse(json.dumps(responses.pop(0)).encode("utf-8"))

    status, text = partner_engine.execute_openai_compat_agent(
        model="openai-compat:local-coder",
        task_brief="Create hello.txt",
        repo_dir=tmp_path,
        base_url="http://127.0.0.1:8000/v1",
        api_key="test-token",
        urlopen_fn=fake_urlopen,
    )
    assert status == "PASS", text
    assert (tmp_path / "hello.txt").read_text(encoding="utf-8") == "world\n"
    assert req_log[0]["model"] == "local-coder"
    # Second request contains tool outputs including blocked destructive command.
    tool_msgs = [m for m in req_log[1]["messages"] if isinstance(m, dict) and m.get("role") == "tool"]  # type: ignore[index]
    assert any("blocked by safety policy" in str(m.get("content", "")).lower() for m in tool_msgs)
    telemetry = json.loads(telemetry_path.read_text(encoding="utf-8"))
    assert telemetry["cached_tokens"] == 80
    assert telemetry["input_tokens"] == 270


def test_exec_router_calibrated_thresholds_overrides_and_admission_gates() -> None:
    # Under 120s stays local ($0).
    d_local = exec_router.route_workload(
        exec_router.WorkloadSpec(kind="verify", estimated_local_s=85.0, task_count=1, repo_privacy="zero-pii")
    )
    assert d_local.target == "local"
    assert d_local.admitted

    # Parallel fan-out >= 4 -> Cloud Run Jobs.
    d_cr_llm = exec_router.route_workload(
        exec_router.WorkloadSpec(kind="llm-fanout", estimated_local_s=60.0, task_count=8, repo_privacy="zero-pii")
    )
    assert d_cr_llm.target == "cloud-run"
    assert d_cr_llm.cloud_run_profile == "2c-2g-llm"
    assert d_cr_llm.admitted

    d_cr_sweep = exec_router.route_workload(
        exec_router.WorkloadSpec(kind="sweep", estimated_local_s=90.0, task_count=4, repo_privacy="zero-pii")
    )
    assert d_cr_sweep.target == "cloud-run"
    assert d_cr_sweep.cloud_run_profile == "4c-8g-microbatch"

    # Monolithic > 120s -> pre-baked c2d-standard-16 Spot.
    d_spot = exec_router.route_workload(
        exec_router.WorkloadSpec(kind="monolithic", estimated_local_s=550.0, task_count=1, repo_privacy="zero-pii")
    )
    assert d_spot.target == "spot"
    assert d_spot.machine_type == "c2d-standard-16"
    assert d_spot.spot_only is True
    assert d_spot.admitted

    # Restricted repo auto-falls back to local VM even for heavy sweep.
    d_restricted = exec_router.route_workload(
        exec_router.WorkloadSpec(kind="monolithic", estimated_local_s=550.0, task_count=1, repo_privacy="restricted")
    )
    assert d_restricted.target == "local"
    assert d_restricted.admitted
    assert d_restricted.policy_violations

    # Explicit --runtime override honored when zero-pii + within budget, rejected on restricted repo.
    d_override_ok = exec_router.route_workload(
        exec_router.WorkloadSpec(
            kind="verify",
            estimated_local_s=30.0,
            task_count=1,
            repo_privacy="zero-pii",
            skill="/swarm",
            explicit_runtime="spot",
            remaining_budget_usd=50.0,
        )
    )
    assert d_override_ok.target == "spot"
    assert d_override_ok.override_applied is True
    assert d_override_ok.admitted is True
    assert d_override_ok.skill_preserved == "swarm"

    d_override_blocked = exec_router.route_workload(
        exec_router.WorkloadSpec(
            kind="verify",
            estimated_local_s=30.0,
            task_count=1,
            repo_privacy="restricted",
            explicit_runtime="cloud-run",
        )
    )
    assert d_override_blocked.admitted is False
    assert d_override_blocked.policy_violations

    # Direct /cloud-swarm invocation preserved.
    d_cswarm = exec_router.route_workload(
        exec_router.WorkloadSpec(
            kind="llm-fanout",
            estimated_local_s=40.0,
            task_count=2,
            repo_privacy="zero-pii",
            skill="/cloud-swarm",
        )
    )
    assert d_cswarm.target == "cloud-run"
    assert d_cswarm.admitted is True
    assert d_cswarm.skill_preserved == "cloud-swarm"


def test_spot_runner_strict_spot_failover_and_production_image_guard() -> None:
    cfg = spot_runner.SpotBootConfig(
        project_id="test-proj",
        instance_name="waveb-preview-vm",
        image_name="agystack-spot-preview-1",
        zones=("us-central1-a", "us-central1-b"),
    )
    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        if "--zone=us-central1-a" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "ERROR: ZONE_RESOURCE_POOL_EXHAUSTED")
        return subprocess.CompletedProcess(cmd, 0, "[]", "")

    res = spot_runner.boot_spot_instance(
        cfg,
        run_cmd_fn=fake_run,
        gcloud_bin="gcloud",
        environ={"CLOUDSDK_AUTH_ACCESS_TOKEN_FILE": "/tmp/tok"},
    )
    assert res.ok is True
    assert res.zone == "us-central1-b"
    assert res.attempted_zones == ("us-central1-a", "us-central1-b")
    assert res.on_demand_fallback_attempted is False
    for cmd in seen_cmds:
        assert "--provisioning-model=SPOT" in cmd
        assert "--instance-termination-action=DELETE" in cmd
        assert "--boot-disk-auto-delete" in cmd
        assert "--billing-project=test-proj" in cmd

    # All zones exhausted must fail closed with zero On-Demand fallback.
    res_exhausted = spot_runner.boot_spot_instance(
        cfg,
        run_cmd_fn=lambda cmd: subprocess.CompletedProcess(cmd, 1, "", "ZONE_RESOURCE_POOL_EXHAUSTED"),
        gcloud_bin="gcloud",
    )
    assert res_exhausted.ok is False
    assert res_exhausted.on_demand_fallback_attempted is False
    assert "On-Demand fallback forbidden" in (res_exhausted.error or "")

    # Refuse accidental overwrite of production image without explicit opt-in.
    with pytest.raises(ValueError, match="Refusing to overwrite production image"):
        spot_runner.build_image_create_command(
            "test-proj",
            spot_runner.PRODUCTION_IMAGE_NAME,
            "src-disk",
            "us-central1-a",
        )

    startup = spot_runner.build_overlayfs_and_watchdog_startup_script(idle_timeout_s=300)
    assert "volatile" in startup
    assert "agystack-idle-self-delete.timer" in startup
    assert 'IDLE_LIMIT="300"' in startup


def test_action_cache_hermetic_key_cas_412_tamper_and_ci_refusal(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text("x = 1\n", encoding="utf-8")
    spec1 = action_cache.build_action_key(["pytest", "-q"], root=tmp_path, tool_digests={"pytest": "9.1.1"})
    spec2 = action_cache.build_action_key(["pytest", "-q"], root=tmp_path, tool_digests={"pytest": "9.1.1"})
    assert spec1.digest() == spec2.digest()

    # 1-byte edit invalidates key.
    (tmp_path / "mod.py").write_text("x = 2\n", encoding="utf-8")
    spec3 = action_cache.build_action_key(["pytest", "-q"], root=tmp_path, tool_digests={"pytest": "9.1.1"})
    assert spec3.digest() != spec1.digest()

    # Tool digest bump invalidates key.
    spec4 = action_cache.build_action_key(["pytest", "-q"], root=tmp_path, tool_digests={"pytest": "9.1.2"})
    assert spec4.digest() != spec3.digest()

    # Trust boundary refusal under CI or --strict-uncached (Decision D6).
    with pytest.raises(action_cache.CacheTrustBoundaryError):
        action_cache.enforce_inner_loop_only(environ={"CI": "true"})
    with pytest.raises(action_cache.CacheTrustBoundaryError):
        action_cache.enforce_inner_loop_only(environ={"GITHUB_ACTIONS": "true"})
    with pytest.raises(action_cache.CacheTrustBoundaryError):
        action_cache.enforce_inner_loop_only(strict_uncached=True, environ={})

    # In-memory GCS CAS round-trip: 200 put -> 412 dup -> 200 get -> tamper rejection.
    store: dict[str, bytes] = {}

    def fake_urlopen(req: urllib.request.Request, timeout: float = 15.0) -> _FakeHTTPResponse:
        del timeout
        url = req.full_url
        method = req.get_method()
        assert req.get_header("X-goog-user-project") == "proj-cas"
        if method == "POST":
            assert "ifGenerationMatch=0" in url
            name = url.split("name=", 1)[1].split("&", 1)[0]
            if name in store:
                raise urllib.error.HTTPError(url, 412, "Precondition Failed", {}, io.BytesIO(b"exists"))
            store[name] = req.data or b""
            return _FakeHTTPResponse(b'{"name":"ok"}')
        if method == "GET":
            name = url.split("/o/", 1)[1].split("?", 1)[0]
            if name not in store:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"missing"))
            return _FakeHTTPResponse(store[name])
        raise AssertionError(f"unexpected method {method}")

    cache = action_cache.GCSActionCache(
        "gs://my-bucket",
        project_id="proj-cas",
        token_fn=lambda: "tok-123",
        urlopen_fn=fake_urlopen,
    )
    key = spec3.digest()
    clean_env: dict[str, str] = {}
    assert cache.get(key, environ=clean_env) is None
    res = action_cache.make_result(key, 0, "10 passed\n", "", 1.25)
    assert cache.put(res, environ=clean_env) == "created"
    assert cache.put(res, environ=clean_env) == "exists"
    fetched = cache.get(key, environ=clean_env)
    assert fetched is not None
    assert fetched.stdout == "10 passed\n"
    assert fetched.returncode == 0

    # Tampering stored payload fails closed (returns None).
    stored_name = next(iter(store))
    tampered = json.loads(store[stored_name].decode("utf-8"))
    tampered["payload_sha256"] = "0" * 64
    store[stored_name] = json.dumps(tampered).encode("utf-8")
    assert cache.get(key, environ=clean_env) is None


def test_worker_dockerfile_and_requirements_tools_pin_wave_b_tools() -> None:
    req_text = (SCRIPTS_DIR / "requirements-tools.txt").read_text(encoding="utf-8")
    for pkg in ("pytest==", "pytest-xdist==", "coverage==", "mypy==", "pyyaml==", "cryptography==", "ruff=="):
        assert pkg in req_text, f"Missing pinned {pkg} in requirements-tools.txt"
    assert "--hash=sha256:" in req_text

    dockerfile_text = (SCRIPTS_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "ESLINT_VERSION=" in dockerfile_text
    assert "eslint@${ESLINT_VERSION}" in dockerfile_text
    for script in ("exec_router.py", "spot_runner.py", "action_cache.py"):
        assert f"COPY {script} /app/{script}" in dockerfile_text


def test_action_cache_imports_from_shallow_container_app_dir(tmp_path: Path) -> None:
    """Importing /app/action_cache.py in Docker must not raise IndexError on parents[2]."""
    import importlib.util
    import shutil

    shallow_dir = tmp_path / "app"
    shallow_dir.mkdir()
    copied = shallow_dir / "action_cache.py"
    shutil.copy2(SCRIPTS_DIR / "action_cache.py", copied)
    # Simulate container depth (/app/action_cache.py has only 1 parent: '/').
    script_text = copied.read_text(encoding="utf-8").replace(
        "SCRIPT_DIR = Path(__file__).resolve().parent",
        "SCRIPT_DIR = Path('/app')",
    )
    copied.write_text(script_text, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("action_cache_shallow", copied)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        assert mod.REPO_ROOT == Path("/app")
    finally:
        sys.modules.pop(spec.name, None)


def test_pro_audit_security_and_validation_regressions(tmp_path: Path) -> None:
    # 1. exec_router rejects NaN/inf/negative duration and spend inputs.
    for bad_spec in (
        exec_router.WorkloadSpec(
            kind="monolithic", estimated_local_s=500.0, repo_privacy="zero-pii", estimated_run_usd=float("nan"), remaining_budget_usd=1.0
        ),
        exec_router.WorkloadSpec(
            kind="monolithic", estimated_local_s=500.0, repo_privacy="zero-pii", estimated_run_usd=-5.0, remaining_budget_usd=0.0
        ),
        exec_router.WorkloadSpec(
            kind="verify", estimated_local_s=float("nan"), repo_privacy="zero-pii"
        ),
        exec_router.WorkloadSpec(
            kind="monolithic", estimated_local_s=500.0, repo_privacy="zero-pii", remaining_budget_usd=float("nan")
        ),
    ):
        with pytest.raises(ValueError):
            exec_router.route_workload(bad_spec)

    # 2. spot_runner.delete_spot_instance refuses broad non-instance "not found" errors.
    assert (
        spot_runner.delete_spot_instance(
            "test-proj",
            "waveb-preview-vm",
            "us-central1-a",
            run_cmd_fn=lambda cmd: subprocess.CompletedProcess(cmd, 1, "", "gcloud: command not found"),
            gcloud_bin="gcloud",
        )
        is False
    )
    assert (
        spot_runner.delete_spot_instance(
            "test-proj",
            "waveb-preview-vm",
            "us-central1-a",
            run_cmd_fn=lambda cmd: subprocess.CompletedProcess(cmd, 1, "", "ERROR: Project 'test-proj' not found"),
            gcloud_bin="gcloud",
        )
        is False
    )
    assert (
        spot_runner.delete_spot_instance(
            "test-proj",
            "waveb-preview-vm",
            "us-central1-a",
            run_cmd_fn=lambda cmd: subprocess.CompletedProcess(
                cmd,
                1,
                "",
                "ERROR: (gcloud.compute.instances.delete) The resource 'projects/test-proj/zones/us-central1-a/instances/waveb-preview-vm' was not found",
            ),
            gcloud_bin="gcloud",
        )
        is True
    )

    # 3. action_cache rejects in-root symlinks BEFORE .resolve() and rejects malformed bucket names.
    real_file = tmp_path / "real.py"
    real_file.write_text("x = 1\n", encoding="utf-8")
    link_file = tmp_path / "alias.py"
    try:
        link_file.symlink_to(real_file)
    except OSError:
        pass
    else:
        with pytest.raises(ValueError, match="symlink/junction"):
            action_cache.hash_input_tree(tmp_path, ("alias.py",))

    for bad_bucket in ("my-bucket/extra", "my-bucket?foo=1", "bad..bucket", "UPPERCASE", ""):
        with pytest.raises(ValueError, match="Invalid GCS bucket name"):
            action_cache.GCSActionCache(bad_bucket)

    cache = action_cache.GCSActionCache("my-valid-bucket", token_fn=lambda: "tok")
    with pytest.raises(action_cache.CacheTrustBoundaryError):
        cache.delete("abc", environ={"CI": "true"})


def test_spot_runner_metadata_from_file_avoids_comma_splitting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    temp_root = tmp_path / "spot-tmp"
    temp_root.mkdir()
    for env_var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(env_var, str(temp_root))
    monkeypatch.setattr(tempfile, "tempdir", None)

    cfg = spot_runner.SpotBootConfig(
        project_id="test-proj",
        instance_name="waveb-preview-vm",
        image_name="agystack-spot-preview-1",
        zones=("us-central1-a", "us-central1-b"),
    )

    observed_paths: list[Path] = []

    def capture_success(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        assert not any(a == "--metadata" or a.startswith("--metadata=") for a in cmd)
        meta_file_args = [a for a in cmd if a.startswith("--metadata-from-file=startup-script=")]
        assert len(meta_file_args) == 1
        script_path = Path(meta_file_args[0].removeprefix("--metadata-from-file=startup-script="))
        assert script_path.is_file()
        raw = script_path.read_bytes()
        assert b"\r" not in raw
        text = raw.decode("utf-8")
        assert (
            "lowerdir=${LOWER_DIR},upperdir=${TMPFS_ROOT}/upper,workdir=${TMPFS_ROOT}/work,volatile"
            in text
        )
        assert "import json,sys" in text
        observed_paths.append(script_path)
        if "--zone=us-central1-a" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "ZONE_RESOURCE_POOL_EXHAUSTED")
        return subprocess.CompletedProcess(cmd, 0, "[]", "")

    res = spot_runner.boot_spot_instance(cfg, run_cmd_fn=capture_success, gcloud_bin="gcloud")
    assert res.ok is True
    assert len(observed_paths) == 2
    assert all(not p.exists() for p in observed_paths)
    assert list(temp_root.iterdir()) == []

    exhausted_paths: list[Path] = []

    def capture_exhausted(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        meta_file_args = [a for a in cmd if a.startswith("--metadata-from-file=startup-script=")]
        assert len(meta_file_args) == 1
        script_path = Path(meta_file_args[0].removeprefix("--metadata-from-file=startup-script="))
        assert script_path.is_file()
        exhausted_paths.append(script_path)
        return subprocess.CompletedProcess(cmd, 1, "", "ZONE_RESOURCE_POOL_EXHAUSTED")

    res_exhausted = spot_runner.boot_spot_instance(cfg, run_cmd_fn=capture_exhausted, gcloud_bin="gcloud")
    assert res_exhausted.ok is False
    assert len(exhausted_paths) == 2
    assert all(not p.exists() for p in exhausted_paths)
    assert list(temp_root.iterdir()) == []

    def fail_if_called(_cmd: list[str]) -> subprocess.CompletedProcess[str]:
        raise AssertionError("runner must not execute during dry_run")

    res_dry = spot_runner.boot_spot_instance(cfg, run_cmd_fn=fail_if_called, dry_run=True, gcloud_bin="gcloud")
    assert res_dry.ok is True
    assert list(temp_root.iterdir()) == []

    def capture_crash(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        meta_file_args = [a for a in cmd if a.startswith("--metadata-from-file=startup-script=")]
        assert len(meta_file_args) == 1
        assert Path(meta_file_args[0].removeprefix("--metadata-from-file=startup-script=")).is_file()
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        spot_runner.boot_spot_instance(cfg, run_cmd_fn=capture_crash, gcloud_bin="gcloud")
    assert list(temp_root.iterdir()) == []

    custom_raw: list[bytes] = []
    custom_paths: list[Path] = []

    def capture_custom(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        assert not any(a == "--metadata" or a.startswith("--metadata=") for a in cmd)
        meta_file_args = [a for a in cmd if a.startswith("--metadata-from-file=startup-script=")]
        assert len(meta_file_args) == 1
        script_path = Path(meta_file_args[0].removeprefix("--metadata-from-file=startup-script="))
        assert script_path.is_file()
        custom_paths.append(script_path)
        custom_raw.append(script_path.read_bytes())
        return subprocess.CompletedProcess(cmd, 0, "[]", "")

    res_custom = spot_runner.boot_spot_instance(
        cfg,
        run_cmd_fn=capture_custom,
        startup_script="#!/usr/bin/env bash\r\necho a,b,c\r\n",
        gcloud_bin="gcloud",
    )
    assert res_custom.ok is True
    assert custom_raw == [b"#!/usr/bin/env bash\necho a,b,c\n"]
    assert all(not p.exists() for p in custom_paths)
    assert list(temp_root.iterdir()) == []

    valid_script = tmp_path / "startup.sh"
    valid_script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

    for script_arg in (valid_script, str(valid_script)):
        cmd = spot_runner.build_spot_create_command(
            cfg,
            zone="us-central1-a",
            startup_script_file=script_arg,
            gcloud_bin="gcloud",
        )
        assert f"--metadata-from-file=startup-script={valid_script}" in cmd
        assert not any(a == "--metadata" or a.startswith("--metadata=") for a in cmd)

    with pytest.raises(TypeError):
        spot_runner.build_spot_create_command(cfg, zone="us-central1-a", gcloud_bin="gcloud")  # type: ignore[call-arg]

    with pytest.raises(TypeError):
        spot_runner.build_spot_create_command(
            cfg,
            zone="us-central1-a",
            startup_script="echo inline",  # type: ignore[call-arg]
            gcloud_bin="gcloud",
        )

    for bad_path in ("", "   ", "/tmp/a,b.sh", "/tmp/a\nb.sh", "/tmp/a\rb.sh"):
        with pytest.raises(ValueError):
            spot_runner.build_spot_create_command(
                cfg,
                zone="us-central1-a",
                startup_script_file=bad_path,
                gcloud_bin="gcloud",
            )

    link_path = tmp_path / "startup-link.sh"
    try:
        link_path.symlink_to(valid_script)
    except OSError:
        pass
    else:
        with pytest.raises(ValueError):
            spot_runner.build_spot_create_command(
                cfg,
                zone="us-central1-a",
                startup_script_file=link_path,
                gcloud_bin="gcloud",
            )


def test_resolve_gcp_access_token_metadata_fallback_without_gcloud(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str | None]] = []

    class _StatusResp(_FakeHTTPResponse):
        status = 200

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 0.0) -> _StatusResp:
        assert timeout == 1.5
        calls.append((req.full_url, req.get_header("Metadata-flavor")))
        return _StatusResp(json.dumps({"access_token": "meta-tok-123"}).encode("utf-8"))

    monkeypatch.setattr(action_cache.shutil, "which", lambda _name: None)
    token = action_cache.resolve_gcp_access_token(environ={}, urlopen_fn=_fake_urlopen)
    assert token == "meta-tok-123"
    assert calls == [
        (
            "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
            "Google",
        )
    ]


def test_resolve_gcp_access_token_offline_skips_metadata_and_missing_gcloud(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail_urlopen(_req: object, timeout: float = 0.0) -> None:
        raise AssertionError(f"metadata server must not be contacted (timeout={timeout})")

    monkeypatch.setattr(action_cache.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="Unable to acquire GCP access token"):
        action_cache.resolve_gcp_access_token(
            environ={"CLOUDSDK_CORE_CHECK_GCE_METADATA": "false"},
            urlopen_fn=_fail_urlopen,
        )


def test_resolve_gcp_access_token_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token_file = tmp_path / "tok.txt"
    token_file.write_text("file-tok\n", encoding="utf-8")

    def _fail_urlopen(_req: object, timeout: float = 0.0) -> None:
        raise AssertionError(f"metadata server must not be contacted (timeout={timeout})")

    monkeypatch.setattr(action_cache.shutil, "which", lambda _name: None)
    assert (
        action_cache.resolve_gcp_access_token(
            environ={
                "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE": str(token_file),
                "GCS_OAUTH_TOKEN": "gcs-tok",
                "GOOGLE_OAUTH_ACCESS_TOKEN": "google-tok",
                "CLOUDSDK_AUTH_ACCESS_TOKEN": "cloudsdk-tok",
                "CLOUDSDK_CORE_CHECK_GCE_METADATA": "false",
            },
            urlopen_fn=_fail_urlopen,
        )
        == "file-tok"
    )
    assert (
        action_cache.resolve_gcp_access_token(
            environ={
                "GCS_OAUTH_TOKEN": "gcs-tok",
                "GOOGLE_OAUTH_ACCESS_TOKEN": "google-tok",
                "CLOUDSDK_AUTH_ACCESS_TOKEN": "cloudsdk-tok",
                "CLOUDSDK_CORE_CHECK_GCE_METADATA": "false",
            },
            urlopen_fn=_fail_urlopen,
        )
        == "gcs-tok"
    )
    assert (
        action_cache.resolve_gcp_access_token(
            environ={
                "GOOGLE_OAUTH_ACCESS_TOKEN": "google-tok",
                "CLOUDSDK_AUTH_ACCESS_TOKEN": "cloudsdk-tok",
                "CLOUDSDK_CORE_CHECK_GCE_METADATA": "false",
            },
            urlopen_fn=_fail_urlopen,
        )
        == "google-tok"
    )
    assert (
        action_cache.resolve_gcp_access_token(
            environ={
                "CLOUDSDK_AUTH_ACCESS_TOKEN": "cloudsdk-tok",
                "CLOUDSDK_CORE_CHECK_GCE_METADATA": "false",
            },
            urlopen_fn=_fail_urlopen,
        )
        == "cloudsdk-tok"
    )


def test_gcs_action_cache_forwards_environ_to_token_resolver() -> None:
    seen_auth: list[str] = []
    cached = action_cache.make_result("env-key-" + "b" * 56, 0, "ok\n", "", 0.01)

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 0.0) -> _FakeHTTPResponse:
        seen_auth.append(req.get_header("Authorization") or "")
        if req.get_method() == "GET":
            return _FakeHTTPResponse(cached.to_envelope_bytes())
        return _FakeHTTPResponse(b"{}")

    client = action_cache.GCSActionCache(bucket="test-bkt", urlopen_fn=_fake_urlopen)
    env = {"GCS_OAUTH_TOKEN": "env-override-tok", "CLOUDSDK_CORE_CHECK_GCE_METADATA": "false"}
    assert client.put(cached, environ=env) == "created"
    got = client.get(cached.key, environ=env)
    assert got is not None and got.stdout == "ok\n"
    assert client.delete(cached.key, environ=env) is True
    assert seen_auth == [
        "Bearer env-override-tok",
        "Bearer env-override-tok",
        "Bearer env-override-tok",
    ]

