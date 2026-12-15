#!/usr/bin/env python3
"""Check or regenerate deterministic Mermaid statechart artifacts for all formal models."""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

from tla_trace import parse_tla_cfg_properties, resolve_tla_jar  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
TRACEABILITY_REL = "formal/traceability.json"
STATECHART_CLI_REL = "skills/statechart/scripts/statechart"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
STATECHART_TIMEOUT_SECONDS = 180


def _normalize_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _is_safe_rel_path(rel: str) -> bool:
    if not rel or rel.startswith("/") or "\\" in rel:
        return False
    parts = rel.split("/")
    return all(part not in {"", ".", ".."} for part in parts)


def _has_symlink_component(root: Path, rel_posix: str) -> bool:
    cur = root
    for part in Path(rel_posix).parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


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
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()


def _resolve_statechart_cli(root: Path) -> Path:
    if _has_symlink_component(root, STATECHART_CLI_REL):
        raise RuntimeError(f"Statechart CLI must not be or traverse a symlink: {root / STATECHART_CLI_REL}")
    local_cli = root / STATECHART_CLI_REL
    if local_cli.is_file():
        return local_cli
    if _has_symlink_component(REPO_ROOT, STATECHART_CLI_REL):
        raise RuntimeError(
            f"Statechart CLI must not be or traverse a symlink: {REPO_ROOT / STATECHART_CLI_REL}"
        )
    fallback_cli = REPO_ROOT / STATECHART_CLI_REL
    if fallback_cli.is_file():
        return fallback_cli
    raise RuntimeError(f"Missing statechart CLI at {local_cli} or {fallback_cli}")


def _render_canonical_statechart(
    *,
    root: Path,
    slug: str,
    spec_rel: str,
    cfg_rel: str,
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
        proc = subprocess.run(
            [
                str(cli_path),
                str(spec_path),
                "--config",
                str(cfg_path),
                "--view",
                str(view_path),
                "--out",
                str(out_dir),
            ],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=STATECHART_TIMEOUT_SECONDS,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"{slug}: statechart exited {proc.returncode}:\n{proc.stdout}\n{proc.stderr}"
            )

        chart_file = out_dir / "chart.mmd"
        report_file = out_dir / "report.md"
        if not chart_file.is_file():
            raise RuntimeError(
                f"{slug}: statechart did not emit chart.mmd (chart config may exceed 500 states)"
            )
        if not report_file.is_file():
            raise RuntimeError(f"{slug}: statechart did not emit report.md")

        chart_mmd = _normalize_lf(chart_file.read_text(encoding="utf-8")).strip()
        report_md = _normalize_lf(report_file.read_text(encoding="utf-8")).strip()
        regen_cmd = (
            f"{STATECHART_CLI_REL} {spec_rel} "
            f"--config {cfg_rel} --view {view_rel} --out /tmp/{slug}-chart"
        )
        return (
            f"# Verified TLC Model: `{slug}`\n\n"
            f"- **Spec:** `{spec_rel}`\n"
            f"- **Config:** `{cfg_rel}`\n"
            f"- **View:** `{view_rel}`\n"
            f"- **Regenerate:** `{regen_cmd}`\n\n"
            f"```mermaid\n{chart_mmd}\n```\n\n"
            f"{report_md}\n"
        )


def _check_chart_cfg_rule_parity(
    *,
    slug: str,
    cfg_rel: str,
    cfg_path: Path,
    model_cfg: dict[str, object],
) -> list[str]:
    errs: list[str] = []
    safety_raw = model_cfg.get("safety_invariants")
    liveness_raw = model_cfg.get("liveness_properties")
    if not isinstance(safety_raw, list) or not all(isinstance(x, str) for x in safety_raw):
        return [f"{slug}: safety_invariants list missing in {TRACEABILITY_REL}"]
    if not isinstance(liveness_raw, list) or not all(isinstance(x, str) for x in liveness_raw):
        return [f"{slug}: liveness_properties list missing in {TRACEABILITY_REL}"]

    invs, props = parse_tla_cfg_properties(cfg_path.read_text(encoding="utf-8"))
    cfg_invs = {inv for inv in invs if inv != "TypeOK"}
    reg_invs = set(safety_raw)
    cfg_props = set(props)
    reg_props = set(liveness_raw)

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
    return errs


def check_or_write_statecharts(root: Path, *, write: bool = False) -> tuple[bool, list[str]]:
    if _has_symlink_component(root, TRACEABILITY_REL):
        return False, [f"{TRACEABILITY_REL} must not be or traverse a symlink"]
    trace_path = root / TRACEABILITY_REL
    if not trace_path.is_file():
        return False, [f"Missing {TRACEABILITY_REL}"]

    try:
        trace_doc = json.loads(trace_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return False, [f"Invalid {TRACEABILITY_REL}: {exc}"]
    if not isinstance(trace_doc, dict):
        return False, [f"{TRACEABILITY_REL} root must be a JSON object"]
    models = trace_doc.get("models")
    if not isinstance(models, dict) or not models:
        return False, [f"{TRACEABILITY_REL} missing non-empty models object"]

    jar_path = resolve_tla_jar()
    cli_path = _resolve_statechart_cli(root)
    messages: list[str] = []
    ok = True

    for slug, model_cfg in sorted(models.items()):
        if not isinstance(slug, str) or SLUG_RE.fullmatch(slug) is None:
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
                f"{slug}: spec must be a regular non-symlink .tla path under {model_prefix}: {spec_rel!r}"
            )
            ok = False
            continue

        if (
            not isinstance(base_cfgs, list)
            or not base_cfgs
            or not isinstance(base_cfgs[0], str)
        ):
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
        parity_errors = _check_chart_cfg_rule_parity(
            slug=slug,
            cfg_rel=cfg_rel,
            cfg_path=root / cfg_rel,
            model_cfg=model_cfg,
        )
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
                view_rel=view_rel,
                jar_path=jar_path,
                cli_path=cli_path,
            )
        except Exception as exc:
            messages.append(f"{slug}: {exc}")
            ok = False
            continue

        if write:
            _atomic_write_text(target_path, canonical)
            messages.append(f"wrote {target_rel}")
            continue

        if not target_path.is_file():
            messages.append(
                f"{slug}: missing {target_rel}; run uv run python formal/lib/check_statecharts.py --write"
            )
            ok = False
            continue

        actual = _normalize_lf(target_path.read_text(encoding="utf-8"))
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
                f"{slug}: {target_rel} drifted; run uv run python formal/lib/check_statecharts.py --write\n{diff}"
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
        help="Verify committed statechart.md files match live statechart compiler output (default).",
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="Regenerate statechart.md files deterministically for all registered formal models.",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()

    try:
        ok, messages = check_or_write_statecharts(root, write=args.write)
    except Exception as exc:
        sys.stderr.write(f"statechart freshness check error: {exc}\n")
        return 1

    for msg in messages:
        stream = sys.stdout if ok else sys.stderr
        stream.write(f"{msg}\n")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
