#!/usr/bin/env python3
"""Check or regenerate deterministic Mermaid statechart artifacts for all formal models."""

from __future__ import annotations

import argparse
import contextlib
import difflib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias

LIB_DIR = Path(__file__).resolve().parent
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

from tla_trace import (  # noqa: E402
    EXPECTED_TLA_SHA256,
    _has_symlink_component,
    _is_link_or_junction,
)
from tla_trace import (  # noqa: E402
    resolve_tla_jar as _resolve_shared_tla_jar,
)

JsonScalar: TypeAlias = str | int | float | bool | None
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]

REPO_ROOT = Path(__file__).resolve().parents[2]
TRACEABILITY_REL = "formal/traceability.json"
STATECHART_CLI_REL = "skills/statechart/scripts/statechart"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
STATECHART_TIMEOUT_SECONDS = 180

_TLA_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CFG_KEYWORDS: dict[str, str] = {
    "CONSTANT": "CONSTANTS",
    "CONSTANTS": "CONSTANTS",
    "CHECK_DEADLOCK": "CHECK_DEADLOCK",
    "INIT": "INIT",
    "NEXT": "NEXT",
    "SPECIFICATION": "SPECIFICATION",
    "VIEW": "VIEW",
    "SYMMETRY": "SYMMETRY",
    "TYPE": "TYPE",
    "TYPE_CONSTRAINT": "TYPE_CONSTRAINT",
    "INVARIANT": "INVARIANTS",
    "INVARIANTS": "INVARIANTS",
    "PROPERTY": "PROPERTIES",
    "PROPERTIES": "PROPERTIES",
    "CONSTRAINT": "CONSTRAINTS",
    "CONSTRAINTS": "CONSTRAINTS",
    "ACTION_CONSTRAINT": "ACTION_CONSTRAINTS",
    "ACTION_CONSTRAINTS": "ACTION_CONSTRAINTS",
    "POSTCONDITION": "POSTCONDITION",
    "ALIAS": "ALIAS",
}


class StatechartCheckError(RuntimeError):
    pass


@dataclass(frozen=True)
class ParsedTlaCfg:
    spec: str | None
    init: str | None
    next_pred: str | None
    check_deadlock: str | None
    view: str | None
    symmetry: str | None
    type_expr: str | None
    type_constraint: str | None
    postcondition: str | None
    alias: str | None
    invariants: list[str]
    properties: list[str]
    constraints: list[str]
    action_constraints: list[str]
    constants: dict[str, tuple[str, tuple[str, ...]]]
    malformed_sections: list[str]


def _normalize_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _is_safe_rel_path(rel: str) -> bool:
    if not rel or rel.startswith("/") or "\\" in rel:
        return False
    parts = rel.split("/")
    return all(part not in {"", ".", ".."} for part in parts)


