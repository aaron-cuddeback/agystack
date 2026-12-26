#!/usr/bin/env python3
"""Unified single-process pre-commit runner sharing one staged git index snapshot."""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_TOOL_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _TOOL_REPO_ROOT / "scripts"
if str(_TOOL_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_TOOL_REPO_ROOT))
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(1, str(_SCRIPTS_DIR))

from tools.guardrails import module_bootstrap  # noqa: E402

module_bootstrap.evict_foreign_siblings(Path(__file__), repo_root=_TOOL_REPO_ROOT)

from tools.guardrails import policy_exceptions, windows_portability_ast  # noqa: E402
from tools.guardrails.formal_runner import sync_runners  # noqa: E402
from tools.guardrails.git_index import StagedIndexSnapshot  # noqa: E402


def _emit(msg: str, *, json_output: bool) -> None:
    if not json_output:
        sys.stdout.write(msg)


def _emit_err(msg: str, *, json_output: bool) -> None:
    if not json_output:
        sys.stderr.write(msg)


def run_pre_commit(
    *,
    repo_root: Path,
    staged: bool = True,
    roots: Sequence[Path] | None = None,
    include_tests: bool = False,
    json_output: bool = False,
) -> tuple[int, dict[str, Any]]:
    started = time.perf_counter()
    resolved_repo = repo_root.resolve()

    if roots is None:
        if staged:
            resolved_roots = [resolved_repo / name for name in windows_portability_ast.DEFAULT_ROOTS]
        else:
            resolved_roots = [
                resolved_repo / name
                for name in windows_portability_ast.DEFAULT_ROOTS
                if (resolved_repo / name).exists()
            ]
            if not resolved_roots:
                resolved_roots = [resolved_repo / windows_portability_ast.DEFAULT_ROOTS[0]]
    else:
        resolved_roots = [
            p if p.is_absolute() else (resolved_repo / p)
            for p in roots
        ]

    checks_summary: list[dict[str, Any]] = []
    ctx: contextlib.AbstractContextManager[StagedIndexSnapshot | None] = (
        StagedIndexSnapshot.from_repo(resolved_repo)
        if staged
        else contextlib.nullcontext(None)
    )

    with ctx as staged_index:
        if staged_index is not None:
            ast_report = windows_portability_ast.scan_staged(
                resolved_roots,
                repo_root=resolved_repo,
                include_tests=include_tests,
                staged_index=staged_index,
            )
        else:
            ast_report = windows_portability_ast.scan_paths(
                resolved_roots,
                repo_root=resolved_repo,
                include_tests=include_tests,
            )
        checks_summary.append({"name": "windows_portability_ast", "ok": ast_report.ok})
        status = "PASS" if ast_report.ok else "FAIL"
        _emit(
            f"[{status}] windows_portability_ast: scanned {ast_report.files_scanned} file(s) "
            f"in {ast_report.elapsed_ms:.1f}ms, violations={len(ast_report.violations)}\n",
            json_output=json_output,
        )
        for v in ast_report.violations:
            _emit_err(f"  - {v.file}:{v.line} [{v.rule}] {v.message}\n", json_output=json_output)
        if not ast_report.ok:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            return 1, {"ok": False, "elapsed_ms": round(elapsed_ms, 2), "checks": checks_summary}

        has_exceptions = (
            (staged_index.has_path("policy/exceptions.json") or "policy/exceptions.json" in staged_index.all_diff_paths)
            if staged_index is not None
            else (resolved_repo / "policy" / "exceptions.json").is_file()
        )
        if has_exceptions:
            exc_eval = policy_exceptions.evaluate_ledger(
                resolved_repo / "policy" / "exceptions.json",
                repo_root=resolved_repo,
                staged=staged,
                staged_index=staged_index,
            )
            checks_summary.append({"name": "policy_exceptions", "ok": exc_eval.ok})
            exc_status = "PASS" if exc_eval.ok else "FAIL"
            _emit(
                f"[{exc_status}] policy_exceptions: open={len(exc_eval.open_exceptions)}/"
                f"{exc_eval.max_concurrent_open} total={len(exc_eval.exceptions)}\n",
                json_output=json_output,
            )
            for notice in exc_eval.operator_notices:
                _emit(f"  {notice}\n", json_output=json_output)
            for violation in exc_eval.violations:
                _emit_err(f"  - {violation}\n", json_output=json_output)
            if not exc_eval.ok:
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                return 1, {"ok": False, "elapsed_ms": round(elapsed_ms, 2), "checks": checks_summary}

        has_sync_script = (
            staged_index.has_path("tools/guardrails/formal_runner/sync_runners.py")
            if staged_index is not None
            else (resolved_repo / "tools" / "guardrails" / "formal_runner" / "sync_runners.py").is_file()
        )
        has_formal_lib = (
            (staged_index.has_prefix("formal/lib") or staged_index.has_prefix("h2f/formal/lib"))
            if staged_index is not None
            else ((resolved_repo / "formal" / "lib").is_dir() or (resolved_repo / "h2f" / "formal" / "lib").is_dir())
        )
        if has_sync_script and has_formal_lib:
            sync_report = sync_runners.check_or_sync_runners(
                canonical_root=resolved_repo / "tools" / "guardrails" / "formal_runner",
                target_root=resolved_repo,
                sync=False,
                staged=staged,
                staged_index=staged_index,
            )
            checks_summary.append({"name": "sync_runners", "ok": sync_report.ok})
            sync_tag = "PASS" if sync_report.ok else "FAIL"
            _emit(
                f"[{sync_tag}] sync_runners: target={sync_report.target_dir}\n",
                json_output=json_output,
            )
            for item in sync_report.files:
                _emit(
                    f"  - {item.name}: {item.status} (canonical={item.canonical_sha256[:12]}, "
                    f"target={(item.target_sha256 or 'none')[:12]})\n",
                    json_output=json_output,
                )
            if not sync_report.ok:
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                return 1, {"ok": False, "elapsed_ms": round(elapsed_ms, 2), "checks": checks_summary}

        has_purity_script = (
            staged_index.has_path("scripts/check_upstream_purity.py")
            if staged_index is not None
            else (resolved_repo / "scripts" / "check_upstream_purity.py").is_file()
        )
        if has_purity_script:
            import check_upstream_purity

            purity_report = check_upstream_purity.run_purity_checks(
                repo_root=resolved_repo,
                fail_on_skip=True,
                staged_index=staged_index,
            )
            checks_summary.append({"name": "check_upstream_purity", "ok": purity_report.ok})
            for check in purity_report.checks:
                tag = check.status.value.upper()
                _emit(f"[{tag}] {check.name}: {check.summary}\n", json_output=json_output)
                for violation in check.violations:
                    _emit_err(f"  - {violation}\n", json_output=json_output)
            if not purity_report.ok:
                _emit_err(
                    "Remediation: fix reported purity violation(s) and re-run python3 scripts/check_upstream_purity.py --fail-on-skip\n",
                    json_output=json_output,
                )
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                return 1, {"ok": False, "elapsed_ms": round(elapsed_ms, 2), "checks": checks_summary}

        has_manifest_script = (
            staged_index.has_path("scripts/verification_manifest.py")
            if staged_index is not None
            else (resolved_repo / "scripts" / "verification_manifest.py").is_file()
        )
        if has_manifest_script:
            import verification_manifest

            vm_violations = verification_manifest.check_verification_manifests(
                resolved_repo,
                staged=staged,
                staged_index=staged_index,
            )
            vm_ok = not vm_violations
            checks_summary.append({"name": "verification_manifest", "ok": vm_ok})
            vm_summary = {
                "status": "PASS" if vm_ok else "FAIL",
                "violations": len(vm_violations),
            }
            _emit(
                f"verification-manifest summary: {json.dumps(vm_summary)}\n",
                json_output=json_output,
            )
            for item in vm_violations:
                _emit_err(f"  - {item}\n", json_output=json_output)
            if not vm_ok:
                _emit_err(
                    "Remediation: re-run affected verify_agystack.py drives, then run uv run python scripts/verification_manifest.py --update --proof <proof.json>\n",
                    json_output=json_output,
                )
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                return 1, {"ok": False, "elapsed_ms": round(elapsed_ms, 2), "checks": checks_summary}

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return 0, {"ok": True, "elapsed_ms": round(elapsed_ms, 2), "checks": checks_summary}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run all pre-commit guardrail checks in a single Python process."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=_TOOL_REPO_ROOT,
        help="Repository root directory.",
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Inspect staged git index blobs instead of working-tree files.",
    )
    parser.add_argument(
        "--roots",
        nargs="+",
        default=None,
        help="Portability scan roots (relative to --repo-root or absolute).",
    )
    parser.add_argument(
        "--include-tests",
        action="store_true",
        help="Also scan test files in windows_portability_ast.",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    roots = [Path(raw) for raw in args.roots] if args.roots is not None else None
    try:
        rc, payload = run_pre_commit(
            repo_root=args.repo_root,
            staged=bool(args.staged),
            roots=roots,
            include_tests=bool(args.include_tests),
            json_output=bool(args.json_output),
        )
    except (OSError, RuntimeError, ValueError) as exc:
        if args.json_output:
            sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}, indent=2) + "\n")
        else:
            sys.stderr.write(f"run_pre_commit error: {exc}\n")
        return 1
    if args.json_output:
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
