#!/usr/bin/env python3
"""Verify three-layer upstream purity and Cursor-to-Antigravity boundary integrity."""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import importlib.util as _importlib_util

_REPO_ROOT_PATH = Path(__file__).resolve().parent.parent
_mb_spec = _importlib_util.spec_from_file_location(
    "_agystack_module_bootstrap",
    _REPO_ROOT_PATH / "tools" / "guardrails" / "module_bootstrap.py",
)
if _mb_spec is None or _mb_spec.loader is None:
    raise RuntimeError("unable to load tools/guardrails/module_bootstrap.py")
_mb_mod = _importlib_util.module_from_spec(_mb_spec)
_mb_spec.loader.exec_module(_mb_mod)
_mb_mod.evict_foreign_siblings(Path(__file__), repo_root=_REPO_ROOT_PATH)

from _git_sync_common import (
    TRAILER_COMMIT_RE as _TRAILER_COMMIT_RE,
    display_path as _display_path,
    shas_match as _shas_match,
)
from _purity_git_objects import (
    AGYSTACK_ONLY_SKILLS as AGYSTACK_ONLY_SKILLS,
    EXEMPT_SKILL_FILES as EXEMPT_SKILL_FILES,
    EXEMPT_SKILL_PREFIXES as EXEMPT_SKILL_PREFIXES,
    CheckResult as CheckResult,
    CheckStatus as CheckStatus,
    PurityReport as PurityReport,
    _GitBatchObjectReader as _GitBatchObjectReader,
    _discover_principle_files as _discover_principle_files,
    _extract_approved_pstack_shas as _extract_approved_pstack_shas,
    _git_commits_by_path as _git_commits_by_path,
    _git_show_bytes as _git_show_bytes,
    _load_json_dict as _load_json_dict,
    _load_json_dict_from_staged as _load_json_dict_from_staged,
    _read_target_bytes as _read_target_bytes,
    _run_git as _run_git,
    _sha256_bytes as _sha256_bytes,
    _use_object_reader as _use_object_reader,
    is_exempt_skill_path as is_exempt_skill_path,
)
from _purity_markdown_checks import (
    ANTIGRAVITY_TOOL_ALLOWLIST as ANTIGRAVITY_TOOL_ALLOWLIST,
    BANNED_ANTIGRAVITY_TOOL_PATTERNS as BANNED_ANTIGRAVITY_TOOL_PATTERNS,
    BANNED_CURSOR_RE as BANNED_CURSOR_RE,
    DOT_CURSOR_RE as DOT_CURSOR_RE,
    LEGACY_TOOL_ARG_RE as LEGACY_TOOL_ARG_RE,
    NEGATIVE_CURSOR_GLOB_RE as NEGATIVE_CURSOR_GLOB_RE,
    _iter_layer2_markdown_docs as _iter_layer2_markdown_docs,
    _iter_markdown_docs as _iter_markdown_docs,
    check_antigravity_tool_allowlist as check_antigravity_tool_allowlist,
    check_cursor_leakage as check_cursor_leakage,
)
from _purity_model_overlay import (
    _scan_tools_public_safety as _scan_tools_public_safety,
    check_model_and_overlay_purity as check_model_and_overlay_purity,
)
from tools.guardrails.git_index import StagedIndexSnapshot
from tools.guardrails.win_compat import is_link_or_junction

def _load_json_for_mode(
    repo_root: Path,
    target_path: Path,
    label: str,
    staged_index: StagedIndexSnapshot | None,
) -> dict[str, Any]:
    if staged_index is not None:
        resolved_repo = repo_root.resolve()
        resolved_target = target_path.resolve()
        if resolved_target.is_relative_to(resolved_repo):
            rel_posix = resolved_target.relative_to(resolved_repo).as_posix()
            return _load_json_dict_from_staged(staged_index, rel_posix, label)
    return _load_json_dict(target_path, label)