def _tokenize_tla_cfg(cfg_text: str) -> list[str]:
    text = _normalize_lf(cfg_text)
    if text.startswith("\ufeff"):
        raise StatechartCheckError("TLC config starts with a UTF-8 BOM")
    tokens: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if text.startswith("\\*", i):
            nl = text.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if text.startswith("(*", i):
            depth = 1
            i += 2
            while i < n and depth > 0:
                if text.startswith("(*", i):
                    depth += 1
                    i += 2
                elif text.startswith("*)", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth != 0:
                raise StatechartCheckError("Unterminated (* ... *) comment in TLC config")
            continue
        if ch == '"':
            start = i
            i += 1
            closed = False
            while i < n:
                cur = text[i]
                if cur == "\\":
                    if i + 1 >= n:
                        raise StatechartCheckError("Unterminated string escape in TLC config")
                    i += 2
                    continue
                if cur == "\n":
                    raise StatechartCheckError("Unterminated string literal in TLC config")
                if cur == '"':
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise StatechartCheckError("Unterminated string literal in TLC config")
            tokens.append(text[start:i])
            continue
        if text.startswith("<-", i):
            tokens.append("<-")
            i += 2
            continue
        if ch in "{}()[],=!":
            tokens.append(ch)
            i += 1
            continue
        if ch.isascii() and (ch.isalnum() or ch == "_"):
            start = i
            i += 1
            while i < n and text[i].isascii() and (text[i].isalnum() or text[i] == "_"):
                i += 1
            tokens.append(text[start:i])
            continue
        raise StatechartCheckError(f"Unsupported character {ch!r} in TLC config")
    return tokens


def parse_tla_cfg(cfg_text: str) -> ParsedTlaCfg:
    tokens = _tokenize_tla_cfg(cfg_text)
    n = len(tokens)
    i = 0
    invariants: list[str] = []
    properties: list[str] = []
    constraints: list[str] = []
    action_constraints: list[str] = []
    constants: dict[str, tuple[str, tuple[str, ...]]] = {}
    singles: dict[str, str | None] = {
        "SPECIFICATION": None,
        "INIT": None,
        "NEXT": None,
        "CHECK_DEADLOCK": None,
        "VIEW": None,
        "SYMMETRY": None,
        "TYPE": None,
        "TYPE_CONSTRAINT": None,
        "POSTCONDITION": None,
        "ALIAS": None,
    }
    malformed_sections: list[str] = []
    seen_sections: set[str] = set()

    while i < n:
        raw_kw = tokens[i]
        section = _CFG_KEYWORDS.get(raw_kw)
        if section is None:
            raise StatechartCheckError(f"Unexpected token {raw_kw!r} outside TLC config section")
        i += 1

        if section == "CONSTANTS":
            while i < n and tokens[i] not in _CFG_KEYWORDS:
                lhs: list[str] = []
                while i < n and tokens[i] not in _CFG_KEYWORDS and tokens[i] not in {"=", "<-"}:
                    lhs.append(tokens[i])
                    i += 1
                if not lhs or i >= n or tokens[i] not in {"=", "<-"}:
                    raise StatechartCheckError("Malformed CONSTANTS entry in TLC config")
                op = tokens[i]
                i += 1
                rhs: list[str] = []
                if i < n and tokens[i] == "[":
                    closed_mod = False
                    while i < n:
                        tok = tokens[i]
                        rhs.append(tok)
                        i += 1
                        if tok == "]":
                            closed_mod = True
                            break
                    if not closed_mod:
                        raise StatechartCheckError("Unterminated module override in CONSTANTS")
                if i >= n or tokens[i] in _CFG_KEYWORDS:
                    raise StatechartCheckError("Missing constant value in CONSTANTS entry")
                if tokens[i] == "{":
                    depth = 0
                    while i < n:
                        tok = tokens[i]
                        rhs.append(tok)
                        i += 1
                        if tok == "{":
                            depth += 1
                        elif tok == "}":
                            depth -= 1
                            if depth == 0:
                                break
                    if depth != 0:
                        raise StatechartCheckError("Unterminated set literal in CONSTANTS")
                else:
                    rhs.append(tokens[i])
                    i += 1
                const_name = "".join(lhs)
                if const_name in constants:
                    malformed_sections.append(f"duplicate CONSTANT {const_name!r}")
                constants[const_name] = (op, tuple(rhs))
            continue

        if section in {"INVARIANTS", "PROPERTIES", "CONSTRAINTS", "ACTION_CONSTRAINTS"}:
            target = (
                invariants
                if section == "INVARIANTS"
                else properties
                if section == "PROPERTIES"
                else constraints
                if section == "CONSTRAINTS"
                else action_constraints
            )
            while i < n and tokens[i] not in _CFG_KEYWORDS:
                tok = tokens[i]
                i += 1
                if _TLA_IDENT_RE.fullmatch(tok) is None:
                    malformed_sections.append(f"invalid identifier {tok!r} in {raw_kw}")
                elif tok not in target:
                    target.append(tok)
            continue

        if section in seen_sections:
            malformed_sections.append(f"duplicate {raw_kw} section")
        seen_sections.add(section)
        section_vals: list[str] = []
        while i < n and tokens[i] not in _CFG_KEYWORDS:
            section_vals.append(tokens[i])
            i += 1
        if len(section_vals) != 1:
            malformed_sections.append(f"{raw_kw} expected 1 value, got {len(section_vals)}")
        if section_vals:
            singles[section] = section_vals[0]

    return ParsedTlaCfg(
        spec=singles["SPECIFICATION"],
        init=singles["INIT"],
        next_pred=singles["NEXT"],
        check_deadlock=singles["CHECK_DEADLOCK"],
        view=singles["VIEW"],
        symmetry=singles["SYMMETRY"],
        type_expr=singles["TYPE"],
        type_constraint=singles["TYPE_CONSTRAINT"],
        postcondition=singles["POSTCONDITION"],
        alias=singles["ALIAS"],
        invariants=invariants,
        properties=properties,
        constraints=constraints,
        action_constraints=action_constraints,
        constants=constants,
        malformed_sections=malformed_sections,
    )


def parse_tla_cfg_properties(cfg_text: str) -> tuple[list[str], list[str]]:
    parsed = parse_tla_cfg(cfg_text)
    return parsed.invariants, parsed.properties


def _replace_atomic(src: str | Path, dst: Path) -> None:
    attempts = 10 if getattr(sys, "platform", "") == "win32" else 1
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            is_ro = dst.exists() and not os.access(dst, os.W_OK)
            if attempt == attempts - 1 or is_ro:
                raise
            time.sleep(0.005)


def _atomic_write_text(target: Path, text: str) -> None:
    payload = _normalize_lf(text).encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            umask = os.umask(0o022)
            os.umask(umask)
            os.chmod(tmp_path, 0o666 & ~umask)
        _replace_atomic(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def resolve_tla_jar() -> Path:
    try:
        return _resolve_shared_tla_jar(expected_sha256=EXPECTED_TLA_SHA256)
    except RuntimeError as exc:
        raise StatechartCheckError(str(exc)) from exc


def resolve_statechart_cli(root: Path) -> Path:
    raw_env = os.environ.get("STATECHART_BIN")
    if raw_env is not None:
        if not raw_env.strip():
            raise StatechartCheckError("STATECHART_BIN is set but empty")
        cand = Path(raw_env)
        if ".." in cand.parts:
            raise StatechartCheckError(f"STATECHART_BIN must not contain '..': {cand}")
        if _is_link_or_junction(cand):
            raise StatechartCheckError(f"STATECHART_BIN must not be a symlink: {cand}")
        abs_cand = Path(os.path.abspath(cand if cand.is_absolute() else (Path.cwd() / cand)))
        if _is_link_or_junction(abs_cand):
            raise StatechartCheckError(f"STATECHART_BIN must not be a symlink: {cand}")
        check_base = Path(abs_cand.anchor) if abs_cand.anchor else Path("/")
        anchors = (
            Path(os.path.abspath(tempfile.gettempdir())),
            Path(os.path.abspath(root)),
            Path(os.path.abspath(Path.cwd())),
            Path(os.path.abspath(Path.home())),
        )
        for anchor in sorted(anchors, key=lambda p: len(p.parts), reverse=True):
            if abs_cand == anchor or abs_cand.is_relative_to(anchor):
                check_base = anchor
                break
        if _has_symlink_component(check_base, abs_cand.relative_to(check_base).as_posix()):
            raise StatechartCheckError(f"STATECHART_BIN must not be or traverse a symlink: {cand}")
        try:
            resolved = abs_cand.resolve(strict=True)
        except OSError as exc:
            raise StatechartCheckError(f"STATECHART_BIN does not exist: {cand}") from exc
        if not resolved.is_file():
            raise StatechartCheckError(f"STATECHART_BIN is not a regular file: {cand}")
        return resolved

    if _has_symlink_component(root, STATECHART_CLI_REL):
        raise StatechartCheckError(
            f"Statechart CLI must not be or traverse a symlink: {root / STATECHART_CLI_REL}"
        )
    local_cli = root / STATECHART_CLI_REL
    if local_cli.is_file():
        return local_cli.resolve(strict=True)

    resolved_repo_root = REPO_ROOT.resolve()
    if _has_symlink_component(resolved_repo_root, STATECHART_CLI_REL):
        raise StatechartCheckError(
            "Statechart CLI must not be or traverse a symlink: "
            f"{resolved_repo_root / STATECHART_CLI_REL}"
        )
    fallback_cli = resolved_repo_root / STATECHART_CLI_REL
    if fallback_cli.is_file():
        return fallback_cli.resolve(strict=True)
    raise StatechartCheckError(f"Missing statechart CLI at {local_cli} or {fallback_cli}")


def _build_statechart_cmd(cli_path: Path, args: Sequence[str]) -> list[str]:
    if os.name == "nt" and cli_path.name == "statechart":
        ts_entry = cli_path.parent / "statechart.ts"
        if _is_link_or_junction(ts_entry):
            raise StatechartCheckError(
                f"statechart.ts must not be a symlink or junction: {ts_entry}"
            )
        if ts_entry.is_file():
            return ["node", "--disable-warning=ExperimentalWarning", str(ts_entry), *args]
    return [str(cli_path), *args]


def _render_canonical_statechart(
    *,
    root: Path,
    slug: str,
    spec_rel: str,
    cfg_rel: str,
    base_cfg_rel: str,
    view_rel: str,
    jar_path: Path,
    cli_path: Path,
) -> str:
    spec_path = root / spec_rel
    cfg_path = root / cfg_rel
    view_path = root / view_rel

    with tempfile.TemporaryDirectory(prefix=f"agystack-statechart-{slug}-") as tmp_dir:
        out_dir = Path(tmp_dir) / "out"
        env = dict(os.environ)
        env["TLA2TOOLS"] = str(jar_path)
        env["TLA2TOOLS_JAR"] = str(jar_path)
        cmd = _build_statechart_cmd(
            cli_path,
            [
                str(spec_path),
                "--config",
                str(cfg_path),
                "--view",
                str(view_path),
                "--out",
                str(out_dir),
            ],
        )
        proc = subprocess.run(
            cmd,
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=STATECHART_TIMEOUT_SECONDS,
            check=False,
        )
        if proc.returncode != 0:
            raise StatechartCheckError(
                f"statechart exited {proc.returncode}:\n{proc.stdout}\n{proc.stderr}"
            )

        chart_file = out_dir / "chart.mmd"
        report_file = out_dir / "report.md"
        if not chart_file.is_file():
            raise StatechartCheckError(
                "statechart did not emit chart.mmd (chart config may exceed 500 states)"
            )
        if not report_file.is_file():
            raise StatechartCheckError("statechart did not emit report.md")

        chart_mmd = _normalize_lf(chart_file.read_text(encoding="utf-8")).strip()
        report_md = _normalize_lf(report_file.read_text(encoding="utf-8")).strip()
        regen_cmd = (
            f"{STATECHART_CLI_REL} {spec_rel} "
            f"--config {cfg_rel} --view {view_rel} --out <out-dir>"
        )
        full_cfg_line = (
            f"- **Full Verification Config:** `{base_cfg_rel}` "
            "(full bounds verified by `check.sh`)\n"
            if cfg_rel != base_cfg_rel
            else ""
        )
        return (
            f"# Verified TLC Model: `{slug}`\n\n"
            f"- **Spec:** `{spec_rel}`\n"
            f"- **Config:** `{cfg_rel}`\n"
            f"{full_cfg_line}"
            f"- **View:** `{view_rel}`\n"
            f"- **Regenerate:** `{regen_cmd}` "
            "(or `python3 -s formal/lib/check_statecharts.py --write`)\n\n"
            f"```mermaid\n{chart_mmd}\n```\n\n"
            f"{report_md}\n"
        )


def _check_chart_cfg_parity(
    *,
    slug: str,
    cfg_rel: str,
    cfg_path: Path,
    base_cfg_rel: str,
    base_cfg_path: Path,
    model_cfg: dict[str, JsonValue],
) -> list[str]:
    errs: list[str] = []
    safety_raw = model_cfg.get("safety_invariants")
    liveness_raw = model_cfg.get("liveness_properties")
    if not isinstance(safety_raw, list) or not all(isinstance(x, str) for x in safety_raw):
        return [f"{slug}: safety_invariants list missing in {TRACEABILITY_REL}"]
    if not isinstance(liveness_raw, list) or not all(isinstance(x, str) for x in liveness_raw):
        return [f"{slug}: liveness_properties list missing in {TRACEABILITY_REL}"]

    reg_invs = {x for x in safety_raw if isinstance(x, str)}
    reg_props = {x for x in liveness_raw if isinstance(x, str)}
    parsed_cfg = parse_tla_cfg(cfg_path.read_text(encoding="utf-8"))
    for issue in parsed_cfg.malformed_sections:
        errs.append(f"{slug}: {cfg_rel} malformed section ({issue})")

    cfg_invs = {inv for inv in parsed_cfg.invariants if inv != "TypeOK"}
    cfg_props = set(parsed_cfg.properties)

    missing_invs = sorted(reg_invs - cfg_invs)
    extra_invs = sorted(cfg_invs - reg_invs)
    if missing_invs:
        errs.append(f"{slug}: {cfg_rel} omits safety_invariants {missing_invs}")
    if extra_invs:
        errs.append(f"{slug}: {cfg_rel} adds undeclared invariants {extra_invs}")

    missing_props = sorted(reg_props - cfg_props)
    extra_props = sorted(cfg_props - reg_props)
    if missing_props:
        errs.append(f"{slug}: {cfg_rel} omits liveness_properties {missing_props}")
    if extra_props:
        errs.append(f"{slug}: {cfg_rel} adds undeclared properties {extra_props}")

    if cfg_rel != base_cfg_rel:
        base_parsed = parse_tla_cfg(base_cfg_path.read_text(encoding="utf-8"))
        for issue in base_parsed.malformed_sections:
            errs.append(f"{slug}: {base_cfg_rel} malformed section ({issue})")

        if set(parsed_cfg.invariants) != set(base_parsed.invariants):
            errs.append(
                f"{slug}: {cfg_rel} invariants {parsed_cfg.invariants} differ from "
                f"{base_cfg_rel} {base_parsed.invariants}"
            )
        if set(parsed_cfg.properties) != set(base_parsed.properties):
            errs.append(
                f"{slug}: {cfg_rel} properties {parsed_cfg.properties} differ from "
                f"{base_cfg_rel} {base_parsed.properties}"
            )
        if parsed_cfg.spec != base_parsed.spec:
            errs.append(
                f"{slug}: {cfg_rel} SPECIFICATION {parsed_cfg.spec!r} != "
                f"{base_cfg_rel} {base_parsed.spec!r}"
            )
        if parsed_cfg.init != base_parsed.init:
            errs.append(
                f"{slug}: {cfg_rel} INIT {parsed_cfg.init!r} != {base_cfg_rel} {base_parsed.init!r}"
            )
        if parsed_cfg.next_pred != base_parsed.next_pred:
            errs.append(
                f"{slug}: {cfg_rel} NEXT {parsed_cfg.next_pred!r} != "
                f"{base_cfg_rel} {base_parsed.next_pred!r}"
            )
        chart_dl = parsed_cfg.check_deadlock or "TRUE"
        base_dl = base_parsed.check_deadlock or "TRUE"
        if chart_dl != base_dl:
            errs.append(
                f"{slug}: {cfg_rel} CHECK_DEADLOCK {chart_dl!r} != {base_cfg_rel} {base_dl!r}"
            )
        if set(parsed_cfg.constraints) != set(base_parsed.constraints):
            errs.append(
                f"{slug}: {cfg_rel} CONSTRAINT {parsed_cfg.constraints} != "
                f"{base_cfg_rel} {base_parsed.constraints}"
            )
        if set(parsed_cfg.action_constraints) != set(base_parsed.action_constraints):
            errs.append(
                f"{slug}: {cfg_rel} ACTION_CONSTRAINT {parsed_cfg.action_constraints} != "
                f"{base_cfg_rel} {base_parsed.action_constraints}"
            )
        if parsed_cfg.view != base_parsed.view:
            errs.append(
                f"{slug}: {cfg_rel} VIEW {parsed_cfg.view!r} != {base_cfg_rel} {base_parsed.view!r}"
            )
        if parsed_cfg.symmetry != base_parsed.symmetry:
            errs.append(
                f"{slug}: {cfg_rel} SYMMETRY {parsed_cfg.symmetry!r} != "
                f"{base_cfg_rel} {base_parsed.symmetry!r}"
            )
        if parsed_cfg.type_expr != base_parsed.type_expr:
            errs.append(
                f"{slug}: {cfg_rel} TYPE {parsed_cfg.type_expr!r} != "
                f"{base_cfg_rel} {base_parsed.type_expr!r}"
            )
        if parsed_cfg.type_constraint != base_parsed.type_constraint:
            errs.append(
                f"{slug}: {cfg_rel} TYPE_CONSTRAINT {parsed_cfg.type_constraint!r} != "
                f"{base_cfg_rel} {base_parsed.type_constraint!r}"
            )
        if parsed_cfg.postcondition != base_parsed.postcondition:
            errs.append(
                f"{slug}: {cfg_rel} POSTCONDITION {parsed_cfg.postcondition!r} != "
                f"{base_cfg_rel} {base_parsed.postcondition!r}"
            )
        if parsed_cfg.alias != base_parsed.alias:
            errs.append(
                f"{slug}: {cfg_rel} ALIAS {parsed_cfg.alias!r} != "
                f"{base_cfg_rel} {base_parsed.alias!r}"
            )

        base_keys = set(base_parsed.constants.keys())
        chart_keys = set(parsed_cfg.constants.keys())
        if chart_keys != base_keys:
            missing_k = sorted(base_keys - chart_keys)
            extra_k = sorted(chart_keys - base_keys)
            errs.append(
                f"{slug}: {cfg_rel} CONSTANTS keys mismatch vs {base_cfg_rel} "
                f"(missing={missing_k}, extra={extra_k})"
            )
        for key in sorted(base_keys & chart_keys):
            b_op, b_rhs = base_parsed.constants[key]
            c_op, c_rhs = parsed_cfg.constants[key]
            if b_op != c_op:
                errs.append(f"{slug}: {cfg_rel} CONSTANT {key} operator {c_op!r} != {b_op!r}")
                continue
            is_num_pair = (
                b_op == "="
                and len(b_rhs) == 1
                and len(c_rhs) == 1
                and b_rhs[0].isascii()
                and b_rhs[0].isdigit()
                and c_rhs[0].isascii()
                and c_rhs[0].isdigit()
            )
            if is_num_pair:
                b_val = int(b_rhs[0])
                c_val = int(c_rhs[0])
                if c_val > b_val:
                    errs.append(
                        f"{slug}: {cfg_rel} CONSTANT {key} = {c_val} exceeds "
                        f"{base_cfg_rel} bound {b_val}"
                    )
                elif b_val >= 1 and c_val < 1 and "Fault" not in key:
                    errs.append(
                        f"{slug}: {cfg_rel} CONSTANT {key} = {c_val} must be >= 1 "
                        f"when {base_cfg_rel} bound is {b_val}"
                    )
            elif c_rhs != b_rhs:
                errs.append(
                    f"{slug}: {cfg_rel} CONSTANT {key} value {' '.join(c_rhs)!r} differs from "
                    f"{base_cfg_rel} {' '.join(b_rhs)!r}"
                )
    return errs


def check_or_write_statecharts(root: Path, *, write: bool = False) -> tuple[bool, list[str]]:
    root = root.resolve()
    if _has_symlink_component(root, TRACEABILITY_REL):
        return False, [f"{TRACEABILITY_REL} must not be or traverse a symlink"]
    trace_path = root / TRACEABILITY_REL
    if not trace_path.is_file():
        return False, [f"Missing {TRACEABILITY_REL}"]

    try:
        trace_doc: JsonValue = json.loads(trace_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return False, [f"Invalid {TRACEABILITY_REL}: {exc}"]
    if not isinstance(trace_doc, dict):
        return False, [f"{TRACEABILITY_REL} root must be a JSON object"]
    models = trace_doc.get("models")
    if not isinstance(models, dict) or not models:
        return False, [f"{TRACEABILITY_REL} missing non-empty models object"]

    jar_path = resolve_tla_jar()
    cli_path = resolve_statechart_cli(root)
    messages: list[str] = []
    ok = True

    for slug, model_cfg in sorted(models.items()):
        if SLUG_RE.fullmatch(slug) is None:
            messages.append(f"invalid model slug {slug!r} in {TRACEABILITY_REL}")
            ok = False
            continue
        if not isinstance(model_cfg, dict):
            messages.append(f"{slug}: model entry must be an object")
            ok = False
            continue

        model_prefix = f"formal/{slug}/"
        spec_rel = model_cfg.get("spec")
        base_cfgs = model_cfg.get("base_cfgs")
        if (
            not isinstance(spec_rel, str)
            or not _is_safe_rel_path(spec_rel)
            or not spec_rel.startswith(model_prefix)
            or not spec_rel.endswith(".tla")
            or _has_symlink_component(root, spec_rel)
            or not (root / spec_rel).is_file()
        ):
            messages.append(
                f"{slug}: spec must be a regular non-symlink .tla path under "
                f"{model_prefix}: {spec_rel!r}"
            )
            ok = False
            continue

        if not isinstance(base_cfgs, list) or not base_cfgs or not isinstance(base_cfgs[0], str):
            messages.append(f"{slug}: base_cfgs[0] missing")
            ok = False
            continue

        base_cfg_rel = base_cfgs[0]
        if (
            not _is_safe_rel_path(base_cfg_rel)
            or not base_cfg_rel.startswith(model_prefix)
            or _has_symlink_component(root, base_cfg_rel)
            or not (root / base_cfg_rel).is_file()
        ):
            messages.append(f"{slug}: missing or unsafe base config {base_cfg_rel!r}")
            ok = False
            continue

        spec_path = root / spec_rel
        model_rel_dir = Path(spec_rel).parent.as_posix()
        chart_cfg_rel = f"{model_rel_dir}/{spec_path.stem}-chart.cfg"
        chart_cfg_path = root / chart_cfg_rel
        if _has_symlink_component(root, chart_cfg_rel):
            messages.append(f"{slug}: {chart_cfg_rel} must not be or traverse a symlink")
            ok = False
            continue

        cfg_rel = chart_cfg_rel if chart_cfg_path.is_file() else base_cfg_rel
        try:
            parity_errors = _check_chart_cfg_parity(
                slug=slug,
                cfg_rel=cfg_rel,
                cfg_path=root / cfg_rel,
                base_cfg_rel=base_cfg_rel,
                base_cfg_path=root / base_cfg_rel,
                model_cfg=model_cfg,
            )
        except (StatechartCheckError, OSError, UnicodeDecodeError) as exc:
            messages.append(f"{slug}: {exc}")
            ok = False
            continue
        if parity_errors:
            messages.extend(parity_errors)
            ok = False
            continue

        view_rel = f"{model_rel_dir}/view.mjs"
        if _has_symlink_component(root, view_rel) or not (root / view_rel).is_file():
            messages.append(f"{slug}: missing or symlinked {view_rel}")
            ok = False
            continue

        target_rel = f"{model_rel_dir}/statechart.md"
        if _has_symlink_component(root, target_rel):
            messages.append(f"{slug}: {target_rel} must not be or traverse a symlink")
            ok = False
            continue
        target_path = root / target_rel

        try:
            canonical = _render_canonical_statechart(
                root=root,
                slug=slug,
                spec_rel=spec_rel,
                cfg_rel=cfg_rel,
                base_cfg_rel=base_cfg_rel,
                view_rel=view_rel,
                jar_path=jar_path,
                cli_path=cli_path,
            )
        except (
            StatechartCheckError,
            OSError,
            UnicodeDecodeError,
            subprocess.SubprocessError,
        ) as exc:
            messages.append(f"{slug}: {exc}")
            ok = False
            continue

        if write:
            try:
                _atomic_write_text(target_path, canonical)
            except OSError as exc:
                messages.append(f"{slug}: failed to write {target_rel}: {exc}")
                ok = False
                continue
            messages.append(f"wrote {target_rel}")
            continue

        if not target_path.is_file():
            messages.append(
                f"{slug}: missing {target_rel}; "
                f"run {sys.executable} -s formal/lib/check_statecharts.py --write"
            )
            ok = False
            continue

        try:
            actual = _normalize_lf(target_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            messages.append(f"{slug}: failed to read {target_rel}: {exc}")
            ok = False
            continue
        if actual != canonical:
            diff = "".join(
                difflib.unified_diff(
                    actual.splitlines(keepends=True),
                    canonical.splitlines(keepends=True),
                    fromfile=f"a/{target_rel}",
                    tofile=f"b/{target_rel}",
                )
            )
            messages.append(
                f"{slug}: {target_rel} drifted; "
                f"run {sys.executable} -s formal/lib/check_statecharts.py --write\n{diff}"
            )
            ok = False
        else:
            messages.append(f"ok    {target_rel}")

    return ok, messages


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify or write deterministic statechart.md artifacts for all formal models."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        metavar="DIR",
        help="Repository root directory.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help=(
            "Verify committed statechart.md files match live statechart compiler output (default)."
        ),
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="Regenerate statechart.md files deterministically for all registered formal models.",
    )
    args = parser.parse_args(argv)
    root_arg: Path = args.root
    write_flag: bool = bool(args.write)
    root = root_arg.resolve()

    try:
        ok, messages = check_or_write_statecharts(root, write=write_flag)
    except (StatechartCheckError, OSError, UnicodeDecodeError, ValueError) as exc:
        sys.stderr.write(f"statechart freshness check error: {exc}\n")
        return 1

    for msg in messages:
        stream = sys.stdout if ok else sys.stderr
        stream.write(f"{msg}\n")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
