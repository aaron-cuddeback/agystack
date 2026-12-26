#!/usr/bin/env python3
"""Idempotent bootstrapper for repo git hooks, policy ledger, and starter configs."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import stat
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.guardrails.win_compat import atomic_write_text, is_link_or_junction


def _render_pre_commit_hook(portability_roots: Sequence[str]) -> str:
    cleaned = [str(r).strip() for r in portability_roots if str(r).strip()]
    roots_args = " ".join(shlex.quote(r) for r in (cleaned or ["tools", "scripts"]))
    return f"""#!/bin/sh
set -eu

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || true)"
if [ -z "$REPO_ROOT" ]; then
    HOOK_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && (pwd -W 2>/dev/null || pwd))"
    REPO_ROOT="$(CDPATH='' cd -- "$HOOK_DIR/.." && (pwd -W 2>/dev/null || pwd))"
fi

find_python() {{
    for cmd in python3 python; do
        if command -v "$cmd" >/dev/null 2>&1 && "$cmd" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1; then
            printf '%s' "$cmd"
            return 0
        fi
    done
    if command -v py >/dev/null 2>&1 && py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1; then
        printf '%s' "py -3"
        return 0
    fi
    return 1
}}

PY_CMD="$(find_python || true)"
if [ -z "$PY_CMD" ]; then
    echo "ERROR: Python 3.11+ interpreter not found on PATH (tried python3, python, py -3)." >&2
    exit 1
fi

run_py() {{
    case "$PY_CMD" in
        "py -3") py -3 -s "$@" ;;
        *) "$PY_CMD" -s "$@" ;;
    esac
}}

if [ -f "$REPO_ROOT/tools/guardrails/run_pre_commit.py" ]; then
    run_py "$REPO_ROOT/tools/guardrails/run_pre_commit.py" --repo-root "$REPO_ROOT" --staged --roots {roots_args}
    exit 0
fi

if [ -f "$REPO_ROOT/tools/guardrails/windows_portability_ast.py" ]; then
    run_py "$REPO_ROOT/tools/guardrails/windows_portability_ast.py" --repo-root "$REPO_ROOT" --staged --roots {roots_args}
fi

if [ -f "$REPO_ROOT/tools/guardrails/policy_exceptions.py" ] && [ -f "$REPO_ROOT/policy/exceptions.json" ]; then
    run_py "$REPO_ROOT/tools/guardrails/policy_exceptions.py" --repo-root "$REPO_ROOT" --file "$REPO_ROOT/policy/exceptions.json" --staged
fi

if [ -f "$REPO_ROOT/tools/guardrails/formal_runner/sync_runners.py" ]; then
    if [ -d "$REPO_ROOT/formal/lib" ] || [ -d "$REPO_ROOT/h2f/formal/lib" ]; then
        run_py "$REPO_ROOT/tools/guardrails/formal_runner/sync_runners.py" --target-root "$REPO_ROOT" --check --staged
    fi
fi

if [ -f "$REPO_ROOT/scripts/check_upstream_purity.py" ]; then
    if ! run_py "$REPO_ROOT/scripts/check_upstream_purity.py" --repo "$REPO_ROOT" --staged --fail-on-skip; then
        echo "Remediation: fix reported purity violation(s) and re-run python3 scripts/check_upstream_purity.py --fail-on-skip" >&2
        exit 1
    fi
fi

if [ -f "$REPO_ROOT/scripts/verification_manifest.py" ]; then
    if ! run_py "$REPO_ROOT/scripts/verification_manifest.py" --root "$REPO_ROOT" --staged --check; then
        echo "Remediation: re-run affected verify_agystack.py drives, then run uv run python scripts/verification_manifest.py --update --proof <proof.json>" >&2
        exit 1
    fi
