#!/usr/bin/env python3

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence
from pathlib import Path

TRAILER_COMMIT_RE = re.compile(
    r"^\s*Upstream-Pstack-Commit:\s*([0-9a-fA-F]{7,40})\b",
    re.IGNORECASE | re.MULTILINE,
)


def shas_match(sha_a: str, sha_b: str) -> bool:
    a = sha_a.strip().lower()
    b = sha_b.strip().lower()
    if len(a) < 7 or len(b) < 7:
        return False
    return a.startswith(b) or b.startswith(a)


def display_path(value: str) -> str:
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-8", errors="surrogateescape").decode(
            "utf-8", errors="backslashreplace"
        )


def run_git(
    repo: Path,
    args: Sequence[str],
    *,
    check: bool = True,
    extra_config: Sequence[str] = (),
    error_cls: type[Exception] = RuntimeError,
    encoding: str | None = None,
    errors: str | None = None,
    format_display: bool = False,
) -> subprocess.CompletedProcess[str]:
    cmd = ["git", "-C", str(repo)]
    for cfg in extra_config:
        cmd.extend(["-c", cfg])
    cmd.extend(args)
    if encoding is None and errors is None:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    else:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding=encoding,
            errors=errors,
            check=False,
        )
    if check and proc.returncode != 0:
        raw_detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        if format_display:
            detail = display_path(raw_detail)
            joined = display_path(" ".join(args))
            raise error_cls(f"git {joined} failed: {detail}")
        raise error_cls(f"git {' '.join(args)} failed in {repo}: {raw_detail}")
    return proc