def check_pstack_base_parity(
    *,
    repo_root: Path,
    manifest: dict[str, Any],
    hashes_path: Path,
    pstack_dir: Path | None = None,
    target_ref: str | None = None,
    object_reader: _GitBatchObjectReader | None = None,
    staged_index: StagedIndexSnapshot | None = None,
) -> CheckResult:
    """Check 1: Verify pstack_sha parity, 24 principle skills, and SHA-256 digests."""
    try:
        hashes_doc = _load_json_for_mode(
            repo_root, hashes_path, "pstack base hashes", staged_index
        )
    except ValueError as exc:
        return CheckResult(
            name="pstack_base_parity",
            status=CheckStatus.FAIL,
            summary=str(exc),
            violations=[str(exc)],
        )

    violations: list[str] = []
    manifest_sha = str(manifest.get("pstack_sha", "")).strip()
    hashes_sha = str(hashes_doc.get("pstack_sha", "")).strip()
    if not manifest_sha or hashes_sha != manifest_sha:
        violations.append(
            f"pstack_sha mismatch: hashes={hashes_sha!r} != manifest={manifest_sha!r}"
        )

    recorded = hashes_doc.get("files")
    if not isinstance(recorded, dict) or not recorded:
        msg = f"{hashes_path} missing non-empty 'files' mapping"
        violations.append(msg)
        return CheckResult(
            name="pstack_base_parity",
            status=CheckStatus.FAIL,
            summary=msg,
            violations=violations,
        )

    declared_count = hashes_doc.get("file_count")
    if declared_count is not None and declared_count != len(recorded):
        violations.append(
            f"file_count mismatch in {hashes_path}: {declared_count} != {len(recorded)}"
        )

    principle_files = _discover_principle_files(
        repo_root, target_ref, staged_index=staged_index
    )
    if len(principle_files) < 24:
        violations.append(
            f"Expected at least 24 principle-*/SKILL.md files, found {len(principle_files)}"
        )
    for rel in principle_files:
        if rel not in recorded:
            violations.append(
                f"Principle file missing from base hashes: {_display_path(rel)}"
            )

    if pstack_dir is not None:
        if not pstack_dir.is_dir():
            violations.append(f"--pstack-dir does not exist: {pstack_dir}")
        else:
            git_head = _run_git(pstack_dir, ["rev-parse", "HEAD"], check=False)
            if git_head.returncode == 0:
                actual_head = git_head.stdout.strip()
                if actual_head != manifest_sha:
                    violations.append(
                        f"--pstack-dir HEAD {actual_head} != manifest pstack_sha {manifest_sha}"
                    )

    reader_ctx: contextlib.AbstractContextManager[_GitBatchObjectReader | None] = (
        _use_object_reader(repo_root, object_reader)
        if target_ref is not None and staged_index is None
        else contextlib.nullcontext(None)
    )
    with reader_ctx as active_reader:
        for rel_posix, expected_sha in sorted(recorded.items()):
            if not isinstance(expected_sha, str) or len(expected_sha) != 64:
                violations.append(
                    f"Invalid SHA-256 entry for {rel_posix}: {expected_sha!r}"
                )
                continue
            if staged_index is not None:
                if staged_index.is_staged_symlink(rel_posix):
                    violations.append(f"Symlinked base file not allowed: {rel_posix}")
                    continue
            elif target_ref is None and is_link_or_junction(repo_root / rel_posix):
                violations.append(f"Symlinked base file not allowed: {rel_posix}")
                continue
            data = _read_target_bytes(
                repo_root,
                rel_posix,
                target_ref,
                object_reader=active_reader,
                staged_index=staged_index,
            )
            if data is None:
                violations.append(f"Missing tracked base file in repo: {rel_posix}")
                continue
            actual_sha = _sha256_bytes(data)
            if actual_sha != expected_sha:
                violations.append(
                    f"Hash mismatch for {rel_posix}: actual={actual_sha[:12]} expected={expected_sha[:12]}"
                )
            if pstack_dir is not None and pstack_dir.is_dir():
                upstream_path = pstack_dir / rel_posix
                if not upstream_path.is_file():
                    violations.append(f"Missing file in --pstack-dir: {rel_posix}")
                else:
                    upstream_sha = _sha256_bytes(upstream_path.read_bytes())
                    if upstream_sha != expected_sha:
                        violations.append(
                            f"--pstack-dir mismatch for {rel_posix}: "
                            f"pstack={upstream_sha[:12]} recorded={expected_sha[:12]}"
                        )

    if violations:
        return CheckResult(
            name="pstack_base_parity",
            status=CheckStatus.FAIL,
            summary=f"{len(violations)} pstack base parity violation(s)",
            violations=violations,
        )

    live_note = f" + live --pstack-dir ({pstack_dir})" if pstack_dir else ""
    return CheckResult(
        name="pstack_base_parity",
        status=CheckStatus.PASS,
        summary=(
            f"Verified {len(recorded)} pstack base hashes ({len(principle_files)} principles)"
            f" at {manifest_sha[:12]}{live_note}"
        ),
    )



