import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import test_antigravity_invariants
import upstream_sync

RAW_REFRAME_9E278FE = """\
---
name: reframe
description: "Teach the expert words for what the operator is building, borrow words from neighboring fields that solved the same problem, then rewrite their description with them. Use for /reframe."
disable-model-invocation: true
---

Teach the operator the expert words for what they are building. Start from their own files, code and description, not a summary.

If their description could name more than one problem, first list the two or three problems it could be, each with the one term that names it and the sign that would tell it apart from the others. Then teach the words for the most likely one and say why you picked it.

1. Give 8 to 12 terms, ranked by how much each would change what gets built. For each, give the word and its meaning in one plain sentence, the part of their description it names, one real project, paper or system that uses it that way, with a link, and what it lets them ask an agent for.
2. Pick 2 or 3 neighboring fields that solved the same shape of problem under other names. For each, say what carries over, where the analogy breaks, and which terms come back.
3. Name what they didn't mention but should care about.
4. Rewrite their description with the new words.

Open every link and confirm it uses the term that way. Cut any citation you can't confirm. No padding.
"""

RAW_NO_PROSE_AA9D1DF = """\
---
name: no-prose
description: "Audit unstructured agent-facing prose, replace enforceable rules with code, types, lints, and tests, and prune remaining text by blinded ablation. Use for /no-prose."
disable-model-invocation: true
---

# No prose

Audit unstructured agent-facing text in scope, replace enforceable rules with executable code, types, lints, or tests, and keep only prose that proves its value under blinded ablation.

Scope defaults to the repository root, or to the directories and files the caller names.

## 1. Inventory and classify

List every unstructured agent-facing file in scope, including `AGENTS.md`, `CLAUDE.md`, `.cursor/rules/**`, `.cursor/skills/**`, and architecture or spec docs. For multi-file audits, record each file's byte size and total bytes before and after edits. Classify each individual claim, not just whole files, into restates code or types, mechanically enforceable, or irreducible judgment call.

## 2. Enforce first and delete dead prose

Apply the **principle-encode-lessons-in-structure** skill before ablating any prose.

1. Delete claims that restate code, types, package scripts, or rules an existing linter or compiler check already enforces.
2. Convert remaining mechanically enforceable claims in scope into types, typed APIs, lints whose error messages name the replacement, or tests. Verify each new check fails on a real violation, then delete the replaced prose completely. Never leave duplicate prose beside the check.
3. Never delete an operational, runtime, or security rule based on a speculative sketch for code you did not inspect or edit. Keep operational, risk, and policy guardrails until real enforcing code exists and passes verification.
4. Shrink always-on root files such as `AGENTS.md` and `CLAUDE.md` to concise survivors that checks cannot catch. Keep task-specific judgment calls in on-demand skills or path-scoped rules instead of moving them into always-on root files.

If zero prose survives Step 2, or if you are reviewing a single short file whose only survivors are concise unencodable operational or policy guardrails, stop here and reply concisely without adding an ablation section or byte-count ceremony. When the caller only asked for an audit and pruned files across multiple docs, close with a brief next-step pointer to Step 3 for the surviving prose instead of padding the reply with an unrun plan.

## 3. Run a blinded ablation eval on surviving prose

Follow the [Eval playbook](../poteto-mode/playbooks/eval.md) of the **poteto-mode** skill for blinding and grading hygiene whenever surviving prose remains to justify.

1. Pick 1 or 2 representative real tasks from the repository, each with an objective rubric and automated stress or probe tests.
2. Pre-register the prune rule before running any arm. For example, drop the larger text set unless its median beats the smaller set by at least 2 points with no probe regressions.
3. Run 3 fresh isolated replicates per condition on clean commits that differ only in the text under test:
   - Condition A has the full current instructions and skills.
   - Condition B has domain-only instructions.
   - Condition C has minimal root instructions only, with zero skills and zero extra docs.
4. Audit every run's raw transcript for actual file opens and leaks. Distinguish files the agent actually opened from files merely sitting in the system prompt, and flag any cross-condition read of git history, sibling branches, or other runs.
5. Grade blinded diffs and built artifacts only. Strip branch names, commit SHAs, and agent notes before grading. Score with automated probe tests plus a separate judge model from another vendor, counterbalancing order for pairwise comparisons.

## 4. Report, prune by the rule, and encode failures

1. Report the scorecard across Conditions A, B, and C with medians, replicate spreads, probe pass rates, and byte sizes before and after.
2. List every doc and skill that was never opened, every leak or blinding defect found in transcripts or artifacts, and every case where extra text helped or hurt.
3. Delete every doc, rule, or skill that fails the pre-registered prune rule. Never rationalize keeping prose that missed the bar.
4. Convert every recurring failure mode seen across replicates into a test, type, or lint instead of adding new prose.
"""


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=merged_env,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed in {repo}:\n{proc.stdout}\n{proc.stderr}"
    return proc.stdout.strip()


def _init_repo(path: Path, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch, str(path)], check=True, capture_output=True, text=True)
    _git(path, "config", "user.name", "Sync Test")
    _git(path, "config", "user.email", "sync-test@example.com")


def _commit_files(
    repo: Path,
    files: dict[str, str],
    message: str,
    *,
    commit_date: str | None = None,
) -> str:
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", *files.keys())
    env = None
    if commit_date:
        env = {"GIT_AUTHOR_DATE": commit_date, "GIT_COMMITTER_DATE": commit_date}
    _git(repo, "commit", "-m", message, env=env)
    return _git(repo, "rev-parse", "HEAD")


def _run_cli(*args: str, cwd: Path | None = None, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "upstream_sync.py"), *args],
        cwd=str(cwd or REPO_ROOT),
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


