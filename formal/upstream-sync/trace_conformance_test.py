#!/usr/bin/env python3
"""TLC trace conformance tests binding real upstream_sync.reconcile() to UpstreamSync.tla."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import upstream_sync  # noqa: E402

EXPECTED_TLA_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
UPSTREAM_SYNC_FORMAL_DIR = Path(__file__).resolve().parent


def resolve_tla_jar() -> Path:
    candidates: list[Path] = []
    env_jar = os.environ.get("TLA2TOOLS_JAR") or os.environ.get("TLA2TOOLS")
    if env_jar:
        candidates.append(Path(env_jar))
    cache_base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    candidates.append(cache_base / "h2f-tla" / "tla2tools-1.7.4.jar")
    candidates.append(cache_base / "agystack-tla" / "tla2tools-1.7.4.jar")

    for cand in candidates:
        if cand.is_file():
            digest = hashlib.sha256(cand.read_bytes()).hexdigest()
            if digest == EXPECTED_TLA_SHA256:
                return cand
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
            if isinstance(val, bool):
                rendered = "TRUE" if val else "FALSE"
            else:
                rendered = str(val)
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


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}")
    return proc.stdout.strip()


def _init_repo(path: Path, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch, str(path)], check=True, capture_output=True, text=True)
    _git(path, "config", "user.name", "Sync Formal Test")
    _git(path, "config", "user.email", "sync-formal@example.com")


def _commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", *files.keys())
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _tla_set(items: set[str]) -> str:
    if not items:
        return "{}"
    return "{" + ", ".join(f'"{x}"' for x in sorted(items)) + "}"


def _trace_reconcile(
    *,
    manifest_path: Path,
    repo_root: Path,
    agystack_ref: str,
    sha_to_kind: dict[str, str],
    present_kinds: set[str],
    pstack_sha: str | None = None,
    dry_run: bool = False,
) -> tuple[dict[str, Any] | None, BaseException | None, list[dict[str, str]]]:
    steps: list[dict[str, str]] = []
    orig_run_git = upstream_sync._run_git
    state: dict[str, Any] = {
        "in_rebuild": False,
        "in_fast_path": False,
        "manifest_staged": False,
        "manifest_committed": False,
        "swapped": False,
        "rolling_back": False,
        "current_cp_kind": None,
        "temp_branch": None,
    }

    def wrapped_run_git(
        repo: Path,
        args: Any,
        *,
        check: bool = True,
        extra_config: Any = (),
    ) -> subprocess.CompletedProcess[str]:
        arg_list = list(args)
        try:
            proc = orig_run_git(repo, args, check=check, extra_config=extra_config)
        except BaseException:
            if state["in_fast_path"] and arg_list[:1] == ["commit"]:
                steps.append(
                    {
                        "action": "FastPathCommitFail",
                        "post": 'phase\' = "fast_path_rolling_back"',
                    }
                )
            elif state["in_rebuild"] and state["manifest_staged"] and arg_list[:1] == ["commit"]:
                steps.append(
                    {
                        "action": "CommitManifestFail",
                        "post": 'phase\' = "rolling_back" /\\ worktreeDirty\' = TRUE',
                    }
                )
                state["rolling_back"] = True
            raise

        if arg_list[:2] == ["merge-base", "--is-ancestor"]:
            return proc

        if len(arg_list) >= 3 and arg_list[0] == "checkout" and arg_list[1] == "-B":
            branch_name = arg_list[2]
            if branch_name.startswith("_agystack-reconcile-"):
                state["in_rebuild"] = True
                state["temp_branch"] = branch_name
                steps.append(
                    {
                        "action": f"BeginRebuild({_tla_set(present_kinds)})",
                        "post": 'phase\' = "rebuilding" /\\ tempBranchExists\' = TRUE /\\ headAt\' = "temp"',
                    }
                )
            elif state["in_rebuild"] and not state["rolling_back"]:
                if not state["manifest_staged"] and not state["manifest_committed"]:
                    steps.append(
                        {
                            "action": "SkipUnchangedManifest",
                            "post": 'phase\' = "manifest_committed" /\\ manifestState\' = "updated"',
                        }
                    )
                    state["manifest_committed"] = True
                steps.append(
                    {
                        "action": "SwapOrigBranch",
                        "post": 'phase\' = "swapped" /\\ origBranchAt\' = "rebuilt" /\\ headAt\' = "orig"',
                    }
                )
                state["swapped"] = True
        elif arg_list[:1] == ["cherry-pick"]:
            sub = arg_list[1] if len(arg_list) > 1 else ""
            if sub == "--skip":
                kind = state["current_cp_kind"] or "fork_only"
                steps.append(
                    {
                        "action": f'CherryPickSkipEmpty("{kind}")',
                        "post": f'"{kind}" \\in replayedCommits\'',
                    }
                )
                state["current_cp_kind"] = None
            elif sub == "--abort":
                if state["current_cp_kind"] is not None:
                    kind = state["current_cp_kind"]
                    steps.append(
                        {
                            "action": f'CherryPickConflict("{kind}")',
                            "post": 'phase\' = "rolling_back" /\\ worktreeDirty\' = TRUE',
                        }
                    )
                    state["rolling_back"] = True
                    state["current_cp_kind"] = None
            else:
                kind = sha_to_kind.get(sub, "fork_only")
                if proc.returncode == 0:
                    steps.append(
                        {
                            "action": f'CherryPickApply("{kind}")',
                            "post": f'"{kind}" \\in replayedCommits\'',
                        }
                    )
                else:
                    state["current_cp_kind"] = kind
        elif arg_list[:1] == ["add"] and len(arg_list) >= 2 and arg_list[1].endswith("manifest.json"):
            if state["in_rebuild"]:
                steps.append(
                    {
                        "action": "StageManifestOnTemp",
                        "post": 'phase\' = "manifest_staged" /\\ manifestState\' = "staged" /\\ worktreeDirty\' = TRUE',
                    }
                )
                state["manifest_staged"] = True
            else:
                state["in_fast_path"] = True
                steps.append(
                    {
                        "action": "BeginFastPath",
                        "post": 'phase\' = "fast_path_staged" /\\ manifestState\' = "staged" /\\ worktreeDirty\' = TRUE',
                    }
                )
        elif arg_list[:1] == ["commit"]:
            if state["in_fast_path"]:
                steps.append(
                    {
                        "action": "FastPathCommitOk",
                        "post": 'phase\' = "done" /\\ manifestState\' = "updated" /\\ worktreeDirty\' = FALSE',
                    }
                )
            elif state["in_rebuild"]:
                steps.append(
                    {
                        "action": "CommitManifestOk",
                        "post": 'phase\' = "manifest_committed" /\\ manifestState\' = "updated" /\\ worktreeDirty\' = FALSE',
                    }
                )
                state["manifest_committed"] = True
        elif arg_list[:2] == ["reset", "--hard"] and state["in_fast_path"]:
            steps.append(
                {
                    "action": "FastPathRollback",
                    "post": 'phase\' = "rolled_back" /\\ manifestState\' = "initial" /\\ worktreeDirty\' = FALSE',
                }
            )
        elif state["rolling_back"] and arg_list[:2] == ["checkout", "-f"]:
            steps.append(
                {
                    "action": "RollbackResetAndCheckout",
                    "post": 'phase\' = "rollback_cleaned" /\\ worktreeDirty\' = FALSE /\\ headAt\' = "orig" /\\ origBranchAt\' = "orig"',
                }
            )
        elif arg_list[:2] == ["branch", "-D"] and state["temp_branch"] and arg_list[2] == state["temp_branch"]:
            if state["rolling_back"]:
                steps.append(
                    {
                        "action": "RollbackDeleteTempBranch",
                        "post": 'phase\' = "rolled_back" /\\ tempBranchExists\' = FALSE',
                    }
                )
            elif state["swapped"]:
                steps.append(
                    {
                        "action": "DeleteTempBranch",
                        "post": 'phase\' = "done" /\\ tempBranchExists\' = FALSE',
                    }
                )

        return proc

    result: dict[str, Any] | None = None
    exc_caught: BaseException | None = None
    with patch.object(upstream_sync, "_run_git", side_effect=wrapped_run_git):
        try:
            result = upstream_sync.reconcile(
                manifest_path=manifest_path,
                repo_root=repo_root,
                agystack_ref=agystack_ref,
                pstack_sha=pstack_sha,
                dry_run=dry_run,
            )
        except BaseException as exc:
            exc_caught = exc

    if exc_caught is not None:
        if isinstance(exc_caught, upstream_sync.SyncError) and "not a descendant" in str(exc_caught):
            steps.append(
                {
                    "action": "RejectNonAncestor",
                    "post": 'phase\' = "rejected" /\\ ancestorOk\' = FALSE',
                }
            )
    elif result is not None:
        if result.get("dry_run"):
            steps.append(
                {
                    "action": f"RunDryRun({_tla_set(present_kinds)})",
                    "post": 'phase\' = "dry_run_done" /\\ dryRun\' = TRUE',
                }
            )
        elif not result.get("changed"):
            steps.append(
                {
                    "action": "NoOpReconcile",
                    "post": 'phase\' = "done"',
                }
            )

    return result, exc_caught, steps


class TestUpstreamSyncTraceConformance(unittest.TestCase):
    BASE_CONSTANTS: dict[str, str | int | bool] = {
        "EnforceAncestorGuard": True,
        "PreserveForkOnly": True,
        "KeepPartialMultiTrailer": True,
        "EnforceDryRunGuard": True,
        "ResetOnRollback": True,
    }

    def test_happy_rebuild_classification_and_dry_run_conform_to_tla(self) -> None:
        pstack_1366 = "4d5593ed7f5d978ab643800443aad3d8c131d289"
        pstack_1389 = "eb55343ae3a4756eb49fee9367d1e870992414b4"
        pstack_1422 = "aa9d1dfec8a1e0a24e6cd71fb4f85d8ce66e75cb"

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo)
            base_sha = _commit_files(
                repo,
                {"README.md": "base\n", "skills/statechart/SKILL.md": "orig\n"},
                "chore: base",
            )

            _git(repo, "checkout", "-b", "upstream-main", base_sha)
            up_1366 = _commit_files(
                repo,
                {"skills/statechart/lean.md": "lean upstream\n"},
                f"feat(statechart): land #1366 (#60)\n\nUpstream-Pstack-Commit: {pstack_1366}\nUpstream-Pstack-PR: #1366\n",
            )
            up_1389 = _commit_files(
                repo,
                {"skills/statechart/SKILL.md": "upstream 1389\n"},
                "docs(statechart): tighten prose (pstack #1389) (#61)",
            )

            _git(repo, "checkout", "main")
            manifest_path = repo / ".agystack-sync" / "manifest.json"
            manifest = {
                "schema_version": 1,
                "agystack_upstream": "https://github.com/jtaroreh/agystack.git",
                "agystack_sha": base_sha,
                "pstack_upstream": "https://github.com/cursor/plugins.git",
                "pstack_subdir": "pstack",
                "pstack_sha": base_sha,
                "cooldown_days": 0,
                "ported_pstack_commits": [],
            }
            _commit_files(
                repo,
                {".agystack-sync/manifest.json": json.dumps(manifest, indent=2) + "\n"},
                "chore(fork): init manifest",
            )
            fork_only_sha = _commit_files(
                repo,
                {"scripts/upstream_sync.py": "# fork-only\n"},
                f"chore(fork): add sync tool\n\nUpstream-Pstack-Commit: {pstack_1389}\nUpstream-Pstack-PR: #1389\n",
            )
            multi_partial_sha = _commit_files(
                repo,
                {"skills/no-prose/SKILL.md": "# No prose\n"},
                f"feat(skills): port #1366 and #1422\n\n"
                f"Upstream-Pstack-Commit: {pstack_1366}\nUpstream-Pstack-PR: #1366\n"
                f"Upstream-Pstack-Commit: {pstack_1422}\nUpstream-Pstack-PR: #1422\n",
            )
            absorbed_sha = _commit_files(
                repo,
                {"skills/statechart/SKILL.md": "local 1389\n"},
                f"docs(statechart): port #1389\n\nUpstream-Pstack-Commit: {pstack_1389}\nUpstream-Pstack-PR: #1389\n",
            )
            _commit_files(
                repo,
                {".agystack-sync/manifest.json": json.dumps({**manifest, "cooldown_days": 3}, indent=2) + "\n"},
                "docs(sync): set cooldown",
            )

            sha_to_kind = {
                fork_only_sha: "fork_only",
                multi_partial_sha: "multi_partial",
                absorbed_sha: "absorbed",
            }
            present_kinds = {"fork_only", "multi_partial", "absorbed", "manifest_only"}

            # 1. Dry-run leaves repo state untouched and validates against UpstreamSync.tla
            before_head = _git(repo, "rev-parse", "HEAD")
            before_manifest = manifest_path.read_text(encoding="utf-8")
            dry_res, dry_exc, dry_steps = _trace_reconcile(
                manifest_path=manifest_path,
                repo_root=repo,
                agystack_ref="upstream-main",
                sha_to_kind=sha_to_kind,
                present_kinds=present_kinds,
                dry_run=True,
            )
            self.assertIsNone(dry_exc)
            assert dry_res is not None
            self.assertTrue(dry_res["dry_run"])
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), before_head)
            self.assertEqual(manifest_path.read_text(encoding="utf-8"), before_manifest)
            self.assertEqual(_git(repo, "status", "--porcelain"), "")
            ok_dry, out_dry = validate_tla_trace(
                model_dir=UPSTREAM_SYNC_FORMAL_DIR,
                module_name="UpstreamSync",
                constants=self.BASE_CONSTANTS,
                steps=dry_steps,
            )
            self.assertTrue(ok_dry, out_dry)

            # 2. Live rebuild preserves fork-only + multi-partial, drops absorbed + manifest-only
            res, exc, steps = _trace_reconcile(
                manifest_path=manifest_path,
                repo_root=repo,
                agystack_ref="upstream-main",
                sha_to_kind=sha_to_kind,
                present_kinds=present_kinds,
            )
            self.assertIsNone(exc)
            assert res is not None
            self.assertEqual([c["sha"] for c in res["kept_commits"]], [fork_only_sha, multi_partial_sha])
            self.assertEqual([c["sha"] for c in res["dropped_commits"]], [absorbed_sha])
            self.assertEqual(_git(repo, "symbolic-ref", "--short", "HEAD"), "main")
            self.assertEqual(_git(repo, "status", "--porcelain"), "")
            self.assertEqual(_git(repo, "branch", "--list", "_agystack-reconcile-*"), "")
            self.assertTrue((repo / "scripts/upstream_sync.py").is_file())
            self.assertTrue((repo / "skills/no-prose/SKILL.md").is_file())
            self.assertEqual((repo / "skills/statechart/SKILL.md").read_text(encoding="utf-8"), "upstream 1389\n")
            updated = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["agystack_sha"], up_1389)
            by_pr = {e["pr"]: e for e in updated["ported_pstack_commits"]}
            self.assertEqual(by_pr[1366]["absorbed_by"], up_1366)
            self.assertEqual(by_pr[1422]["status"], "ported")

            ok_live, out_live = validate_tla_trace(
                model_dir=UPSTREAM_SYNC_FORMAL_DIR,
                module_name="UpstreamSync",
                constants=self.BASE_CONSTANTS,
                steps=steps,
            )
            self.assertTrue(ok_live, out_live)

            # 3. Idempotent second reconcile conforms to NoOpReconcile
            noop_res, noop_exc, noop_steps = _trace_reconcile(
                manifest_path=manifest_path,
                repo_root=repo,
                agystack_ref="upstream-main",
                sha_to_kind={},
                present_kinds=set(),
            )
            self.assertIsNone(noop_exc)
            assert noop_res is not None
            self.assertFalse(noop_res["changed"])
            ok_noop, out_noop = validate_tla_trace(
                model_dir=UPSTREAM_SYNC_FORMAL_DIR,
                module_name="UpstreamSync",
                constants=self.BASE_CONSTANTS,
                steps=noop_steps,
            )
            self.assertTrue(ok_noop, out_noop)

    def test_ancestor_conflict_and_manifest_commit_failure_rollbacks_conform_to_tla(self) -> None:
        pstack_1422 = "aa9d1dfec8a1e0a24e6cd71fb4f85d8ce66e75cb"
        pstack_1366 = "4d5593ed7f5d978ab643800443aad3d8c131d289"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Scenario A: Ancestor violation
            repo_anc = root / "anc"
            _init_repo(repo_anc)
            old_sha = _commit_files(repo_anc, {"README.md": "v1\n"}, "chore: v1")
            cur_sha = _commit_files(repo_anc, {"README.md": "v2\n"}, "chore: v2")
            _git(repo_anc, "branch", "older", old_sha)
            m_anc = repo_anc / ".agystack-sync/manifest.json"
            _commit_files(
                repo_anc,
                {
                    ".agystack-sync/manifest.json": json.dumps(
                        {
                            "schema_version": 1,
                            "agystack_sha": cur_sha,
                            "pstack_sha": old_sha,
                            "ported_pstack_commits": [],
                        },
                        indent=2,
                    )
                    + "\n"
                },
                "chore(fork): init",
            )
            head_anc = _git(repo_anc, "rev-parse", "HEAD")
            _, anc_exc, anc_steps = _trace_reconcile(
                manifest_path=m_anc,
                repo_root=repo_anc,
                agystack_ref="older",
                sha_to_kind={},
                present_kinds=set(),
            )
            self.assertIsInstance(anc_exc, upstream_sync.SyncError)
            self.assertEqual(_git(repo_anc, "rev-parse", "HEAD"), head_anc)
            ok_anc, out_anc = validate_tla_trace(
                model_dir=UPSTREAM_SYNC_FORMAL_DIR,
                module_name="UpstreamSync",
                constants=self.BASE_CONSTANTS,
                steps=anc_steps,
            )
            self.assertTrue(ok_anc, out_anc)

            # Scenario B: Cherry-pick conflict rollback
            repo_cp = root / "conflict"
            _init_repo(repo_cp)
            base_cp = _commit_files(repo_cp, {"shared.txt": "line1\n"}, "chore: base")
            _git(repo_cp, "checkout", "-b", "upstream-main", base_cp)
            _commit_files(repo_cp, {"shared.txt": "upstream edit\n"}, "feat: upstream change (#80)")
            _git(repo_cp, "checkout", "main")
            m_cp = repo_cp / ".agystack-sync/manifest.json"
            _commit_files(
                repo_cp,
                {
                    ".agystack-sync/manifest.json": json.dumps(
                        {
                            "schema_version": 1,
                            "agystack_sha": base_cp,
                            "pstack_sha": base_cp,
                            "ported_pstack_commits": [],
                        },
                        indent=2,
                    )
                    + "\n"
                },
                "chore(fork): init",
            )
            conflict_sha = _commit_files(
                repo_cp,
                {"shared.txt": "conflicting fork edit\n"},
                f"feat: port #1422\n\nUpstream-Pstack-Commit: {pstack_1422}\nUpstream-Pstack-PR: #1422\n",
            )
            head_cp = _git(repo_cp, "rev-parse", "HEAD")
            _, cp_exc, cp_steps = _trace_reconcile(
                manifest_path=m_cp,
                repo_root=repo_cp,
                agystack_ref="upstream-main",
                sha_to_kind={conflict_sha: "multi_partial"},
                present_kinds={"multi_partial"},
            )
            self.assertIsInstance(cp_exc, upstream_sync.SyncError)
            self.assertEqual(_git(repo_cp, "symbolic-ref", "--short", "HEAD"), "main")
            self.assertEqual(_git(repo_cp, "rev-parse", "HEAD"), head_cp)
            self.assertEqual(_git(repo_cp, "status", "--porcelain"), "")
            self.assertEqual(_git(repo_cp, "branch", "--list", "_agystack-reconcile-*"), "")
            ok_cp, out_cp = validate_tla_trace(
                model_dir=UPSTREAM_SYNC_FORMAL_DIR,
                module_name="UpstreamSync",
                constants=self.BASE_CONSTANTS,
                steps=cp_steps,
            )
            self.assertTrue(ok_cp, out_cp)

            # Scenario C: Fast-path and temp-branch manifest commit failure rollbacks via pre-commit hook
            repo_hook = root / "hook_fail"
            _init_repo(repo_hook)
            base_hk = _commit_files(repo_hook, {"README.md": "base\n"}, "chore: base")
            _git(repo_hook, "checkout", "-b", "upstream-main", base_hk)
            _commit_files(repo_hook, {"README.md": "up\n"}, "feat: up (#90)")
            _git(repo_hook, "checkout", "main")
            m_hk = repo_hook / ".agystack-sync/manifest.json"
            orig_hk_text = (
                json.dumps(
                    {
                        "schema_version": 1,
                        "agystack_sha": base_hk,
                        "pstack_sha": pstack_1366,
                        "ported_pstack_commits": [],
                    },
                    indent=2,
                )
                + "\n"
            )
            _commit_files(repo_hook, {".agystack-sync/manifest.json": orig_hk_text}, "chore(fork): init")
            fork_hk = _commit_files(repo_hook, {"scripts/upstream_sync.py": "# sync\n"}, "chore(fork): sync")
            head_hk = _git(repo_hook, "rev-parse", "HEAD")

            hook_file = repo_hook / ".git/hooks/pre-commit"
            hook_file.parent.mkdir(parents=True, exist_ok=True)
            hook_file.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            hook_file.chmod(0o755)

            _, fp_exc, fp_steps = _trace_reconcile(
                manifest_path=m_hk,
                repo_root=repo_hook,
                agystack_ref=base_hk,
                pstack_sha=pstack_1422,
                sha_to_kind={},
                present_kinds=set(),
            )
            self.assertIsInstance(fp_exc, upstream_sync.SyncError)
            self.assertEqual(_git(repo_hook, "rev-parse", "HEAD"), head_hk)
            self.assertEqual(_git(repo_hook, "status", "--porcelain"), "")
            self.assertEqual(m_hk.read_text(encoding="utf-8"), orig_hk_text)
            ok_fp, out_fp = validate_tla_trace(
                model_dir=UPSTREAM_SYNC_FORMAL_DIR,
                module_name="UpstreamSync",
                constants=self.BASE_CONSTANTS,
                steps=fp_steps,
            )
            self.assertTrue(ok_fp, out_fp)

            _, rb_exc, rb_steps = _trace_reconcile(
                manifest_path=m_hk,
                repo_root=repo_hook,
                agystack_ref="upstream-main",
                sha_to_kind={fork_hk: "fork_only"},
                present_kinds={"fork_only"},
            )
            self.assertIsInstance(rb_exc, upstream_sync.SyncError)
            self.assertEqual(_git(repo_hook, "symbolic-ref", "--short", "HEAD"), "main")
            self.assertEqual(_git(repo_hook, "rev-parse", "HEAD"), head_hk)
            self.assertEqual(_git(repo_hook, "status", "--porcelain"), "")
            self.assertEqual(_git(repo_hook, "branch", "--list", "_agystack-reconcile-*"), "")
            self.assertEqual(m_hk.read_text(encoding="utf-8"), orig_hk_text)
            ok_rb, out_rb = validate_tla_trace(
                model_dir=UPSTREAM_SYNC_FORMAL_DIR,
                module_name="UpstreamSync",
                constants=self.BASE_CONSTANTS,
                steps=rb_steps,
            )
            self.assertTrue(ok_rb, out_rb)

    def test_negative_traces_and_empty_trace_rejected(self) -> None:
        bad_ancestor, _ = validate_tla_trace(
            model_dir=UPSTREAM_SYNC_FORMAL_DIR,
            module_name="UpstreamSync",
            constants=self.BASE_CONSTANTS,
            steps=[{"action": "BypassAncestorGuard", "post": 'phase\' = "rebuilding"'}],
        )
        self.assertFalse(bad_ancestor, "EnforceAncestorGuard=TRUE must reject BypassAncestorGuard")

        bad_drop_fork, _ = validate_tla_trace(
            model_dir=UPSTREAM_SYNC_FORMAL_DIR,
            module_name="UpstreamSync",
            constants=self.BASE_CONSTANTS,
            steps=[
                {
                    "action": 'BeginRebuild({"fork_only"})',
                    "post": '"fork_only" \\in droppedCommits\'',
                }
            ],
        )
        self.assertFalse(bad_drop_fork, "PreserveForkOnly=TRUE must reject dropping fork_only")

        bad_drop_multi, _ = validate_tla_trace(
            model_dir=UPSTREAM_SYNC_FORMAL_DIR,
            module_name="UpstreamSync",
            constants=self.BASE_CONSTANTS,
            steps=[
                {
                    "action": 'BeginRebuild({"multi_partial"})',
                    "post": '"multi_partial" \\in droppedCommits\'',
                }
            ],
        )
        self.assertFalse(bad_drop_multi, "KeepPartialMultiTrailer=TRUE must reject dropping multi_partial")

        bad_stranded_rb, _ = validate_tla_trace(
            model_dir=UPSTREAM_SYNC_FORMAL_DIR,
            module_name="UpstreamSync",
            constants=self.BASE_CONSTANTS,
            steps=[
                {"action": "BeginRebuild({})", "post": 'phase\' = "rebuilding"'},
                {"action": "StageManifestOnTemp", "post": 'phase\' = "manifest_staged"'},
                {"action": "CommitManifestFail", "post": 'phase\' = "rolling_back"'},
                {
                    "action": "RollbackResetAndCheckout",
                    "post": 'phase\' = "rolled_back" /\\ tempBranchExists\' = TRUE',
                },
            ],
        )
        self.assertFalse(bad_stranded_rb, "ResetOnRollback=TRUE must reject stranded temp branch rollback")

        with self.assertRaisesRegex(ValueError, "non-empty"):
            validate_tla_trace(
                model_dir=UPSTREAM_SYNC_FORMAL_DIR,
                module_name="UpstreamSync",
                constants=self.BASE_CONSTANTS,
                steps=[],
            )


if __name__ == "__main__":
    unittest.main()
