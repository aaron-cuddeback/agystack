from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests import conftest


def test_reset_tempdir_and_env_clears_prewarmed_cache_and_restores(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    before_tmp = tmp_path / "before-direct"
    before_tmp.mkdir()
    custom = tmp_path / "custom-direct"
    custom.mkdir()
    orig_tempdir = tempfile.tempdir
    orig_env = {key: os.environ.get(key) for key in ("TMPDIR", "TEMP", "TMP")}
    try:
        for key in ("TMPDIR", "TEMP", "TMP"):
            os.environ[key] = str(before_tmp)
        tempfile.tempdir = "/stale/prewarmed"
        gen = conftest._reset_tempdir_and_env.__wrapped__(tmp_path_factory)
        next(gen)
        try:
            assert tempfile.tempdir is None
            basetemp = str(tmp_path_factory.getbasetemp())
            assert os.environ["TMPDIR"] == basetemp
            assert os.environ["TEMP"] == basetemp
            assert os.environ["TMP"] == basetemp
            assert Path(basetemp).is_dir()

            os.environ["TMPDIR"] = str(custom)
            os.environ.pop("TEMP", None)
            os.environ.pop("TMP", None)
            assert tempfile.gettempdir() == str(custom)
        finally:
            with pytest.raises(StopIteration):
                next(gen)
        assert tempfile.tempdir == "/stale/prewarmed"
        for key in ("TMPDIR", "TEMP", "TMP"):
            assert os.environ.get(key) == str(before_tmp)
    finally:
        for key, prev in orig_env.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        tempfile.tempdir = orig_tempdir


def test_live_monkeypatch_tmpdir_resolves_without_manual_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom = tmp_path / "custom-live"
    custom.mkdir()
    monkeypatch.setenv("TMPDIR", str(custom))
    monkeypatch.delenv("TEMP", raising=False)
    monkeypatch.delenv("TMP", raising=False)
    assert tempfile.gettempdir() == str(custom)


def test_live_tempdir_cache_does_not_leak_from_prior_test(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    assert tempfile.tempdir is None
    assert tempfile.gettempdir() == os.environ["TMPDIR"]

    leaked = tmp_path / "custom-live-leak"
    leaked.mkdir()

    gen_first = conftest._reset_tempdir_and_env.__wrapped__(tmp_path_factory)
    next(gen_first)
    try:
        os.environ["TMPDIR"] = str(leaked)
        os.environ.pop("TEMP", None)
        os.environ.pop("TMP", None)
        assert tempfile.gettempdir() == str(leaked)
    finally:
        with pytest.raises(StopIteration):
            next(gen_first)

    gen_second = conftest._reset_tempdir_and_env.__wrapped__(tmp_path_factory)
    next(gen_second)
    try:
        assert tempfile.tempdir is None
        resolved = tempfile.gettempdir()
        assert resolved != str(leaked)
        assert leaked.name not in resolved
    finally:
        with pytest.raises(StopIteration):
            next(gen_second)


def test_first_test_in_fresh_process_with_tmp_path_resolves_monkeypatched_tmpdir() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-W",
            "error::DeprecationWarning",
            __file__,
            "-k",
            "test_live_monkeypatch_tmpdir_resolves_without_manual_reset",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "1 passed" in result.stdout