def test_historical_backtest_1324_1326_passes_antigravity_invariants():
    normalized_reframe = upstream_sync.normalize_pstack_text(RAW_REFRAME_9E278FE)
    repo_reframe = (REPO_ROOT / "skills" / "reframe" / "SKILL.md").read_text(encoding="utf-8")
    assert normalized_reframe == repo_reframe

    normalized_no_prose = upstream_sync.normalize_pstack_text(RAW_NO_PROSE_AA9D1DF)
    assert ".cursor/rules" not in normalized_no_prose
    assert ".cursor/skills" not in normalized_no_prose
    assert ".agents/rules/**" in normalized_no_prose
    assert ".agents/skills/**" in normalized_no_prose

    sample = (
        "Load `.cursor/rules/pstack-models.mdc` via `/setup-pstack` or setup-pstack, "
        "read ~/.cursor/plugins/pstack/skills/poteto-help/SKILL.md or `/poteto-help`, "
        "and inspect .cursor/skills/pstack-extra/SKILL.md."
    )
    normalized_sample = upstream_sync.normalize_pstack_text(sample)
    assert normalized_sample == (
        "Load `.agents/rules/agystack-models.md` via `/setup-agystack` or setup-agystack, "
        "read ~/.gemini/config/plugins/agystack/skills/agystack-help/SKILL.md or `/agystack-help`, "
        "and inspect .agents/skills/agystack-extra/SKILL.md."
    )

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        (tmp_dir / "reframe").mkdir()
        (tmp_dir / "reframe" / "SKILL.md").write_text(normalized_reframe, encoding="utf-8")
        (tmp_dir / "no-prose").mkdir()
        (tmp_dir / "no-prose" / "SKILL.md").write_text(normalized_no_prose, encoding="utf-8")

        violations = test_antigravity_invariants.find_cursor_leakage(tmp_dir)
        assert violations == [], f"Normalized fixtures failed cursor leakage check: {violations}"

        in_file = tmp_dir / "raw-no-prose.md"
        out_file = tmp_dir / "norm-no-prose.md"
        in_file.write_text(RAW_NO_PROSE_AA9D1DF, encoding="utf-8")
        cli_proc = _run_cli("normalize", "--in", str(in_file), "--out", str(out_file))
        assert cli_proc.returncode == 0, cli_proc.stderr
        assert out_file.read_text(encoding="utf-8") == normalized_no_prose


def test_synthetic_diamond_merge_divergent_absorption_and_idempotency():
    pstack_1389_sha = "eb55343ae3a4756eb49fee9367d1e870992414b4"
    pstack_1422_sha = "aa9d1dfec8a1e0a24e6cd71fb4f85d8ce66e75cb"
    old_pstack_sha = "9e278fe4d4ecd8bfe98b1b79bf4be662efb338cc"

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        upstream_bare = root / "upstream.git"
        upstream_work = root / "upstream-work"
        fork_repo = root / "fork"

        _init_repo(upstream_work)
        base_sha = _commit_files(
            upstream_work,
            {
                "README.md": "# agystack\n",
                "skills/statechart/SKILL.md": "Original statechart prose.\n",
            },
            "chore: initial base",
        )
        subprocess.run(
            ["git", "clone", "--bare", str(upstream_work), str(upstream_bare)],
            check=True,
            capture_output=True,
            text=True,
        )

        subprocess.run(
            ["git", "clone", "-o", "upstream", str(upstream_bare), str(fork_repo)],
            check=True,
            capture_output=True,
            text=True,
        )
        _git(fork_repo, "config", "user.name", "Fork Operator")
        _git(fork_repo, "config", "user.email", "fork@example.com")

        manifest_data = {
            "schema_version": 1,
            "agystack_upstream": str(upstream_bare),
            "agystack_sha": base_sha,
            "pstack_upstream": "https://github.com/cursor/plugins.git",
            "pstack_subdir": "pstack",
            "pstack_sha": old_pstack_sha,
            "cooldown_days": 0,
            "ported_pstack_commits": [
                {"sha": pstack_1389_sha, "pr": 1389, "status": "ported"},
                {"sha": pstack_1422_sha, "pr": 1422, "status": "ported"},
            ],
        }
        _commit_files(
            fork_repo,
            {".agystack-sync/manifest.json": json.dumps(manifest_data, indent=2) + "\n"},
            "chore(fork): add dual-upstream sync manifest",
        )
        local_1389_sha = _commit_files(
            fork_repo,
            {"skills/statechart/SKILL.md": "Mechanically normalized #1389 prose.\n"},
            f"docs(statechart): tighten statechart skill prose (#1389)\n\n"
            f"Upstream-Pstack-Commit: {pstack_1389_sha}\n"
            f"Upstream-Pstack-PR: #1389\n",
        )
        _commit_files(
            fork_repo,
            {"skills/no-prose/SKILL.md": "# No prose\n\nNormalized #1422 skill.\n"},
            f"feat(skills): port /no-prose skill (#1422)\n\n"
            f"Upstream-Pstack-Commit: {pstack_1422_sha}\n"
            f"Upstream-Pstack-PR: #1422\n",
        )

        divergent_prose = "Upstream hand-crafted Antigravity prose for #1389.\n"
        upstream_1389_sha = _commit_files(
            upstream_work,
            {"skills/statechart/SKILL.md": divergent_prose},
            "docs(statechart): tighten prose for Antigravity surfaces (pstack #1389) (#45)",
        )
        _git(upstream_work, "push", str(upstream_bare), "main:main")
        _git(fork_repo, "fetch", "upstream", "main")

        dry_proc = _run_cli(
            "reconcile",
            "--manifest",
            ".agystack-sync/manifest.json",
            "--agystack-ref",
            "upstream/main",
            "--pstack-sha",
            pstack_1422_sha,
            "--dry-run",
            "--json",
            cwd=fork_repo,
        )
        assert dry_proc.returncode == 0, dry_proc.stderr
        dry_report = json.loads(dry_proc.stdout)
        assert dry_report["changed"] is True
        assert [c["sha"] for c in dry_report["dropped_commits"]] == [local_1389_sha]

        rec_proc = _run_cli(
            "reconcile",
            "--manifest",
            ".agystack-sync/manifest.json",
            "--agystack-ref",
            "upstream/main",
            "--pstack-sha",
            pstack_1422_sha,
            "--json",
            cwd=fork_repo,
        )
        assert rec_proc.returncode == 0, f"reconcile failed:\n{rec_proc.stdout}\n{rec_proc.stderr}"
        rec_result = json.loads(rec_proc.stdout)
        assert rec_result["changed"] is True
        assert [c["sha"] for c in rec_result["dropped_commits"]] == [local_1389_sha]

        replayed_subjects = _git(fork_repo, "log", "--format=%s", "upstream/main..HEAD").splitlines()
        assert not any("#1389" in subj for subj in replayed_subjects), replayed_subjects
        assert any("#1422" in subj for subj in replayed_subjects), replayed_subjects

        assert (fork_repo / "skills" / "statechart" / "SKILL.md").read_text(encoding="utf-8") == divergent_prose
        assert (fork_repo / "skills" / "no-prose" / "SKILL.md").read_text(
            encoding="utf-8"
        ) == "# No prose\n\nNormalized #1422 skill.\n"

        manifest_path = fork_repo / ".agystack-sync" / "manifest.json"
        updated_manifest_text = manifest_path.read_text(encoding="utf-8")
        updated_manifest = json.loads(updated_manifest_text)
        assert updated_manifest["agystack_sha"] == upstream_1389_sha
        assert updated_manifest["pstack_sha"] == pstack_1422_sha

        by_pr = {entry["pr"]: entry for entry in updated_manifest["ported_pstack_commits"]}
        assert by_pr[1389]["status"] == "absorbed"
        assert by_pr[1389]["absorbed_by"] == upstream_1389_sha
        assert by_pr[1422]["status"] == "ported"

        head_after_first = _git(fork_repo, "rev-parse", "HEAD")

        second_proc = _run_cli(
            "reconcile",
            "--manifest",
            ".agystack-sync/manifest.json",
            "--agystack-ref",
            "upstream/main",
            "--pstack-sha",
            pstack_1422_sha,
            "--json",
            cwd=fork_repo,
        )
        assert second_proc.returncode == 0, second_proc.stderr
        second_result = json.loads(second_proc.stdout)
        assert second_result["changed"] is False
        assert _git(fork_repo, "rev-parse", "HEAD") == head_after_first
        assert manifest_path.read_text(encoding="utf-8") == updated_manifest_text

        third_proc = _run_cli(
            "reconcile",
            "--manifest",
            ".agystack-sync/manifest.json",
            "--agystack-ref",
            "upstream/main",
            "--json",
            cwd=fork_repo,
        )
        assert third_proc.returncode == 0, third_proc.stderr
        assert json.loads(third_proc.stdout)["changed"] is False
        assert _git(fork_repo, "rev-parse", "HEAD") == head_after_first


