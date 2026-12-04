import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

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
            "docs(statechart): tighten prose for Antigravity surfaces (#1389)",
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
            "feat(statechart): land Lean 4 proof compilation (#1366)",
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
                ".github/workflows/upstream-sync.yml",
                "tests/test_upstream_sync.py",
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
