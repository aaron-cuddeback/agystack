#!/usr/bin/env python3
"""Shared TLC jar resolution and trace conformance validation."""

from __future__ import annotations

import atexit
import hashlib
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

_LIB_DIR = Path(__file__).resolve().parent
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))

import tlc_worker_client

EXPECTED_TLA_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
TLA_TRACE_TIMEOUT_SECONDS = 180

_STANDALONE_WORKER: tlc_worker_client.TlcWorkerClient | None = None


def _shutdown_standalone_worker() -> None:
    global _STANDALONE_WORKER
    if _STANDALONE_WORKER is not None:
        worker = _STANDALONE_WORKER
        _STANDALONE_WORKER = None
        worker.close()


atexit.register(_shutdown_standalone_worker)


def _get_standalone_worker(jar: Path) -> tlc_worker_client.TlcWorkerClient:
    global _STANDALONE_WORKER
    if _STANDALONE_WORKER is not None and (
        _STANDALONE_WORKER.closed or _STANDALONE_WORKER.jar_path != jar
    ):
        _shutdown_standalone_worker()
    if _STANDALONE_WORKER is None:
        _STANDALONE_WORKER = tlc_worker_client.TlcWorkerClient(
            jar_path=jar,
            auto_start=True,
        )
    return _STANDALONE_WORKER


def _try_run_via_worker(
    *,
    jar: Path,
    tmp_path: Path,
    model_dir: Path,
    tlc_args: list[str],
) -> str | None:
    if not tlc_worker_client.is_worker_enabled():
        return None
    env_sock = os.environ.get("AGYSTACK_TLC_WORKER_SOCKET", "").strip()
    try:
        if env_sock:
            managed = os.environ.get("AGYSTACK_TLC_WORKER_MANAGED", "").strip() == "1"
            raw_pf = os.environ.get("AGYSTACK_TLC_WORKER_PID_FILE", "").strip()
            pid_file = Path(raw_pf) if raw_pf else None
            raw_ppid = os.environ.get("AGYSTACK_TLC_WORKER_PARENT_PID", "").strip()
            parent_pid = int(raw_ppid) if raw_ppid.isdigit() else None
            res = tlc_worker_client.run_tlc_via_worker(
                socket_path=Path(env_sock),
                jar_path=jar,
                cwd=tmp_path,
                tmpdir=tmp_path,
                tlc_args=tlc_args,
                tla_lib=model_dir,
                auto_start=managed,
                pid_file=pid_file,
                parent_pid=parent_pid,
                request_timeout=float(TLA_TRACE_TIMEOUT_SECONDS),
            )
            return res.output
        worker = _get_standalone_worker(jar)
        res = worker.run_tlc(
            cwd=tmp_path,
            tmpdir=tmp_path,
            tlc_args=tlc_args,
            tla_lib=model_dir,
            fallback_to_cold=False,
            request_timeout=float(TLA_TRACE_TIMEOUT_SECONDS),
        )
        return res.output
    except (tlc_worker_client.WorkerUnavailableError, OSError, subprocess.SubprocessError):
        return None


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
        if ".." in cand.parts:
            raise RuntimeError(f"Configured TLA2TOOLS jar must not contain '..': {cand}")
        if _is_link_or_junction(cand):
            raise RuntimeError(f"Configured TLA2TOOLS jar must not be a symlink or junction: {cand}")
        abs_cand = Path(os.path.abspath(cand if cand.is_absolute() else (Path.cwd() / cand)))
        if _is_link_or_junction(abs_cand):
            raise RuntimeError(f"Configured TLA2TOOLS jar must not be a symlink or junction: {cand}")
        anchors = [
            Path(os.path.abspath(tempfile.gettempdir())),
            Path(os.path.abspath(Path.cwd())),
            Path(os.path.abspath(Path.home())),
        ]
        xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
        if xdg_cache:
            anchors.append(Path(os.path.abspath(xdg_cache)))
        check_base: Path | None = None
        for anchor in sorted(
            (a for a in anchors if a.parent != a),
            key=lambda p: len(p.parts),
            reverse=True,
        ):
            if abs_cand == anchor or abs_cand.is_relative_to(anchor):
                check_base = anchor
                break
        if check_base is not None:
            rel_cand = abs_cand.relative_to(check_base)
            if rel_cand != Path(".") and _has_symlink_component(check_base, rel_cand.as_posix()):
                raise RuntimeError(f"Configured TLA2TOOLS jar must not be or traverse a symlink: {cand}")
        try:
            resolved = abs_cand.resolve(strict=True)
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

        tlc_args = [
            "-workers",
            "1",
            "-metadir",
            str(tmp_path / "states"),
            "-config",
            str(cfg_path),
            str(tla_path),
        ]
        worker_output = _try_run_via_worker(
            jar=jar,
            tmp_path=tmp_path,
            model_dir=model_dir,
            tlc_args=tlc_args,
        )
        if worker_output is not None:
            output = worker_output
        else:
            res = subprocess.run(
                [
                    java_bin,
                    "-XX:+UseParallelGC",
                    f"-Djava.io.tmpdir={tmp_path}",
                    f"-DTLA-Library={model_dir}",
                    "-cp",
                    str(jar),
                    "tlc2.TLC",
                    *tlc_args,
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