def test_detect_drift_cooldown_and_filtering():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        agy_repo = root / "agystack"
        pstack_repo = root / "cursor-plugins"

        _init_repo(agy_repo)
        _init_repo(pstack_repo)

        agy_base = _commit_files(agy_repo, {"README.md": "base\n"}, "chore: base")
        _git(agy_repo, "branch", "upstream-main", agy_base)

        pstack_base = _commit_files(
            pstack_repo,
            {"pstack/skills/reframe/SKILL.md": "reframe\n"},
            "feat(pstack): add reframe (#1326)",
            commit_date="2026-11-20T00:00:00Z",
        )
        _commit_files(
            pstack_repo,
            {"pstack/skills/statechart/SKILL.md": "lean proofs\n"},
            "feat(pstack): add Lean 4 proof compilation (#1366)",
            commit_date="2026-11-25T00:00:00Z",
        )
        ported_1389_sha = _commit_files(
            pstack_repo,
            {"pstack/skills/statechart/SKILL.md": "tighten\n"},
            "docs(pstack): tighten statechart skill prose (#1389)",
            commit_date="2026-11-30T00:00:00Z",
        )
        old_eligible_sha = _commit_files(
            pstack_repo,
            {"pstack/skills/eligible/SKILL.md": "eligible\n"},
            "feat(pstack): add eligible skill (#1400)",
            commit_date="2026-11-30T00:00:00Z",
        )
        recent_sha = _commit_files(
            pstack_repo,
            {"pstack/skills/no-prose/SKILL.md": "no prose\n"},
            "feat(pstack): add /no-prose skill (#1422)",
            commit_date="2026-12-04T00:00:00Z",
        )
        _commit_files(
            pstack_repo,
            {"other-plugin/README.md": "unrelated\n"},
            "chore(other): touch non-pstack subdir (#1425)",
            commit_date="2026-12-04T00:00:00Z",
        )

        # Upstream agystack already landed #1366.
        agy_u1 = _commit_files(
            agy_repo,
            {"skills/statechart/SKILL.md": "lean\n"},
            "feat(statechart): land Lean 4 proof compilation (pstack #1366) (#44)",
        )
        _git(agy_repo, "branch", "-f", "upstream-main", agy_u1)
        _git(agy_repo, "reset", "--hard", agy_base)

        manifest_path = agy_repo / ".agystack-sync" / "manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest = {
            "schema_version": 1,
            "agystack_upstream": "https://github.com/jtaroreh/agystack.git",
            "agystack_sha": agy_base,
            "pstack_upstream": str(pstack_repo),
            "pstack_subdir": "pstack",
            "pstack_sha": pstack_base,
            "cooldown_days": 0,
            "ported_pstack_commits": [
                {"sha": ported_1389_sha, "pr": 1389, "status": "ported"},
            ],
        }
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

        now_ts = "2026-12-05T00:00:00Z"
        proc_zero = _run_cli(
            "detect-drift",
            "--manifest",
            str(manifest_path),
            "--agystack-ref",
            "upstream-main",
            "--pstack-repo",
            str(pstack_repo),
            "--pstack-ref",
            "HEAD",
            "--now",
            now_ts,
            "--json",
            "--fail-on-drift",
            cwd=agy_repo,
        )
        assert proc_zero.returncode == 1
        drift_zero = json.loads(proc_zero.stdout)
        assert [c["sha"] for c in drift_zero["new_agystack_commits"]] == [agy_u1]
        assert [c["sha"] for c in drift_zero["pending_pstack_commits"]] == [old_eligible_sha, recent_sha]
        assert drift_zero["cooling_down_pstack_commits"] == []

        manifest["cooldown_days"] = 3
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

        proc_cd = _run_cli(
            "detect-drift",
            "--manifest",
            str(manifest_path),
            "--agystack-ref",
            "upstream-main",
            "--pstack-repo",
            str(pstack_repo),
            "--pstack-ref",
            "HEAD",
            "--now",
            now_ts,
            "--json",
            cwd=agy_repo,
        )
        assert proc_cd.returncode == 0, proc_cd.stderr
        drift_cd = json.loads(proc_cd.stdout)
        assert [c["sha"] for c in drift_cd["pending_pstack_commits"]] == [old_eligible_sha]
        assert [c["sha"] for c in drift_cd["cooling_down_pstack_commits"]] == [recent_sha]

        # When agystack watermark catches up (with #1366 and #1400 recorded as absorbed), only cooling-down #1422 remains -> exit 0 even with --fail-on-drift.
        manifest["agystack_sha"] = agy_u1
        manifest["ported_pstack_commits"].append({"pr": 1366, "status": "absorbed", "absorbed_by": agy_u1})
        manifest["ported_pstack_commits"].append({"sha": old_eligible_sha, "pr": 1400, "status": "absorbed"})
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

        proc_cool_only = _run_cli(
            "detect-drift",
            "--manifest",
            str(manifest_path),
            "--agystack-ref",
            "upstream-main",
            "--pstack-repo",
            str(pstack_repo),
            "--pstack-ref",
            "HEAD",
            "--now",
            now_ts,
            "--json",
            "--fail-on-drift",
            cwd=agy_repo,
        )
        assert proc_cool_only.returncode == 0
        drift_cool_only = json.loads(proc_cool_only.stdout)
        assert drift_cool_only["pending_pstack_commits"] == []
        assert [c["sha"] for c in drift_cool_only["cooling_down_pstack_commits"]] == [recent_sha]
        assert drift_cool_only["drift_count"] == 0