fi
"""


PRE_COMMIT_TEMPLATE = _render_pre_commit_hook(["tools", "scripts"])

EXCEPTIONS_STUB: dict[str, object] = {
    "schema_version": 1,
    "max_concurrent_open": 2,
    "exceptions": [],
}


@dataclass(frozen=True)
class BootstrapResult:
    repo_root: str
    created: tuple[str, ...]
    updated: tuple[str, ...]
    unchanged: tuple[str, ...]
    hooks_path: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": True,
            "repo_root": self.repo_root,
            "created": list(self.created),
            "updated": list(self.updated),
            "unchanged": list(self.unchanged),
            "hooks_path": self.hooks_path,
        }


def _detect_formal_dir(repo_root: Path) -> str:
    if (repo_root / "h2f" / "formal").is_dir() and not (repo_root / "formal").is_dir():
        return "h2f/formal"
    return "formal"


def _detect_portability_roots(repo_root: Path) -> list[str]:
    candidates = ("tools", "scripts", "skills", ".agents", "formal", "tests", "src", "h2f")
    existing = [name for name in candidates if (repo_root / name).is_dir()]
    return existing or ["tools", "scripts"]


def _configured_portability_roots(repo_root: Path) -> list[str] | None:
    guardrails_cfg = repo_root / "policy" / "guardrails.json"
    if not guardrails_cfg.is_file() or is_link_or_junction(guardrails_cfg):
        return None
    try:
        loaded = json.loads(guardrails_cfg.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    roots = loaded.get("portability_roots") if isinstance(loaded, dict) else None
    if isinstance(roots, list) and roots and all(isinstance(r, str) and r.strip() for r in roots):
        return [r.strip() for r in roots]
    return None


def _ensure_executable(path: Path) -> None:
    if os.name == "nt":
        return
    cur_mode = stat.S_IMODE(path.stat().st_mode)
    target_mode = cur_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    if target_mode != cur_mode:
        os.chmod(path, target_mode)


def _write_if_needed(
    repo_root: Path,
    rel_path: str,
    content: str,
    *,
    overwrite_existing: bool,
    executable: bool,
    created: list[str],
    updated: list[str],
    unchanged: list[str],
) -> None:
    target = repo_root / rel_path
    if is_link_or_junction(target) or is_link_or_junction(target.parent):
        raise RuntimeError(f"refusing symlinked guardrail target: {target}")
    existed = target.exists()
    if existed:
        current = target.read_text(encoding="utf-8")
        if current == content:
            if executable:
                _ensure_executable(target)
            unchanged.append(rel_path)
            return
        if not overwrite_existing:
            if executable:
                _ensure_executable(target)
            unchanged.append(rel_path)
            return
    atomic_write_text(target, content, normalize_lf=True)
    if executable:
        _ensure_executable(target)
    if existed:
        updated.append(rel_path)
    else:
        created.append(rel_path)


def bootstrap_repository(
    repo_root: Path,
    *,
    configure_git_hooks: bool = True,
    force: bool = False,
) -> BootstrapResult:
    root = repo_root.resolve()
    if not root.is_dir():
        raise RuntimeError(f"repo root does not exist: {root}")

    created: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []

    detected_roots = _detect_portability_roots(root)
    hook_roots = (
        detected_roots
        if force
        else (_configured_portability_roots(root) or detected_roots)
    )
    _write_if_needed(
        root,
        ".githooks/pre-commit",
        _render_pre_commit_hook(hook_roots),
        overwrite_existing=force,
        executable=True,
        created=created,
        updated=updated,
        unchanged=unchanged,
    )

    _write_if_needed(
        root,
        "policy/exceptions.json",
        json.dumps(EXCEPTIONS_STUB, indent=2) + "\n",
        overwrite_existing=force,
        executable=False,
        created=created,
        updated=updated,
        unchanged=unchanged,
    )

    starter_cfg = {
        "schema_version": 1,
        "portability_roots": detected_roots,
        "exceptions_file": "policy/exceptions.json",
        "formal_dir": _detect_formal_dir(root),
    }
    _write_if_needed(
        root,
        "policy/guardrails.json",
        json.dumps(starter_cfg, indent=2) + "\n",
        overwrite_existing=force,
        executable=False,
        created=created,
        updated=updated,
        unchanged=unchanged,
    )

    hooks_path: str | None = None
    if configure_git_hooks and (root / ".git").exists():
        cur_proc = subprocess.run(
            ["git", "-C", str(root), "config", "--local", "--get", "core.hooksPath"],
            capture_output=True,
            text=True,
            check=False,
        )
        current_hooks = cur_proc.stdout.strip() if cur_proc.returncode == 0 else ""
        if current_hooks != ".githooks":
            set_proc = subprocess.run(
                ["git", "-C", str(root), "config", "--local", "core.hooksPath", ".githooks"],
                capture_output=True,
                text=True,
                check=False,
            )
            if set_proc.returncode != 0:
                raise RuntimeError(
                    f"failed to set git core.hooksPath: {set_proc.stderr.strip()}"
                )
        hooks_path = ".githooks"

    return BootstrapResult(
        repo_root=str(root),
        created=tuple(created),
        updated=tuple(updated),
        unchanged=tuple(unchanged),
        hooks_path=hooks_path,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Idempotently initialize .githooks/pre-commit and policy/ guardrail stubs."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path.cwd(),
        help="Target repository root directory.",
    )
    parser.add_argument(
        "--no-git-config",
        action="store_true",
        help="Skip setting git config --local core.hooksPath .githooks.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite customized policy/exceptions.json and policy/guardrails.json.",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        result = bootstrap_repository(
            args.repo_root,
            configure_git_hooks=not bool(args.no_git_config),
            force=bool(args.force),
        )
    except (OSError, RuntimeError) as exc:
        sys.stderr.write(f"bootstrap_guardrails error: {exc}\n")
        return 1

    if args.json_output:
        sys.stdout.write(json.dumps(result.to_dict(), indent=2) + "\n")
    else:
        sys.stdout.write(
            f"[PASS] bootstrap_guardrails: created={len(result.created)} "
            f"updated={len(result.updated)} unchanged={len(result.unchanged)} "
            f"hooks_path={result.hooks_path}\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
