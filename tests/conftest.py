"""Pytest fixtures ensuring deterministic temp directory isolation."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator

import pytest

_TEMP_ENV_KEYS: tuple[str, ...] = ("TMPDIR", "TEMP", "TMP")


@pytest.fixture(autouse=True)
def _reset_tempdir_and_env() -> Iterator[None]:
    saved_env = {key: os.environ.get(key) for key in _TEMP_ENV_KEYS}
    saved_tempdir = tempfile.tempdir
    try:
        yield
    finally:
        for key, prev in saved_env.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        tempfile.tempdir = saved_tempdir