def test_branch_hygiene_rejects_fork_only_files_and_accepts_clean_port():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        _init_repo(repo)
        base_sha = _commit_files(repo, {"README.md": "base\n"}, "chore: base")
        _git(repo, "branch", "upstream-main", base_sha)

        for idx, fork_file in enumerate(
            [
                ".agystack-sync/manifest.json",
                "scripts/upstream_sync.py",
                "scripts/check_upstream_purity.py",
                ".github/workflows/upstream-sync.yml",
                "tests/test_upstream_sync.py",
                "tests/test_upstream_purity.py",
            ]
        ):
            _git(repo, "checkout", "-b", f"port/dirty-{idx}", "upstream-main")
            _commit_files(
                repo,
                {
                    fork_file: "# fork-only\n",
                    "skills/no-prose/SKILL.md": "# No prose\n",
                },
                f"feat(skills): dirty port with {fork_file}",
            )
            dirty_proc = _run_cli("verify-branch-hygiene", "--upstream-ref", "upstream-main", cwd=repo)
            assert dirty_proc.returncode == 1
            assert fork_file in dirty_proc.stderr

        _git(repo, "checkout", "-b", "port/clean", "upstream-main")
        _commit_files(
            repo,
            {"skills/no-prose/SKILL.md": "# No prose\n"},
            "feat(skills): clean port without fork-only files",
        )
        clean_proc = _run_cli("verify-branch-hygiene", "--upstream-ref", "upstream-main", cwd=repo)
        assert clean_proc.returncode == 0, clean_proc.stderr


