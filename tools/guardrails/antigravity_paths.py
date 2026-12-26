#!/usr/bin/env python3
"""Canonical Antigravity appDataDir and brain-store path helpers."""

from __future__ import annotations

import os
import posixpath
from collections.abc import Mapping
from pathlib import Path

ANTIGRAVITY_APP_DATA_SUBDIRS: tuple[str, ...] = (
    ".gemini/antigravity",
    ".gemini/antigravity-ide",
    ".gemini/jetski",
)

BRAIN_STORE_MARKERS: tuple[str, ...] = (
    ".gemini/antigravity/brain",
    ".gemini/antigravity-ide/brain",
    ".gemini/jetski/brain",
    ".antigravity/brain",
)


def is_brain_store_path(raw_path: str) -> bool:
    cleaned = raw_path.strip().strip("'\"").replace("\\", "/")
    if not cleaned:
        return False
    normalized = posixpath.normpath(cleaned)
    is_rooted = (
        normalized.startswith("~/")
        or normalized.startswith("/")
        or (len(normalized) >= 3 and normalized[0].isalpha() and normalized[1:3] == ":/")
    )
    if not is_rooted:
        return False
    for marker in BRAIN_STORE_MARKERS:
        if normalized == f"~/{marker}" or normalized.startswith(f"~/{marker}/"):
            return True
        if normalized.endswith(f"/{marker}") or f"/{marker}/" in normalized:
            return True
    return False


def iter_app_data_dirs(
    home: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    source = os.environ if env is None else env
    base_home = Path.home() if home is None else home
    candidates: list[Path] = []
    for key in ("ANTIGRAVITY_APP_DATA_DIR", "APP_DATA_DIR"):
        raw = source.get(key, "").strip()
        if raw:
            candidates.append(Path(raw).expanduser())
    for subdir in ANTIGRAVITY_APP_DATA_SUBDIRS:
        candidates.append(base_home / subdir)
    return candidates


def iter_brain_dirs(
    home: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    source = os.environ if env is None else env
    base_home = Path.home() if home is None else home
    candidates: list[Path] = []
    app_data = source.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if app_data:
        candidates.append(Path(app_data).expanduser() / "brain")
    for marker in BRAIN_STORE_MARKERS[:3]:
        candidates.append(base_home / marker)
    conv_id = source.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    if app_data and conv_id:
        candidates.append(Path(app_data).expanduser() / "brain" / conv_id)
    return candidates
