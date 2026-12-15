#!/usr/bin/env python3
"""Shared TLC jar resolution, TLA+ cfg parsing, and trace conformance validation."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
from pathlib import Path

EXPECTED_TLA_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"

_TLA_DECL_RE = re.compile(r"^(INVARIANT|INVARIANTS|PROPERTY|PROPERTIES)\b(.*)$")
_TLA_SECTION_RE = re.compile(
    r"^(SPECIFICATION|INIT|NEXT|CONSTANTS|CONSTANT|INVARIANT|INVARIANTS|"
    r"PROPERTY|PROPERTIES|CONSTRAINT|CONSTRAINTS|ACTION_CONSTRAINT|ACTION_CONSTRAINTS|"
    r"VIEW|SYMMETRY|CHECK_DEADLOCK|POSTCONDITION|ALIAS)\b"
)
_TLA_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _normalize_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _strip_tla_block_comments(raw: str) -> str:
    out: list[str] = []
    i = 0
    n = len(raw)
    depth = 0
    while i < n:
        if raw[i : i + 2] == "(*":
            depth += 1
            i += 2
            continue
        if depth > 0 and raw[i : i + 2] == "*)":
            depth -= 1
            i += 2
            continue
        if depth == 0:
            out.append(raw[i])
        elif raw[i] == "\n":
            out.append("\n")
        i += 1
    return "".join(out)


def parse_tla_cfg_properties(cfg_text: str) -> tuple[list[str], list[str]]:
    cleaned = _strip_tla_block_comments(_normalize_lf(cfg_text))
    invariants: list[str] = []
    properties: list[str] = []
    section: str | None = None

    for raw_line in cleaned.splitlines():
        line = raw_line.split("\\*", 1)[0].strip()
        if not line:
            continue
        decl = _TLA_DECL_RE.match(line)
        if decl is not None:
            keyword = decl.group(1)
            section = "INVARIANT" if keyword.startswith("INVARIANT") else "PROPERTY"
            rest = decl.group(2).strip()
            tokens = rest.split() if rest else []
        elif _TLA_SECTION_RE.match(line) is not None:
            section = None
            continue
        elif section is not None:
            tokens = line.split()
        else:
            continue

        target = invariants if section == "INVARIANT" else properties
        for tok in tokens:
            if _TLA_IDENT_RE.fullmatch(tok) is not None and tok not in target:
                target.append(tok)

    return invariants, properties


def resolve_tla_jar() -> Path:
    env_jar = os.environ.get("TLA2TOOLS_JAR") or os.environ.get("TLA2TOOLS")
    if env_jar:
        cand = Path(env_jar)
        try:
            resolved = cand.resolve(strict=True)
        except OSError as exc:
            raise RuntimeError(f"Configured TLA2TOOLS jar does not exist: {cand}") from exc
        if not resolved.is_file():
            raise RuntimeError(f"Configured TLA2TOOLS jar is not a file: {cand}")
        digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
        if digest != EXPECTED_TLA_SHA256:
            raise RuntimeError(f"Configured TLA2TOOLS jar SHA-256 mismatch for {cand}: {digest}")
        return resolved

    cache_base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    for cand in (
        cache_base / "h2f-tla" / "tla2tools-1.7.4.jar",
        cache_base / "agystack-tla" / "tla2tools-1.7.4.jar",
    ):
        if cand.is_file() and not cand.is_symlink():
            resolved = cand.resolve()
            digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
            if digest == EXPECTED_TLA_SHA256:
                return resolved
    raise RuntimeError(
        "tla2tools-1.7.4.jar matching expected SHA-256 not found; run formal/lib/tlc.sh --ensure-jar"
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
    java_bin = os.environ.get("JAVA", "java")
    with tempfile.TemporaryDirectory(prefix="agystack-tla-trace-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        mod_name = f"TraceCheck_{module_name}"
        step_count = len(steps)
        step_clauses: list[str] = []
        for idx, step in enumerate(steps):
            post = step.get("post")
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
            check=False,
        )
        output = (res.stdout or "") + "\n" + (res.stderr or "")
        if "Error: Invariant TraceNotComplete is violated" in output:
            return True, output
        if "Model checking completed. No error has been found." in output:
            return False, output
        raise RuntimeError(f"TLC trace validation error for {module_name}:\n{output[:2000]}")
