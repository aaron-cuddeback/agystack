#!/usr/bin/env python3
"""Shared TLC jar resolution and trace conformance validation."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import tempfile
from pathlib import Path

EXPECTED_TLA_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
TLA_TRACE_TIMEOUT_SECONDS = 180


def _is_junction(path: Path) -> bool:
    is_junc = getattr(os.path, "isjunction", None)
    if callable(is_junc):
        try:
            return bool(is_junc(path))
        except (OSError, ValueError):
            return False
    checker = getattr(path, "is_junction", None)
    if callable(checker):
        try:
            return bool(checker())
        except (OSError, ValueError):
            return False
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        return False
    return bool(getattr(st, "st_reparse_tag", 0) == IO_REPARSE_TAG_MOUNT_POINT)


def _is_link_or_junction(path: Path) -> bool:
    try:
        return path.is_symlink() or _is_junction(path)
    except (OSError, ValueError):
        return False


def _has_symlink_component(root: Path, rel_posix: str) -> bool:
    cur = root
    for part in Path(rel_posix).parts:
        cur = cur / part
        if _is_link_or_junction(cur):
            return True
    return False


def resolve_tla_jar(*, expected_sha256: str | None = None) -> Path:
    expected = EXPECTED_TLA_SHA256 if expected_sha256 is None else expected_sha256
    raw_jar = os.environ.get("TLA2TOOLS_JAR")
    raw_legacy = os.environ.get("TLA2TOOLS")
    env_jar: str | None = None
    if raw_jar is not None:
        if not raw_jar.strip():
            raise RuntimeError("Configured TLA2TOOLS_JAR path is empty")
        env_jar = raw_jar
    elif raw_legacy is not None:
        if not raw_legacy.strip():
            raise RuntimeError("Configured TLA2TOOLS path is empty")
        env_jar = raw_legacy

    if env_jar is not None:
        cand = Path(env_jar)
        try:
            resolved = cand.resolve(strict=True)
        except OSError as exc:
            raise RuntimeError(f"Configured TLA2TOOLS jar does not exist: {cand}") from exc
        if not resolved.is_file():
            raise RuntimeError(f"Configured TLA2TOOLS jar is not a file: {cand}")
        digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
        if digest != expected:
            raise RuntimeError(f"Configured TLA2TOOLS jar SHA-256 mismatch for {cand}: {digest}")
        return resolved

    cache_base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    cache_errors: list[str] = []
    for rel in ("h2f-tla/tla2tools-1.7.4.jar", "agystack-tla/tla2tools-1.7.4.jar"):
        cand = cache_base / rel
        if _has_symlink_component(cache_base, rel):
            cache_errors.append(f"Cached tla2tools jar must not be or traverse a symlink: {cand}")
            continue
        if cand.is_file():
            resolved = cand.resolve(strict=True)
            digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
            if digest != expected:
                cache_errors.append(f"Cached tla2tools jar SHA-256 mismatch for {cand}: {digest}")
                continue
            return resolved
    if cache_errors:
        raise RuntimeError("; ".join(cache_errors))
    raise RuntimeError(
        "tla2tools-1.7.4.jar matching expected SHA-256 not found; "
        "run sh formal/lib/tlc.sh --ensure-jar"
    )


def validate_tla_trace(
    *,
    model_dir: Path,
    module_name: str,
    constants: dict[str, str | int | bool],
    steps: list[dict[str, str]],
) -> tuple[bool, str]:
    if not steps:
        raise ValueError("trace steps must be non-empty")
    jar = resolve_tla_jar()
    java_bin = os.environ.get("JAVA") or "java"
    with tempfile.TemporaryDirectory(prefix="agystack-tla-trace-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        mod_name = f"TraceCheck_{module_name}"
        step_count = len(steps)
        step_clauses: list[str] = []
        for idx, step in enumerate(steps):
            raw_post = step.get("post")
            post = raw_post.strip() if raw_post is not None else ""
            post_clause = f"\n     /\\ ({post})" if post else ""
            step_clauses.append(
                f"  \\/ /\\ traceIdx = {idx}\n"
                f"     /\\ ({step['action']})"
                f"{post_clause}\n"
                f"     /\\ traceIdx' = {idx + 1}"
            )

        tla_lines = [
            f"---- MODULE {mod_name} ----",
            f"EXTENDS Integers, {module_name}",
            "VARIABLE traceIdx",
            "TraceInit == Init /\\ traceIdx = 0",
            "TraceNext ==",
            *step_clauses,
            f"  \\/ /\\ traceIdx = {step_count} /\\ UNCHANGED <<vars, traceIdx>>",
            "TraceSpec == TraceInit /\\ [][TraceNext]_<<vars, traceIdx>>",
            f"TraceNotComplete == traceIdx < {step_count}",
            "====",
            "",
        ]
        const_lines = []
        for key, val in constants.items():
            rendered = ("TRUE" if val else "FALSE") if isinstance(val, bool) else str(val)
            const_lines.append(f"  {key} = {rendered}")
        cfg_lines = [
            "SPECIFICATION TraceSpec",
            "CHECK_DEADLOCK FALSE",
            *(["CONSTANTS", *const_lines] if const_lines else []),
            "INVARIANTS",
            "  TraceNotComplete",
            "",
        ]
        tla_path = tmp_path / f"{mod_name}.tla"
        cfg_path = tmp_path / f"{mod_name}.cfg"
        tla_path.write_text("\n".join(tla_lines), encoding="utf-8")
        cfg_path.write_text("\n".join(cfg_lines), encoding="utf-8")

        res = subprocess.run(
            [
                java_bin,
                "-XX:+UseParallelGC",
                f"-Djava.io.tmpdir={tmp_path}",
                f"-DTLA-Library={model_dir}",
                "-cp",
                str(jar),
                "tlc2.TLC",
                "-workers",
                "1",
                "-metadir",
                str(tmp_path / "states"),
                "-config",
                str(cfg_path),
                str(tla_path),
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=TLA_TRACE_TIMEOUT_SECONDS,
            check=False,
        )
        output = (res.stdout or "") + "\n" + (res.stderr or "")
        if "Error: Invariant TraceNotComplete is violated" in output:
            return True, output
        if "Model checking completed. No error has been found." in output:
            return False, output
        raise RuntimeError(f"TLC trace validation error for {module_name}:\n{output[:2000]}")
