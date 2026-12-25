"""Pytest fixtures ensuring deterministic temp directory isolation."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator

import pytest

_ISOLATED_ENV_KEYS: tuple[str, ...] = (
    "TMPDIR",
    "TEMP",
    "TMP",
    "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE",
    "CLOUDSDK_AUTH_ACCESS_TOKEN",
    "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
)


@pytest.fixture(autouse=True)
def _reset_tempdir_and_env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    basetemp = tmp_path_factory.getbasetemp()
    saved_env = {key: os.environ.get(key) for key in _ISOLATED_ENV_KEYS}
    for key in (
        "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE",
        "CLOUDSDK_AUTH_ACCESS_TOKEN",
        "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
    ):
        os.environ.pop(key, None)
    os.environ["TMPDIR"] = os.environ["TEMP"] = os.environ["TMP"] = str(basetemp)
    saved_tempdir = tempfile.tempdir
    tempfile.tempdir = None
    try:
        yield
    finally:
        for key, prev in saved_env.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        tempfile.tempdir = saved_tempdir