def test_unscoped_pr_and_revert_do_not_falsely_absorb_while_contextual_pstack_records_manifest():
    assert upstream_sync._extract_primary_pr('Revert "feat(pstack): add /no-prose (#1422)"', "") is None
    assert upstream_sync._extract_primary_pr('revert "docs(pstack): tighten prose (#1389)"', "This reverts commit deadbeef.") is None

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        agy_repo = root / "agystack"
        pstack_repo = root / "cursor-plugins"

        _init_repo(agy_repo)
        _init_repo(pstack_repo)

        agy_base = _commit_files(agy_repo, {"README.md": "base\n"}, "chore: base")
        _git(agy_repo, "branch", "upstream-main", agy_base)

        pstack_base = _commit_files(
            pstack_repo,
            {"pstack/README.md": "base\n"},
            "chore(pstack): base (#10)",
            commit_date="2026-11-01T00:00:00Z",
        )
        pstack_31_sha = _commit_files(
            pstack_repo,
            {"pstack/skills/old31/SKILL.md": "old 31\n"},
            "feat(pstack): add old feature (#31)",
            commit_date="2026-11-10T00:00:00Z",
        )
        pstack_1389_sha = _commit_files(
            pstack_repo,
            {"pstack/skills/statechart/SKILL.md": "tighten\n"},
            "docs(pstack): tighten prose (#1389)",
            commit_date="2026-11-12T00:00:00Z",
        )
        pstack_1400_sha = _commit_files(
            pstack_repo,
            {"pstack/skills/ctx1/SKILL.md": "ctx1\n"},
            "feat(pstack): contextual 1 (#1400)",
            commit_date="2026-11-14T00:00:00Z",
        )
        pstack_1401_sha = _commit_files(
            pstack_repo,
            {"pstack/skills/ctx2/SKILL.md": "ctx2\n"},
            "feat(pstack): contextual 2 (#1401)",
            commit_date="2026-11-15T00:00:00Z",
        )
        pstack_1402_sha = _commit_files(
            pstack_repo,
            {"pstack/skills/ctx3/SKILL.md": "ctx3\n"},
            "feat(pstack): contextual 3 (#1402)",
            commit_date="2026-11-16T00:00:00Z",
        )
        pstack_revert_sha = _commit_files(
            pstack_repo,
            {"pstack/skills/statechart/SKILL.md": "reverted\n"},
            'Revert "docs(pstack): tighten prose (#1389)"',
            commit_date="2026-11-17T00:00:00Z",
        )

        # Upstream agystack lands unscoped (#31) (including `from pstack 0.15.48 (#31)`),
        # a Revert of #1389, plus contextual pstack #1400, pstack PR #1401, and cursor/plugins#1402.
        _commit_files(
            agy_repo,
            {"skills/reframe/SKILL.md": "reframe\n"},
            "feat(skills): port /reframe from pstack 0.15.48 (#31)",
        )
        _commit_files(
            agy_repo,
            {"skills/other/SKILL.md": "revert\n"},
            'Revert "docs(statechart): port pstack #1389 (#45)"\n\n'
            f"Upstream-Pstack-Commit: {pstack_1389_sha}\n"
            "Upstream-Pstack-PR: #1389\n",
        )
        agy_u1400 = _commit_files(
            agy_repo,
            {"skills/ctx1/SKILL.md": "ctx1 upstream\n"},
            "feat(skills): port thing from pstack #1400 (#46)",
        )
        agy_u1401 = _commit_files(
            agy_repo,
            {"skills/ctx2/SKILL.md": "ctx2 upstream\n"},
            "feat(skills): port thing from pstack PR #1401 (#47)",
        )
        agy_u1402 = _commit_files(
            agy_repo,
            {"skills/ctx3/SKILL.md": "ctx3 upstream\n"},
            "feat(skills): port cursor/plugins#1402 (#48)",
        )
        _git(agy_repo, "branch", "-f", "upstream-main", agy_u1402)
        _git(agy_repo, "reset", "--hard", agy_base)

        manifest_path = agy_repo / ".agystack-sync" / "manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest = {
            "schema_version": 1,
            "agystack_upstream": "https://github.com/jtaroreh/agystack.git",
            "agystack_sha": agy_base,
            "pstack_upstream": str(pstack_repo),
            "pstack_subdir": "pstack",
            "pstack_sha": pstack_base,
            "cooldown_days": 0,
            "ported_pstack_commits": [
                {"sha": pstack_1389_sha, "pr": 1389, "status": "ported"},
            ],
        }
        _commit_files(
            agy_repo,
            {".agystack-sync/manifest.json": json.dumps(manifest, indent=2) + "\n"},
            "chore(fork): init sync manifest",
        )
        local_31_sha = _commit_files(
            agy_repo,
            {"skills/old31/SKILL.md": "local port 31\n"},
            f"feat(skills): port pstack #31\n\nUpstream-Pstack-Commit: {pstack_31_sha}\nUpstream-Pstack-PR: #31\n",
        )
        local_1389_sha = _commit_files(
            agy_repo,
            {"skills/statechart/SKILL.md": "local port 1389\n"},
            f"docs(statechart): port pstack #1389\n\nUpstream-Pstack-Commit: {pstack_1389_sha}\nUpstream-Pstack-PR: #1389\n",
        )

        # detect-drift: #31 and pstack_revert_sha must remain pending (not falsely filtered),
        # while #1400, #1401, #1402 are filtered as upstream_agystack.
        drift_proc = _run_cli(
            "detect-drift",
            "--manifest",
            str(manifest_path),
            "--agystack-ref",
            "upstream-main",
            "--pstack-repo",
            str(pstack_repo),
            "--pstack-ref",
            "HEAD",
            "--json",
            cwd=agy_repo,
        )
        assert drift_proc.returncode == 0, drift_proc.stderr
        drift_report = json.loads(drift_proc.stdout)
        pending_shas = [c["sha"] for c in drift_report["pending_pstack_commits"]]
        assert pstack_31_sha in pending_shas
        assert pstack_revert_sha in pending_shas
        filtered_by_sha = {c["sha"]: c["filtered_reason"] for c in drift_report["filtered_pstack_commits"]}
        assert filtered_by_sha[pstack_1389_sha] == "manifest"
        assert filtered_by_sha[pstack_1400_sha] == "upstream_agystack"
        assert filtered_by_sha[pstack_1401_sha] == "upstream_agystack"
        assert filtered_by_sha[pstack_1402_sha] == "upstream_agystack"

        # reconcile: must keep both local #31 and local #1389, and persist #1400/#1401/#1402 as absorbed.
        rec_result = upstream_sync.reconcile(
            manifest_path=manifest_path,
            repo_root=agy_repo,
            agystack_ref="upstream-main",
        )
        assert rec_result["dropped_commits"] == []
        kept_shas = [c["sha"] for c in rec_result["kept_commits"]]
        assert local_31_sha in kept_shas
        assert local_1389_sha in kept_shas

        updated_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        by_pr = {entry["pr"]: entry for entry in updated_manifest["ported_pstack_commits"] if "pr" in entry}
        assert by_pr[31]["status"] == "ported"
        assert by_pr[1389]["status"] == "ported"
        assert by_pr[1400] == {"pr": 1400, "status": "absorbed", "absorbed_by": agy_u1400}
        assert by_pr[1401] == {"pr": 1401, "status": "absorbed", "absorbed_by": agy_u1401}
        assert by_pr[1402] == {"pr": 1402, "status": "absorbed", "absorbed_by": agy_u1402}

        # Subsequent detect-drift after agystack_sha caught up must NOT resurface #1400/#1401/#1402.
        drift_after = upstream_sync.detect_drift(
            manifest_path=manifest_path,
            repo_root=agy_repo,
            agystack_ref="upstream-main",
            pstack_repo=str(pstack_repo),
            pstack_ref="HEAD",
        )
        after_pending_shas = [c["sha"] for c in drift_after["pending_pstack_commits"]]
        assert pstack_1400_sha not in after_pending_shas
        assert pstack_1401_sha not in after_pending_shas
        assert pstack_1402_sha not in after_pending_shas
        after_filtered = {c["sha"]: c["filtered_reason"] for c in drift_after["filtered_pstack_commits"]}
        assert after_filtered[pstack_1400_sha] == "manifest"
        assert after_filtered[pstack_1401_sha] == "manifest"
        assert after_filtered[pstack_1402_sha] == "manifest"


