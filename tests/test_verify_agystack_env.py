"""Regression tests for verify_agystack environment guards and Windows portability."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
VERIFY_SCRIPT = (
    REPO_ROOT / ".agents" / "skills" / "verify-agystack" / "scripts" / "verify_agystack.py"
)


def _load_verify_module():
    spec = importlib.util.spec_from_file_location("verify_agystack_mod", VERIFY_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_guarded_env_forces_cloudsdk_gce_metadata_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_verify_module()
    guard_dir = tmp_path / "guard"
    guard_dir.mkdir()
    net_log = tmp_path / "net.log"
    net_log.write_text("", encoding="utf-8")

    monkeypatch.delenv("CLOUDSDK_CORE_CHECK_GCE_METADATA", raising=False)
    env_default = mod._guarded_env(guard_dir, net_log)
    assert env_default["CLOUDSDK_CORE_CHECK_GCE_METADATA"] == "false"
    assert env_default["CLOUDSDK_CORE_DISABLE_USAGE_REPORTING"] == "true"
    assert env_default["CLOUDSDK_COMPONENT_MANAGER_DISABLE_UPDATE_CHECK"] == "true"

    monkeypatch.setenv("CLOUDSDK_CORE_CHECK_GCE_METADATA", "true")
    monkeypatch.setenv("CLOUDSDK_AUTH_ACCESS_TOKEN", "fake-tok")
    monkeypatch.setenv("CLOUDSDK_AUTH_ACCESS_TOKEN_FILE", "/tmp/fake-tok-file")
    monkeypatch.setenv("CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE", "/tmp/fake-cred.json")
    env_override = mod._guarded_env(guard_dir, net_log)
    assert env_override["CLOUDSDK_CORE_CHECK_GCE_METADATA"] == "false"
    assert "CLOUDSDK_AUTH_ACCESS_TOKEN" not in env_override
    assert "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE" not in env_override
    assert "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE" not in env_override

    env_explicit = mod._guarded_env(guard_dir, net_log, extra={"CLOUDSDK_AUTH_ACCESS_TOKEN": "explicit-ok"})
    assert env_explicit["CLOUDSDK_AUTH_ACCESS_TOKEN"] == "explicit-ok"

    (guard_dir / "sitecustomize.py").write_text(mod.PY_NET_GUARD_CODE, encoding="utf-8")
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, urllib.request; "
            "assert os.environ['CLOUDSDK_CORE_CHECK_GCE_METADATA'] == 'false'; "
            "urllib.request.urlopen('http://169.254.169.254/computeMetadata/v1/')",
        ],
        env=env_override,
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode != 0
    assert "OFFLINE_NETWORK_TRAP" in probe.stderr


def test_verify_agystack_uses_gettempdir_and_handles_nt_mode_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_verify_module()
    custom_tmp = tmp_path / "win-temp"
    custom_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(custom_tmp))
    monkeypatch.setenv("TEMP", str(custom_tmp))
    monkeypatch.setenv("TMP", str(custom_tmp))
    tempfile.tempdir = None

    scratch = mod._scratch_dir_for("demo-win")
    evidence = mod._default_evidence_dir_for("demo-win")
    assert scratch == custom_tmp / "verify-agystack-demo-win"
    assert evidence == custom_tmp / "verify-agystack-evidence-demo-win"

    scratch.mkdir()
    evidence.mkdir()
    (scratch / "run-meta.json").write_text(
        json.dumps(
            {
                "run_id": "demo-win",
                "repo_root": str(REPO_ROOT),
                "head_sha": "0" * 40,
                "branch": "main",
                "evidence_dir": str(evidence),
                "scratch_dir": str(scratch),
                "started_at": "2026-12-17T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    os.chmod(scratch, 0o755)
    monkeypatch.setattr(mod.sys, "platform", "win32")
    loaded_scratch, loaded_meta = mod._load_meta("demo-win")
    assert loaded_scratch == scratch
    assert loaded_meta["run_id"] == "demo-win"


def test_verify_agystack_evicts_foreign_sibling_and_win_compat_modules() -> None:
    saved_modules = dict(sys.modules)
    saved_path = list(sys.path)
    fake_core = types.ModuleType("_verify_drivers_core")
    fake_core.__file__ = "/tmp/foreign/_verify_drivers_core.py"
    fake_swarm_pkg = types.ModuleType("_verify_drivers_swarm_pkg")
    fake_swarm_pkg.__file__ = "/tmp/foreign/_verify_drivers_swarm_pkg.py"
    fake_win_compat = types.ModuleType("tools.guardrails.win_compat")
    fake_win_compat.__file__ = "/tmp/foreign/tools/guardrails/win_compat.py"
    verify_scripts_dir = VERIFY_SCRIPT.parent
    try:
        sys.modules["_verify_drivers_core"] = fake_core
        sys.modules["_verify_drivers_swarm_pkg"] = fake_swarm_pkg
        sys.modules["tools.guardrails.win_compat"] = fake_win_compat
        spec = importlib.util.spec_from_file_location("verify_agystack_foreign_test", VERIFY_SCRIPT)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)

        loaded_core = sys.modules.get("_verify_drivers_core")
        loaded_swarm_pkg = sys.modules.get("_verify_drivers_swarm_pkg")
        loaded_win_compat = sys.modules.get("tools.guardrails.win_compat")
        assert loaded_core is not None and loaded_core is not fake_core
        assert loaded_swarm_pkg is not None and loaded_swarm_pkg is not fake_swarm_pkg
        assert loaded_win_compat is not None and loaded_win_compat is not fake_win_compat
        assert Path(loaded_core.__file__).resolve() == (verify_scripts_dir / "_verify_drivers_core.py").resolve()
        assert Path(loaded_swarm_pkg.__file__).resolve() == (
            verify_scripts_dir / "_verify_drivers_swarm_pkg.py"
        ).resolve()
        assert Path(loaded_win_compat.__file__).resolve() == (
            REPO_ROOT / "tools" / "guardrails" / "win_compat.py"
        ).resolve()
    finally:
        sys.modules.clear()
        sys.modules.update(saved_modules)
        sys.path[:] = saved_path