def check_fork_pollution(
    *,
    repo_root: Path,
    manifest: dict[str, Any],
    base_ref: str | None = None,
    target_ref: str | None = None,
    object_reader: _GitBatchObjectReader | None = None,
    staged_index: StagedIndexSnapshot | None = None,
) -> CheckResult:
    """Check 2: Ensure pstack-origin skills have zero unapproved fork edits."""
    if staged_index is not None and target_ref is not None:
        msg = "--staged cannot be combined with --target-ref"
        return CheckResult(
            name="fork_pollution_guard",
            status=CheckStatus.FAIL,
            summary=msg,
            violations=[msg],
        )

    staged_violations: list[str] = []
    if staged_index is not None:
        for rel_posix in sorted(staged_index.all_diff_paths):
            if rel_posix.startswith("skills/") and not is_exempt_skill_path(rel_posix):
                staged_violations.append(
                    f"Staged fork edit in pstack-origin skill path: {_display_path(rel_posix)}"
                )

    resolved_base = (base_ref or str(manifest.get("agystack_sha", ""))).strip()
    resolved_target = (target_ref or "HEAD").strip()
    if not resolved_base:
        msg = "Manifest missing agystack_sha and no --base-ref provided"
        all_viols = [*staged_violations, msg]
        return CheckResult(
            name="fork_pollution_guard",
            status=CheckStatus.FAIL,
            summary=msg,
            violations=all_viols,
        )

    base_probe = _run_git(
        repo_root, ["rev-parse", "--verify", f"{resolved_base}^{{commit}}"], check=False
    )
    target_probe = _run_git(
        repo_root,
        ["rev-parse", "--verify", f"{resolved_target}^{{commit}}"],
        check=False,
    )
    if base_probe.returncode != 0 or target_probe.returncode != 0:
        if staged_violations:
            return CheckResult(
                name="fork_pollution_guard",
                status=CheckStatus.FAIL,
                summary=f"{len(staged_violations)} unapproved fork modification(s) on pstack-origin skills",
                violations=staged_violations,
            )
        return CheckResult(
            name="fork_pollution_guard",
            status=CheckStatus.SKIP,
            summary=(
                f"Skipped git-history check: base {resolved_base[:12]} or target "
                f"{resolved_target[:12]} unavailable in local git history"
            ),
        )

    base_sha = base_probe.stdout.strip()
    target_sha = target_probe.stdout.strip()
    anc_proc = _run_git(
        repo_root, ["merge-base", "--is-ancestor", base_sha, target_sha], check=False
    )
    if anc_proc.returncode != 0:
        if staged_violations:
            return CheckResult(
                name="fork_pollution_guard",
                status=CheckStatus.FAIL,
                summary=f"{len(staged_violations)} unapproved fork modification(s) on pstack-origin skills",
                violations=staged_violations,
            )
        return CheckResult(
            name="fork_pollution_guard",
            status=CheckStatus.SKIP,
            summary=(
                f"Skipped git-history check: {base_sha[:12]} is not an ancestor of "
                f"{target_sha[:12]}"
            ),
        )

    approved_shas = _extract_approved_pstack_shas(manifest)
    diff_proc = _run_git(
        repo_root,
        [
            "-c",
            "core.quotePath=false",
            "diff",
            "-z",
            "--name-only",
            base_sha,
            target_sha,
            "--",
            "skills",
        ],
    )
    changed_paths = [p for p in diff_proc.stdout.split("\x00") if p]
    non_exempt_paths = [
        rel_posix
        for rel_posix in sorted(changed_paths)
        if not is_exempt_skill_path(rel_posix)
    ]

    violations: list[str] = []
    checked_count = len(non_exempt_paths)
    if non_exempt_paths:
        commits_by_path = _git_commits_by_path(
            repo_root, base_sha, target_sha, set(non_exempt_paths)
        )
        with _use_object_reader(repo_root, object_reader) as active_reader:
            for rel_posix in non_exempt_paths:
                display_rel = _display_path(rel_posix)
                commits = commits_by_path.get(rel_posix, [])
                if not commits:
                    violations.append(
                        f"{display_rel}: differs from {base_sha[:12]} with no attributing non-merge commit"
                    )
                    continue
                base_blob = active_reader.read_blob(base_sha, rel_posix)
                final_blob = active_reader.read_blob(target_sha, rel_posix)
                if base_blob is None and final_blob is None:
                    violations.append(
                        f"{display_rel}: reported changed between {base_sha[:12]} and "
                        f"{target_sha[:12]} but blob unreadable at both base and target"
                    )
                    continue
                clean_blob = base_blob
                unapproved: list[str] = []
                for commit_sha, message in reversed(commits):
                    cur_blob = active_reader.read_blob(commit_sha, rel_posix)
                    trailers = [m.lower() for m in _TRAILER_COMMIT_RE.findall(message)]
                    is_approved = any(
                        _shas_match(trailer, approved)
                        for trailer in trailers
                        for approved in approved_shas
                    )
                    if is_approved and not unapproved:
                        clean_blob = cur_blob
                    elif cur_blob == clean_blob:
                        unapproved.clear()
                    else:
                        unapproved.append(commit_sha[:12])
                if final_blob == clean_blob:
                    unapproved.clear()
                elif unapproved:
                    violations.append(
                        f"{display_rel}: modified in commit(s) {', '.join(unapproved)} without "
                        f"matching Upstream-Pstack-Commit trailer"
                    )
                else:
                    violations.append(
                        f"{display_rel}: blob at {target_sha[:12]} diverges from approved "
                        f"watermark (unattributed merge edit)"
                    )

    if staged_index is not None:
        violations.extend(staged_violations)
    elif target_ref is None:
        wt_diff = _run_git(
            repo_root,
            [
                "-c",
                "core.quotePath=false",
                "diff",
                "-z",
                "--name-only",
                "HEAD",
                "--",
                "skills",
            ],
        )
        wt_cached = _run_git(
            repo_root,
            [
                "-c",
                "core.quotePath=false",
                "diff",
                "-z",
                "--cached",
                "--name-only",
                "HEAD",
                "--",
                "skills",
            ],
        )
        wt_untracked = _run_git(
            repo_root,
            [
                "-c",
                "core.quotePath=false",
                "ls-files",
                "-z",
                "--others",
                "--exclude-standard",
                "--",
                "skills",
            ],
        )
        dirty_paths = {
            p
            for p in (
                *wt_diff.stdout.split("\x00"),
                *wt_cached.stdout.split("\x00"),
                *wt_untracked.stdout.split("\x00"),
            )
            if p
        }
        for rel_posix in sorted(dirty_paths):
            if not is_exempt_skill_path(rel_posix):
                violations.append(
                    f"{_display_path(rel_posix)}: uncommitted modification on pstack-origin skill"
                )

    if violations:
        return CheckResult(
            name="fork_pollution_guard",
            status=CheckStatus.FAIL,
            summary=f"{len(violations)} unapproved fork modification(s) on pstack-origin skills",
            violations=violations,
        )

    return CheckResult(
        name="fork_pollution_guard",
        status=CheckStatus.PASS,
        summary=(
            f"Verified zero unapproved fork edits across {checked_count} ported "
            f"pstack-origin file(s) since {base_sha[:12]}"
        ),
    )