def test_multiple_manifest_commits_and_mixed_fork_port_commit_reconcile():
    pstack_1389_sha = "eb55343ae3a4756eb49fee9367d1e870992414b4"
    pstack_1422_sha = "aa9d1dfec8a1e0a24e6cd71fb4f85d8ce66e75cb"

    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        _init_repo(repo)
        base_sha = _commit_files(
            repo,
            {"README.md": "base\n", "skills/statechart/SKILL.md": "orig\n"},
            "chore: base",
        )

        # Advance upstream-main with a commit absorbing pstack #1389.
        _git(repo, "checkout", "-b", "upstream-main", base_sha)
        up_1389 = _commit_files(
            repo,
            {"skills/statechart/SKILL.md": "upstream 1389\n"},
            "docs(statechart): tighten prose (pstack #1389) (#50)",
        )

        # Fork main diverges from base_sha with fork infra + multiple conflicting manifest-only
        # commits using different subject prefixes + a mixed commit touching manifest and a skill.
        _git(repo, "checkout", "main")
        manifest_v1 = {
            "schema_version": 1,
            "agystack_upstream": "https://github.com/jtaroreh/agystack.git",
            "agystack_sha": base_sha,
            "pstack_upstream": "https://github.com/cursor/plugins.git",
            "pstack_subdir": "pstack",
            "pstack_sha": "9e278fe4d4ecd8bfe98b1b79bf4be662efb338cc",
            "cooldown_days": 0,
            "ported_pstack_commits": [],
        }
        _commit_files(
            repo,
            {
                "scripts/upstream_sync.py": "# sync script\n",
                ".agystack-sync/manifest.json": json.dumps(manifest_v1, indent=2) + "\n",
            },
            "chore(fork): add sync infra",
        )

        manifest_v2 = dict(manifest_v1)
        manifest_v2["cooldown_days"] = 2
        manifest_v2["ported_pstack_commits"] = [{"sha": pstack_1422_sha, "pr": 1422, "status": "ported"}]
        _commit_files(
            repo,
            {".agystack-sync/manifest.json": json.dumps(manifest_v2, indent=2) + "\n"},
            "chore(fork): record pstack #1422 in sync manifest",
        )

        _commit_files(
            repo,
            {"skills/no-prose/SKILL.md": "# No prose\n"},
            f"feat(skills): port #1422\n\nUpstream-Pstack-Commit: {pstack_1422_sha}\nUpstream-Pstack-PR: #1422\n",
        )

        # Mixed commit: touches both manifest.json AND skills/statechart/SKILL.md for #1389.
        manifest_v3 = dict(manifest_v2)
        manifest_v3["cooldown_days"] = 3
        manifest_v3["ported_pstack_commits"] = [
            {"sha": pstack_1422_sha, "pr": 1422, "status": "ported"},
            {"sha": pstack_1389_sha, "pr": 1389, "status": "ported"},
        ]
        mixed_1389_sha = _commit_files(
            repo,
            {
                ".agystack-sync/manifest.json": json.dumps(manifest_v3, indent=2) + "\n",
                "skills/statechart/SKILL.md": "local 1389\n",
            },
            f"docs(statechart): mixed manifest and #1389 port\n\nUpstream-Pstack-Commit: {pstack_1389_sha}\nUpstream-Pstack-PR: #1389\n",
        )

        # Another manifest-only commit with a non-sync prefix modifying the same lines.
        manifest_v4 = dict(manifest_v3)
        manifest_v4["cooldown_days"] = 5
        _commit_files(
            repo,
            {".agystack-sync/manifest.json": json.dumps(manifest_v4, indent=2) + "\n"},
            "docs(sync): increase cooldown to 5 days",
        )

        manifest_v5 = dict(manifest_v4)
        manifest_v5["cooldown_days"] = 7
        _commit_files(
            repo,
            {".agystack-sync/manifest.json": json.dumps(manifest_v5, indent=2) + "\n"},
            f"{upstream_sync.SYNC_COMMIT_PREFIX} to deadbeef",
        )

        result = upstream_sync.reconcile(
            manifest_path=repo / ".agystack-sync" / "manifest.json",
            repo_root=repo,
            agystack_ref="upstream-main",
        )
        assert result["changed"] is True
        assert [c["sha"] for c in result["dropped_commits"]] == [mixed_1389_sha]
        assert (repo / "skills" / "statechart" / "SKILL.md").read_text(encoding="utf-8") == "upstream 1389\n"
        assert (repo / "skills" / "no-prose" / "SKILL.md").read_text(encoding="utf-8") == "# No prose\n"

        final_manifest = json.loads((repo / ".agystack-sync" / "manifest.json").read_text(encoding="utf-8"))
        assert final_manifest["agystack_sha"] == up_1389
        assert final_manifest["cooldown_days"] == 7
        by_pr = {e["pr"]: e for e in final_manifest["ported_pstack_commits"]}
        assert by_pr[1389]["status"] == "absorbed"
        assert by_pr[1389]["absorbed_by"] == up_1389
        assert by_pr[1422]["status"] == "ported"


def test_reconcile_rejects_non_ancestor_target_agystack_sha():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        _init_repo(repo)
        older_sha = _commit_files(repo, {"README.md": "v1\n"}, "chore: v1")
        current_sha = _commit_files(repo, {"README.md": "v2\n"}, "chore: v2")

        # Create a diverged branch from older_sha (not a descendant of current_sha).
        _git(repo, "checkout", "-b", "diverged-upstream", older_sha)
        _commit_files(repo, {"README.md": "rewritten\n"}, "chore: rewritten upstream")

        _git(repo, "checkout", "main")
        _git(repo, "branch", "older-upstream", older_sha)

        manifest_path = repo / ".agystack-sync" / "manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest = {
            "schema_version": 1,
            "agystack_upstream": "https://github.com/jtaroreh/agystack.git",
            "agystack_sha": current_sha,
            "pstack_upstream": "https://github.com/cursor/plugins.git",
            "pstack_subdir": "pstack",
            "pstack_sha": older_sha,
            "cooldown_days": 0,
            "ported_pstack_commits": [],
        }
        _commit_files(
            repo,
            {".agystack-sync/manifest.json": json.dumps(manifest, indent=2) + "\n"},
            "chore(fork): init manifest",
        )

        for bad_ref in ("diverged-upstream", "older-upstream"):
            with pytest.raises(RuntimeError, match="not a descendant"):
                upstream_sync.reconcile(
                    manifest_path=manifest_path,
                    repo_root=repo,
                    agystack_ref=bad_ref,
                )
            cli_proc = _run_cli(
                "reconcile",
                "--manifest",
                str(manifest_path),
                "--agystack-ref",
                bad_ref,
                cwd=repo,
            )
            assert cli_proc.returncode == 1
            assert "not a descendant" in cli_proc.stderr