def run_purity_checks(
    *,
    repo_root: Path,
    manifest_path: Path | None = None,
    hashes_path: Path | None = None,
    pstack_dir: Path | None = None,
    base_ref: str | None = None,
    target_ref: str | None = None,
    fail_on_skip: bool = False,
    staged_index: StagedIndexSnapshot | None = None,
) -> PurityReport:
    if staged_index is not None and target_ref is not None:
        raise ValueError("--staged cannot be combined with --target-ref")
    resolved_manifest = manifest_path or (repo_root / ".agystack-sync" / "manifest.json")
    resolved_hashes = hashes_path or (
        repo_root / ".agystack-sync" / "pstack_base_hashes.json"
    )
    try:
        manifest = _load_json_for_mode(
            repo_root, resolved_manifest, "sync manifest", staged_index
        )
    except ValueError as exc:
        return PurityReport(
            checks=[
                CheckResult(
                    name="manifest_load",
                    status=CheckStatus.FAIL,
                    summary=str(exc),
                    violations=[str(exc)],
                )
            ],
            fail_on_skip=fail_on_skip,
        )

    with _GitBatchObjectReader(repo_root) as object_reader:
        checks = [
            check_pstack_base_parity(
                repo_root=repo_root,
                manifest=manifest,
                hashes_path=resolved_hashes,
                pstack_dir=pstack_dir,
                target_ref=target_ref,
                object_reader=object_reader,
                staged_index=staged_index,
            ),
            check_fork_pollution(
                repo_root=repo_root,
                manifest=manifest,
                base_ref=base_ref,
                target_ref=target_ref,
                object_reader=object_reader,
                staged_index=staged_index,
            ),
            check_cursor_leakage(
                repo_root=repo_root,
                target_ref=target_ref,
                object_reader=object_reader,
                staged_index=staged_index,
            ),
            check_antigravity_tool_allowlist(
                repo_root=repo_root,
                target_ref=target_ref,
                object_reader=object_reader,
                staged_index=staged_index,
            ),
            check_model_and_overlay_purity(
                repo_root=repo_root,
                target_ref=target_ref,
                object_reader=object_reader,
                staged_index=staged_index,
            ),
        ]
    return PurityReport(checks=checks, fail_on_skip=fail_on_skip)


def _resolve_repo_root(repo_arg: str | None) -> Path:
    if repo_arg:
        return Path(repo_arg).resolve()
    cwd = Path.cwd().resolve()
    if (cwd / ".agystack-sync" / "manifest.json").is_file():
        return cwd
    return Path(__file__).resolve().parent.parent


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify upstream pstack base purity and agystack ACL isolation."
    )
    parser.add_argument("--repo", default=None, help="Path to agystack repository root.")
    parser.add_argument(
        "--manifest", default=None, help="Path to .agystack-sync/manifest.json."
    )
    parser.add_argument(
        "--hashes", default=None, help="Path to .agystack-sync/pstack_base_hashes.json."
    )
    parser.add_argument(
        "--pstack-dir",
        default=None,
        help="Optional local upstream pstack checkout for live byte-parity cross-check.",
    )
    parser.add_argument(
        "--base-ref",
        default=None,
        help="Override manifest agystack_sha for Check 2 git history audit.",
    )
    parser.add_argument(
        "--target-ref",
        default=None,
        help="Optional git ref/SHA to audit instead of the working tree.",
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Audit staged git index blobs instead of the working tree.",
    )
    parser.add_argument(
        "--fail-on-skip",
        action="store_true",
        help="Exit non-zero if any purity check is skipped (e.g., unavailable git history).",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.staged and args.target_ref is not None:
        sys.stderr.write("check_upstream_purity error: --staged cannot be combined with --target-ref\n")
        return 2
    repo_root = _resolve_repo_root(args.repo)

    manifest_path = Path(args.manifest).resolve() if args.manifest else None
    hashes_path = Path(args.hashes).resolve() if args.hashes else None
    pstack_dir = Path(args.pstack_dir).resolve() if args.pstack_dir else None

    if args.staged:
        with StagedIndexSnapshot.from_repo(repo_root) as staged_index:
            report = run_purity_checks(
                repo_root=repo_root,
                manifest_path=manifest_path,
                hashes_path=hashes_path,
                pstack_dir=pstack_dir,
                base_ref=args.base_ref,
                target_ref=args.target_ref,
                fail_on_skip=args.fail_on_skip,
                staged_index=staged_index,
            )
    else:
        report = run_purity_checks(
            repo_root=repo_root,
            manifest_path=manifest_path,
            hashes_path=hashes_path,
            pstack_dir=pstack_dir,
            base_ref=args.base_ref,
            target_ref=args.target_ref,
            fail_on_skip=args.fail_on_skip,
        )

    if args.json_output:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        for check in report.checks:
            tag = check.status.value.upper()
            print(f"[{tag}] {check.name}: {check.summary}")
            for violation in check.violations:
                print(f"  - {violation}", file=sys.stderr)

    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