def test_multi_trailer_commit_partial_and_full_absorption():
    pstack_1366_sha = "4d5593ed7f5d978ab643800443aad3d8c131d289"
    pstack_1389_sha = "eb55343ae3a4756eb49fee9367d1e870992414b4"

    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        _init_repo(repo)
        base_sha = _commit_files(repo, {"README.md": "base\n"}, "chore: base")

        _git(repo, "checkout", "-b", "upstream-main", base_sha)
        up_1366 = _commit_files(
            repo,
            {"skills/statechart/lean.md": "lean upstream\n"},
            "feat(statechart): land Lean 4 from pstack #1366 (#60)",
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
        multi_commit_sha = _commit_files(
            repo,
            {"skills/statechart/SKILL.md": "combined 1366+1389\n"},
            f"feat(statechart): port #1366 and #1389\n\n"
            f"Upstream-Pstack-Commit: {pstack_1366_sha}\n"
            f"Upstream-Pstack-PR: #1366\n"
            f"Upstream-Pstack-Commit: {pstack_1389_sha}\n"
            f"Upstream-Pstack-PR: #1389\n",
        )

        # Phase 1: Only #1366 is absorbed upstream -> commit must be KEPT, #1366 marked absorbed, #1389 marked ported.
        res1 = upstream_sync.reconcile(
            manifest_path=manifest_path,
            repo_root=repo,
            agystack_ref="upstream-main",
        )
        assert res1["dropped_commits"] == []
        assert [c["sha"] for c in res1["kept_commits"]] == [multi_commit_sha]

        m1 = json.loads(manifest_path.read_text(encoding="utf-8"))
        by_pr_1 = {e["pr"]: e for e in m1["ported_pstack_commits"]}
        assert by_pr_1[1366] == {"sha": pstack_1366_sha, "pr": 1366, "status": "absorbed", "absorbed_by": up_1366}
        assert by_pr_1[1389] == {"sha": pstack_1389_sha, "pr": 1389, "status": "ported"}

        # Phase 2: Upstream now absorbs #1389 -> commit has ALL trailers absorbed and must be DROPPED.
        _git(repo, "checkout", "upstream-main")
        up_1389 = _commit_files(
            repo,
            {"skills/statechart/SKILL.md": "upstream 1389\n"},
            "docs(statechart): tighten prose from pstack #1389 (#61)",
        )
        _git(repo, "checkout", "main")

        res2 = upstream_sync.reconcile(
            manifest_path=manifest_path,
            repo_root=repo,
            agystack_ref="upstream-main",
        )
        assert len(res2["dropped_commits"]) == 1
        assert res2["kept_commits"] == []

        m2 = json.loads(manifest_path.read_text(encoding="utf-8"))
        by_pr_2 = {e["pr"]: e for e in m2["ported_pstack_commits"]}
        assert by_pr_2[1366] == {"sha": pstack_1366_sha, "pr": 1366, "status": "absorbed", "absorbed_by": up_1366}
        assert by_pr_2[1389] == {"sha": pstack_1389_sha, "pr": 1389, "status": "absorbed", "absorbed_by": up_1389}

        # Phase 3: Upstream commit carrying multiple trailers updates ALL entries in manifest.
        _git(repo, "checkout", "upstream-main")
        up_multi = _commit_files(
            repo,
            {"skills/extra/SKILL.md": "upstream multi\n"},
            "feat(skills): port #1410 and #1411 (#62)\n\n"
            "Upstream-Pstack-Commit: 1111111111111111111111111111111111111410\n"
            "Upstream-Pstack-PR: #1410\n"
            "Upstream-Pstack-Commit: 2222222222222222222222222222222222221411\n"
            "Upstream-Pstack-PR: #1411\n",
        )
        _git(repo, "checkout", "main")

        upstream_sync.reconcile(
            manifest_path=manifest_path,
            repo_root=repo,
            agystack_ref="upstream-main",
        )
        m3 = json.loads(manifest_path.read_text(encoding="utf-8"))
        by_pr_3 = {e["pr"]: e for e in m3["ported_pstack_commits"]}
        assert by_pr_3[1410] == {
            "sha": "1111111111111111111111111111111111111410",
            "pr": 1410,
            "status": "absorbed",
            "absorbed_by": up_multi,
        }
        assert by_pr_3[1411] == {
            "sha": "2222222222222222222222222222222222221411",
            "pr": 1411,
            "status": "absorbed",
            "absorbed_by": up_multi,
        }


def test_reconcile_rollback_on_manifest_commit_failure_and_base_exception(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        _init_repo(repo)
        base_sha = _commit_files(repo, {"README.md": "base\n"}, "chore: base")
        _git(repo, "checkout", "-b", "upstream-main", base_sha)
        up_sha = _commit_files(repo, {"README.md": "upstream v2\n"}, "feat: upstream update (#70)")

        _git(repo, "checkout", "main")
        manifest_path = repo / ".agystack-sync" / "manifest.json"
        orig_manifest = {
            "schema_version": 1,
            "agystack_upstream": "https://github.com/jtaroreh/agystack.git",
            "agystack_sha": base_sha,
            "pstack_upstream": "https://github.com/cursor/plugins.git",
            "pstack_subdir": "pstack",
            "pstack_sha": "1111111111111111111111111111111111111111",
            "cooldown_days": 0,
            "ported_pstack_commits": [],
        }
        orig_manifest_text = json.dumps(orig_manifest, indent=2) + "\n"
        _commit_files(repo, {".agystack-sync/manifest.json": orig_manifest_text}, "chore(fork): init manifest")
        _commit_files(repo, {"scripts/upstream_sync.py": "# fork sync\n"}, "chore(fork): add sync tool")
        orig_head = _git(repo, "rev-parse", "HEAD")

        hook_path = repo / ".git" / "hooks" / "pre-commit"
        hook_path.parent.mkdir(parents=True, exist_ok=True)
        hook_path.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook_path.chmod(0o755)

        untracked_note = repo / "untracked_notes.txt"
        untracked_note.write_text("keep me safe\n", encoding="utf-8")

        with pytest.raises(upstream_sync.SyncError):
            upstream_sync.reconcile(
                manifest_path=manifest_path,
                repo_root=repo,
                agystack_ref=base_sha,
                pstack_sha="2222222222222222222222222222222222222222",
            )
        assert _git(repo, "rev-parse", "HEAD") == orig_head
        assert _git(repo, "status", "--porcelain", "--untracked-files=no") == ""
        assert manifest_path.read_text(encoding="utf-8") == orig_manifest_text
        assert untracked_note.read_text(encoding="utf-8") == "keep me safe\n"

        with pytest.raises(upstream_sync.SyncError):
            upstream_sync.reconcile(
                manifest_path=manifest_path,
                repo_root=repo,
                agystack_ref="upstream-main",
            )
        assert _git(repo, "symbolic-ref", "--short", "HEAD") == "main"
        assert _git(repo, "rev-parse", "HEAD") == orig_head
        assert _git(repo, "status", "--porcelain", "--untracked-files=no") == ""
        assert _git(repo, "branch", "--list", "_agystack-reconcile-*") == ""
        assert manifest_path.read_text(encoding="utf-8") == orig_manifest_text
        assert untracked_note.read_text(encoding="utf-8") == "keep me safe\n"

        hook_path.unlink()
        real_run_git = upstream_sync._run_git

        def interrupt_on_commit(r: Path, args, **kwargs):
            if args and args[0] == "commit":
                raise KeyboardInterrupt("simulated interrupt during manifest commit")
            return real_run_git(r, args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(upstream_sync, "_run_git", interrupt_on_commit)
            with pytest.raises(KeyboardInterrupt):
                upstream_sync.reconcile(
                    manifest_path=manifest_path,
                    repo_root=repo,
                    agystack_ref="upstream-main",
                )
        assert _git(repo, "symbolic-ref", "--short", "HEAD") == "main"
        assert _git(repo, "rev-parse", "HEAD") == orig_head
        assert _git(repo, "status", "--porcelain", "--untracked-files=no") == ""
        assert _git(repo, "branch", "--list", "_agystack-reconcile-*") == ""
        assert manifest_path.read_text(encoding="utf-8") == orig_manifest_text

        _git(repo, "checkout", "--detach", orig_head)
        hook_path.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook_path.chmod(0o755)
        with pytest.raises(upstream_sync.SyncError):
            upstream_sync.reconcile(
                manifest_path=manifest_path,
                repo_root=repo,
                agystack_ref="upstream-main",
            )
        assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
        assert _git(repo, "rev-parse", "HEAD") == orig_head
        assert _git(repo, "status", "--porcelain", "--untracked-files=no") == ""
        assert _git(repo, "branch", "--list", "_agystack-reconcile-*") == ""
        assert untracked_note.read_text(encoding="utf-8") == "keep me safe\n"

        hook_path.unlink()
        _git(repo, "checkout", "main")
        untracked_note.unlink()

        res = upstream_sync.reconcile(
            manifest_path=manifest_path,
            repo_root=repo,
            agystack_ref="upstream-main",
        )
        assert res["changed"] is True
        assert _git(repo, "status", "--porcelain") == ""
        assert _git(repo, "branch", "--list", "_agystack-reconcile-*") == ""
        assert json.loads(manifest_path.read_text(encoding="utf-8"))["agystack_sha"] == up_sha

        outside_manifest = Path(tmp) / "outside-manifest.json"
        outside_manifest.write_text(orig_manifest_text, encoding="utf-8")
        with pytest.raises(upstream_sync.SyncError, match="inside repository root"):
            upstream_sync.reconcile(
                manifest_path=outside_manifest,
                repo_root=repo,
                agystack_ref="upstream-main",
            )


def test_reconcile_untracked_manifest_fast_path_post_commit_rollback(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        _init_repo(repo)
        base_sha = _commit_files(repo, {"README.md": "base\n"}, "chore: base")
        orig_head = _git(repo, "rev-parse", "HEAD")
        manifest_path = repo / ".agystack-sync" / "manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        orig_manifest_text = (
            json.dumps(
                {
                    "schema_version": 1,
                    "agystack_sha": base_sha,
                    "pstack_sha": "1111111111111111111111111111111111111111",
                    "ported_pstack_commits": [],
                },
                indent=2,
            )
            + "\n"
        )
        manifest_path.write_text(orig_manifest_text, encoding="utf-8")
        unrelated_untracked = repo / "local_scratch.txt"
        unrelated_untracked.write_text("preserve\n", encoding="utf-8")

        real_run_git = upstream_sync._run_git

        def interrupt_after_commit(r: Path, args, **kwargs):
            proc = real_run_git(r, args, **kwargs)
            if args and args[0] == "commit":
                raise KeyboardInterrupt("post-commit interrupt")
            return proc

        with monkeypatch.context() as mp:
            mp.setattr(upstream_sync, "_run_git", interrupt_after_commit)
            with pytest.raises(KeyboardInterrupt):
                upstream_sync.reconcile(
                    manifest_path=manifest_path,
                    repo_root=repo,
                    agystack_ref=base_sha,
                    pstack_sha="2222222222222222222222222222222222222222",
                )

        assert _git(repo, "rev-parse", "HEAD") == orig_head
        assert _git(repo, "diff", "--cached", "--quiet") == ""
        assert manifest_path.read_text(encoding="utf-8") == orig_manifest_text
        assert unrelated_untracked.read_text(encoding="utf-8") == "preserve\n"
        proc_tracked = subprocess.run(
            ["git", "-C", str(repo), "ls-files", "--error-unmatch", ".agystack-sync/manifest.json"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_tracked.returncode != 0


def test_extracted_purity_and_sync_modules_are_fork_only():
    for rel_path in (
        "scripts/_git_sync_common.py",
        "scripts/_purity_git_objects.py",
        "scripts/_purity_markdown_checks.py",
        "scripts/_purity_model_overlay.py",
    ):
        assert upstream_sync.is_fork_only_path(rel_path) is True


def test_upstream_sync_evicts_foreign_git_sync_common_module() -> None:
    saved_modules = dict(sys.modules)
    saved_path = list(sys.path)
    fake_common = types.ModuleType("_git_sync_common")
    fake_common.__file__ = "/tmp/foreign/_git_sync_common.py"
    script_path = REPO_ROOT / "scripts" / "upstream_sync.py"
    try:
        sys.modules["_git_sync_common"] = fake_common
        spec = importlib.util.spec_from_file_location("upstream_sync_foreign_test", script_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)

        loaded_common = sys.modules.get("_git_sync_common")
        assert loaded_common is not None and loaded_common is not fake_common
        assert Path(loaded_common.__file__).resolve() == (REPO_ROOT / "scripts" / "_git_sync_common.py").resolve()
    finally:
        sys.modules.clear()
        sys.modules.update(saved_modules)
        sys.path[:] = saved_path
