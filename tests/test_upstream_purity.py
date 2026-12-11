import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_upstream_purity.py"
PSTACK_LIVE_DIR = Path("/tmp/rearch_cursor_plugins/pstack")
PRE_REVERT_SHA = "329240ce301b217d7269ce3d65cc5e2bbab78a4c"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from check_upstream_purity import (
    ANTIGRAVITY_TOOL_ALLOWLIST,
    CheckStatus,
    check_antigravity_tool_allowlist,
    check_fork_pollution,
    main,
)


def _run_purity(
    *args: str, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        cwd=str(cwd or REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"git {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}"
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    _git(path, "config", "user.name", "Purity Test")
    _git(path, "config", "user.email", "purity-test@example.com")


def _commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", *files.keys())
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _build_synthetic_repo(root: Path) -> tuple[Path, str, str]:
    """Create a minimal valid git repo with 24 principle files and base hashes."""
    repo = root / "synth-agystack"
    _init_repo(repo)

    pstack_sha = "aa9d1dfec8a1e0a24e6cd71fb4f85d8ce66e75cb"
    ported_sha = "4d5593ed7f5d978ab643800443aad3d8c131d289"

    base_files: dict[str, str] = {
        "skills/poteto-mode/SKILL.md": "# Poteto mode\nClean base.\n",
        "skills/poteto-mode/references/antigravity-tools.md": (
            "| `AskQuestion` | `ask_question` tool for interactive questions |\n"
        ),
        "skills/poteto-mode/scripts/watch-pr/cli.ts": "export const v = 1;\n",
        "skills/agystack/SKILL.md": "# agystack\nClean adapter.\n",
        "rules/AGENTS.md": "# Rules\nClean.\n",
        "agents/poteto-agent.md": "# Agent\nClean.\n",
    }
    principle_hashes: dict[str, str] = {}
    for idx in range(24):
        slug = "prove-it-works" if idx == 0 else f"p{idx:02d}"
        rel = f"skills/principle-{slug}/SKILL.md"
        content = f"---\nname: principle-{slug}\ndescription: test\n---\nPrinciple {idx}\n"
        base_files[rel] = content
        principle_hashes[rel] = hashlib.sha256(content.encode("utf-8")).hexdigest()

    base_sha = _commit_files(repo, base_files, "chore: upstream agystack base")

    manifest = {
        "schema_version": 1,
        "agystack_upstream": "https://github.com/jtaroreh/agystack.git",
        "agystack_sha": base_sha,
        "pstack_upstream": "https://github.com/cursor/plugins.git",
        "pstack_subdir": "pstack",
        "pstack_sha": pstack_sha,
        "cooldown_days": 0,
        "ported_pstack_commits": [
            {"sha": ported_sha, "pr": 1366, "status": "ported"}
        ],
    }
    hashes_doc = {
        "schema_version": 1,
        "pstack_sha": pstack_sha,
        "pstack_subdir": "pstack",
        "file_count": len(principle_hashes),
        "files": principle_hashes,
    }
    _commit_files(
        repo,
        {
            ".agystack-sync/manifest.json": json.dumps(manifest, indent=2) + "\n",
            ".agystack-sync/pstack_base_hashes.json": json.dumps(hashes_doc, indent=2)
            + "\n",
        },
        "chore(fork): add sync manifest and base hashes",
    )

    # Exempt adapter edits and approved Upstream-Pstack-Commit port should pass.
    _commit_files(
        repo,
        {
            "skills/agystack/SKILL.md": "# agystack\nAdapter update.\n",
            "skills/poteto-mode/references/antigravity-tools.md": (
                "| `AskQuestion` | `ask_question` tool for interactive questions |\n"
                "| `Task` | `invoke_subagent` |\n"
            ),
            "skills/poteto-mode/scripts/watch-pr/cli.ts": "export const v = 2;\n",
        },
        "feat(adapter): update agystack boundary files",
    )
    _commit_files(
        repo,
        {"skills/statechart/SKILL.md": "# Statechart\nPorted cleanly.\n"},
        f"feat(statechart): port pstack #1366\n\nUpstream-Pstack-Commit: {ported_sha}\n",
    )
    return repo, base_sha, pstack_sha


def test_base_hashes_manifest_completeness_and_architecture_doc():
    manifest = json.loads(
        (REPO_ROOT / ".agystack-sync" / "manifest.json").read_text(encoding="utf-8")
    )
    hashes_doc = json.loads(
        (REPO_ROOT / ".agystack-sync" / "pstack_base_hashes.json").read_text(
            encoding="utf-8"
        )
    )
    assert hashes_doc["pstack_sha"] == manifest["pstack_sha"]
    assert hashes_doc["file_count"] == 541
    assert len(hashes_doc["files"]) == 541

    principle_keys = [
        k
        for k in hashes_doc["files"]
        if k.startswith("skills/principle-") and k.endswith("/SKILL.md")
    ]
    assert len(principle_keys) == 24

    agystack_skill = (REPO_ROOT / "skills" / "agystack" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    for token in (
        "Three-layer anti-corruption architecture",
        "pstack",
        "<handle>-mode",
        "agystack-models.md",
        "invoke_subagent",
        "ask_question",
        "<appDataDir>/brain/<conversation-id>/",
        "worker.md",
        "references/antigravity-tools.md",
        "## Non-negotiables",
    ):
        assert token in agystack_skill, f"skills/agystack/SKILL.md missing {token!r}"


def test_clean_branch_head_passes_all_purity_checks():
    assert os.access(SCRIPT_PATH, os.X_OK), f"{SCRIPT_PATH} must be executable (0755)"

    proc = _run_purity("--json")
    assert proc.returncode == 0, f"Purity check failed:\n{proc.stdout}\n{proc.stderr}"
    report = json.loads(proc.stdout)
    assert report["ok"] is True
    by_name = {c["name"]: c for c in report["checks"]}
    assert by_name["pstack_base_parity"]["status"] == "pass"
    assert by_name["fork_pollution_guard"]["status"] == "pass"
    assert by_name["cursor_token_leakage"]["status"] == "pass"
    assert by_name["antigravity_tool_allowlist"]["status"] == "pass"

    if PSTACK_LIVE_DIR.is_dir():
        live_proc = _run_purity("--pstack-dir", str(PSTACK_LIVE_DIR), "--json")
        assert live_proc.returncode == 0, (
            f"Live --pstack-dir check failed:\n{live_proc.stdout}\n{live_proc.stderr}"
        )
        live_report = json.loads(live_proc.stdout)
        assert live_report["ok"] is True
        assert str(PSTACK_LIVE_DIR) in (
            {c["name"]: c for c in live_report["checks"]}["pstack_base_parity"][
                "summary"
            ]
        )


def test_fails_on_synthetic_1_byte_mutation_to_principle_skill():
    with tempfile.TemporaryDirectory() as tmp:
        repo, _, _ = _build_synthetic_repo(Path(tmp))
        assert _run_purity("--repo", str(repo), "--json").returncode == 0

        target = repo / "skills" / "principle-prove-it-works" / "SKILL.md"
        original = target.read_bytes()
        target.write_bytes(original + b" ")

        proc = _run_purity("--repo", str(repo), "--json")
        assert proc.returncode != 0
        report = json.loads(proc.stdout)
        assert report["ok"] is False
        by_name = {c["name"]: c for c in report["checks"]}
        assert by_name["pstack_base_parity"]["status"] == "fail"
        assert any(
            "skills/principle-prove-it-works/SKILL.md" in v
            for v in by_name["pstack_base_parity"]["violations"]
        )


def test_fails_on_synthetic_1_byte_fork_edit_to_poteto_mode_uncommitted_and_committed():
    with tempfile.TemporaryDirectory() as tmp:
        repo, _, _ = _build_synthetic_repo(Path(tmp))
        target = repo / "skills" / "poteto-mode" / "SKILL.md"
        original = target.read_text(encoding="utf-8")

        # Case 1: Uncommitted 1-byte fork edit.
        target.write_text(original + " ", encoding="utf-8")
        uncommitted_proc = _run_purity("--repo", str(repo), "--json")
        assert uncommitted_proc.returncode != 0
        uncommitted_report = json.loads(uncommitted_proc.stdout)
        assert uncommitted_report["ok"] is False
        by_name = {c["name"]: c for c in uncommitted_report["checks"]}
        assert by_name["fork_pollution_guard"]["status"] == "fail"
        assert any(
            "skills/poteto-mode/SKILL.md" in v
            for v in by_name["fork_pollution_guard"]["violations"]
        )

        # Case 2: Committed 1-byte fork edit without Upstream-Pstack-Commit trailer.
        _commit_files(
            repo,
            {"skills/poteto-mode/SKILL.md": original + " "},
            "docs(poteto-mode): unapproved fork rule",
        )
        committed_proc = _run_purity("--repo", str(repo), "--json")
        assert committed_proc.returncode != 0
        committed_report = json.loads(committed_proc.stdout)
        assert committed_report["ok"] is False
        by_name = {c["name"]: c for c in committed_report["checks"]}
        assert by_name["fork_pollution_guard"]["status"] == "fail"
        assert any(
            "skills/poteto-mode/SKILL.md" in v
            for v in by_name["fork_pollution_guard"]["violations"]
        )


def test_fails_against_pre_revert_commit_329240c():
    probe = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "cat-file", "-e", f"{PRE_REVERT_SHA}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if probe.returncode != 0:
        pytest.skip(f"Commit {PRE_REVERT_SHA} unavailable in shallow checkout")

    proc = _run_purity("--target-ref", PRE_REVERT_SHA, "--json")
    assert proc.returncode != 0
    report = json.loads(proc.stdout)
    assert report["ok"] is False
    by_name = {c["name"]: c for c in report["checks"]}
    assert by_name["fork_pollution_guard"]["status"] == "fail"
    violations_text = "\n".join(by_name["fork_pollution_guard"]["violations"])
    for expected in (
        "skills/poteto-mode/SKILL.md",
        "skills/poteto-mode/playbooks/shipping.md",
        "skills/show-me-your-work/SKILL.md",
        "skills/blast-radius/SKILL.md",
    ):
        assert expected in violations_text, f"Expected {expected} flagged at {PRE_REVERT_SHA}"


def test_skips_history_check_when_base_sha_absent_and_catches_cursor_leakage():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo, _, _ = _build_synthetic_repo(root)

        # Shallow clone with depth=1 lacks base_sha -> Check 2 skips gracefully while Check 1 & 3 pass.
        shallow = root / "shallow"
        subprocess.run(
            ["git", "clone", "--depth", "1", f"file://{repo}", str(shallow)],
            check=True,
            capture_output=True,
            text=True,
        )
        shallow_proc = _run_purity("--repo", str(shallow), "--json")
        assert shallow_proc.returncode == 0, shallow_proc.stdout
        shallow_report = json.loads(shallow_proc.stdout)
        by_name = {c["name"]: c for c in shallow_report["checks"]}
        assert by_name["pstack_base_parity"]["status"] == "pass"
        assert by_name["fork_pollution_guard"]["status"] == "skip"
        assert by_name["cursor_token_leakage"]["status"] == "pass"
        assert by_name["antigravity_tool_allowlist"]["status"] == "pass"

        # Inject Cursor token leakage in an adapter skill -> Check 3 fails.
        leaked = repo / "skills" / "agystack" / "SKILL.md"
        leaked.write_text("Load `.cursor/rules/pstack-models.mdc`.\n", encoding="utf-8")
        leak_proc = _run_purity("--repo", str(repo), "--json")
        assert leak_proc.returncode != 0
        leak_report = json.loads(leak_proc.stdout)
        leak_checks = {c["name"]: c for c in leak_report["checks"]}
        assert leak_checks["cursor_token_leakage"]["status"] == "fail"
        assert any(
            "skills/agystack/SKILL.md:1" in v
            for v in leak_checks["cursor_token_leakage"]["violations"]
        )

        # Clean up leaked edit and verify live --pstack-dir mismatch is caught too.
        _git(repo, "checkout", "--", "skills/agystack/SKILL.md")
        fake_pstack = root / "fake-pstack"
        shutil.copytree(repo / "skills", fake_pstack / "skills")
        (fake_pstack / "skills" / "principle-prove-it-works" / "SKILL.md").write_text(
            "drifted upstream\n", encoding="utf-8"
        )
        pstack_proc = _run_purity(
            "--repo", str(repo), "--pstack-dir", str(fake_pstack), "--json"
        )
        assert pstack_proc.returncode != 0
        pstack_report = json.loads(pstack_proc.stdout)
        pstack_checks = {c["name"]: c for c in pstack_report["checks"]}
        assert pstack_checks["pstack_base_parity"]["status"] == "fail"


def test_reverted_fork_commit_does_not_block_subsequent_approved_pstack_port():
    with tempfile.TemporaryDirectory() as tmp:
        repo, _, _ = _build_synthetic_repo(Path(tmp))
        target = repo / "skills" / "poteto-mode" / "SKILL.md"
        orig = target.read_text(encoding="utf-8")
        _commit_files(repo, {"skills/poteto-mode/SKILL.md": orig + "\nunapproved\n"}, "docs: bad fork edit")
        _commit_files(repo, {"skills/poteto-mode/SKILL.md": orig}, "revert: restore pure poteto-mode")
        _commit_files(
            repo,
            {"skills/poteto-mode/SKILL.md": orig + "\n<!-- legit upstream port -->\n"},
            "feat(skills): port upstream update\n\nUpstream-Pstack-Commit: 4d5593ed7f5d978ab643800443aad3d8c131d289",
        )
        proc = _run_purity("--repo", str(repo), "--json")
        assert proc.returncode == 0, f"Future approved port blocked by reverted history:\n{proc.stdout}\n{proc.stderr}"


def test_merge_commit_pollution_rejected_even_after_approved_port(
    tmp_path: Path,
) -> None:
    repo, base_sha, _ = _build_synthetic_repo(tmp_path)
    manifest = json.loads(
        (repo / ".agystack-sync" / "manifest.json").read_text(encoding="utf-8")
    )
    ported_sha = manifest["ported_pstack_commits"][0]["sha"]
    target = repo / "skills" / "poteto-mode" / "SKILL.md"
    approved_content = target.read_text(encoding="utf-8") + "\n<!-- legit port -->\n"
    _commit_files(
        repo,
        {"skills/poteto-mode/SKILL.md": approved_content},
        f"feat(poteto-mode): port upstream\n\nUpstream-Pstack-Commit: {ported_sha}\n",
    )

    _git(repo, "checkout", "-b", "side-branch", base_sha)
    _commit_files(repo, {"README.md": "# Side branch\n"}, "docs: side branch edit")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "--no-commit", "side-branch")
    target.write_text(approved_content + "\nsneaky merge edit\n", encoding="utf-8")
    _git(repo, "add", "skills/poteto-mode/SKILL.md")
    _git(repo, "commit", "-m", "Merge side branch with sneaky edit")

    result = check_fork_pollution(repo_root=repo, manifest=manifest)
    assert result.status == CheckStatus.FAIL
    assert any("unattributed merge edit" in v for v in result.violations)
    assert main(["--repo", str(repo)]) == 1


def test_check_antigravity_tool_allowlist_passes_on_repo() -> None:
    result = check_antigravity_tool_allowlist(repo_root=REPO_ROOT)
    assert result.status == CheckStatus.PASS, result.violations
    assert result.violations == []


def test_check_antigravity_tool_allowlist_catches_phantom_tools_and_preserves_allowances(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)

    # Allowed patterns: /schedule slash command, plain-English schedule prose, browser_sandbox read_file,
    # valid agent frontmatter tools, and frozen Layer-1 skill prose.
    (repo / "docs" / "guide").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "guide" / "07-overnight.md").write_text(
        "Use `/goal` with `/schedule` (`create_trigger`).\n"
        "Maintain an active heartbeat schedule (every 60-120s).\n"
        "Stage files in `browser_sandbox/references/mock.png` for `read_file` inspection.\n",
        encoding="utf-8",
    )
    (repo / "agents" / "poteto-agent.md").write_text(
        "---\n"
        "name: poteto-agent\n"
        "tools: [view_file, replace_file_content, create_trigger, delete_trigger]\n"
        "---\n"
        "Use `create_trigger` and `delete_trigger`.\n",
        encoding="utf-8",
    )
    (repo / "skills" / "why").mkdir(parents=True, exist_ok=True)
    (repo / "skills" / "why" / "SKILL.md").write_text(
        'Frozen Layer-1 file with TimerCondition: "never" and `schedule`.\n',
        encoding="utf-8",
    )

    clean_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert clean_res.status == CheckStatus.PASS, clean_res.violations

    # Reject phantom schedule(DurationSeconds: 300), TimerCondition, backticked `schedule`, `edit_file`,
    # bare `read_file`, and unknown tools in agents/poteto-agent.md frontmatter.
    (repo / "rules" / "AGENTS.md").write_text(
        'Arm schedule(DurationSeconds: 300, TimerCondition: "never").\n',
        encoding="utf-8",
    )
    (repo / "skills" / "agystack" / "SKILL.md").write_text(
        "Pair `/goal` with `schedule` and CronExpression.\n"
        "Call `edit_file` and `read_file` directly.\n",
        encoding="utf-8",
    )
    (repo / "agents" / "poteto-agent.md").write_text(
        "---\n"
        "name: poteto-agent\n"
        "tools: [view_file, phantom_tool]\n"
        "---\n"
        "Body.\n",
        encoding="utf-8",
    )

    bad_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert bad_res.status == CheckStatus.FAIL
    joined = "\n".join(bad_res.violations)
    assert "rules/AGENTS.md:1" in joined
    assert "skills/agystack/SKILL.md:1" in joined
    assert "skills/agystack/SKILL.md:2" in joined
    assert "agents/poteto-agent.md:3" in joined
    assert "phantom_tool" in joined
    assert "skills/why/SKILL.md" not in joined

    # Also test TimerCondition alone, CronExpression alone, multiline frontmatter tools, and git target_ref mode.
    assert "view_file" in ANTIGRAVITY_TOOL_ALLOWLIST
    (repo / "rules" / "AGENTS.md").write_text('TimerCondition: "never"\n', encoding="utf-8")
    (repo / "skills" / "agystack" / "SKILL.md").write_text("CronExpression\n", encoding="utf-8")
    (repo / "agents" / "poteto-agent.md").write_text(
        "---\n"
        "name: poteto-agent\n"
        "tools:\n"
        "  - view_file\n"
        "  - bogus_agent_tool\n"
        "---\n"
        "Body.\n",
        encoding="utf-8",
    )
    sha = _commit_files(
        repo,
        {
            "rules/AGENTS.md": 'TimerCondition: "never"\n',
            "skills/agystack/SKILL.md": "CronExpression\n",
            "agents/poteto-agent.md": (repo / "agents" / "poteto-agent.md").read_text(
                encoding="utf-8"
            ),
        },
        "test: inject check 4 violations",
    )
    ref_res = check_antigravity_tool_allowlist(repo_root=repo, target_ref=sha)
    assert ref_res.status == CheckStatus.FAIL
    ref_joined = "\n".join(ref_res.violations)
    assert "rules/AGENTS.md:1" in ref_joined
    assert "skills/agystack/SKILL.md:1" in ref_joined
    assert "bogus_agent_tool" in ref_joined
    assert _run_purity("--repo", str(repo), "--target-ref", sha, "--json").returncode != 0


def test_check_antigravity_tool_allowlist_rejects_unclosed_and_duplicate_agent_frontmatter(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)

    # Empty closed frontmatter and indented scalar lines must still pass.
    (repo / "agents" / "empty-fm.md").write_text("---\n---\nBody.\n", encoding="utf-8")
    (repo / "agents" / "nested-ok.md").write_text(
        "---\n"
        "name: nested-ok\n"
        "description: |\n"
        "  example:\n"
        "  tools: [view_file]\n"
        "tools: [view_file]\n"
        "---\n"
        "Body.\n",
        encoding="utf-8",
    )
    ok_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert ok_res.status == CheckStatus.PASS, ok_res.violations

    # (a) Unclosed YAML frontmatter must fail Check 4.
    (repo / "agents" / "unclosed.md").write_text(
        "---\nname: unclosed\ntools: [view_file]\n",
        encoding="utf-8",
    )
    unclosed_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert unclosed_res.status == CheckStatus.FAIL
    unclosed_joined = "\n".join(unclosed_res.violations)
    assert "agents/unclosed.md:1" in unclosed_joined
    assert "unclosed YAML frontmatter" in unclosed_joined
    (repo / "agents" / "unclosed.md").unlink()

    # (b) Duplicate tools: keys must fail Check 4 and validate every tool across frontmatter.
    (repo / "agents" / "dup.md").write_text(
        "---\n"
        "name: dup\n"
        "tools: [view_file]\n"
        "tools: [grep_search]\n"
        "---\n"
        "Body.\n",
        encoding="utf-8",
    )
    dup_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert dup_res.status == CheckStatus.FAIL
    dup_joined = "\n".join(dup_res.violations)
    assert "agents/dup.md:4" in dup_joined
    assert "duplicate tools: key in frontmatter" in dup_joined

    # Duplicate tools: across intervening keys and multiline blocks must also catch phantom tools.
    (repo / "agents" / "dup.md").write_text(
        "---\n"
        "name: dup\n"
        "tools:\n"
        "  - view_file\n"
        "  - phantom_first\n"
        "model: inherit\n"
        "tools: [\n"
        "  grep_search,\n"
        "  phantom_second,\n"
        "]\n"
        "---\n"
        "Body.\n",
        encoding="utf-8",
    )
    dup_phantom_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert dup_phantom_res.status == CheckStatus.FAIL
    dup_phantom_joined = "\n".join(dup_phantom_res.violations)
    assert "agents/dup.md:7: duplicate tools: key in frontmatter" in dup_phantom_joined
    assert "agents/dup.md:5" in dup_phantom_joined
    assert "phantom_first" in dup_phantom_joined
    assert "agents/dup.md:9" in dup_phantom_joined
    assert "phantom_second" in dup_phantom_joined


def test_check_antigravity_tool_allowlist_tightens_browser_sandbox_read_file_guard(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)
    guide = repo / "docs" / "guide" / "07-overnight.md"
    guide.parent.mkdir(parents=True, exist_ok=True)

    # Legitimate browser_sandbox/references and browser subagent reference staging docs pass.
    guide.write_text(
        "Stage files in `browser_sandbox/references/mock.png` for `read_file` inspection.\n"
        "Use `read_file` only for `browser` subagent `browser_sandbox` reference staging.\n",
        encoding="utf-8",
    )
    pass_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert pass_res.status == CheckStatus.PASS, pass_res.violations

    # Unanchored browser_sandbox + workspace/host/second-target/tools: read_file mentions fail.
    guide.write_text(
        "Use `read_file` on arbitrary workspace files alongside `browser_sandbox`.\n"
        "Use `read_file` on workspace files when using `browser_sandbox`.\n"
        "Use `read_file` on host files with `browser_sandbox/references`.\n"
        "Stage `browser_sandbox/references/a.png` for `read_file` and call `read_file` on `src/app.py`.\n"
        "tools: [read_file]\n"
        "tools: [read_file] # browser_sandbox/references\n",
        encoding="utf-8",
    )
    fail_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert fail_res.status == CheckStatus.FAIL
    joined = "\n".join(fail_res.violations)
    for lineno in range(1, 7):
        assert f"docs/guide/07-overnight.md:{lineno}" in joined


def test_check_antigravity_tool_allowlist_fails_on_invalid_target_ref(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)

    for bad_ref in ("nonexistent-ref", "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"):
        res = check_antigravity_tool_allowlist(repo_root=repo, target_ref=bad_ref)
        assert res.status == CheckStatus.FAIL
        assert res.violations
        assert "ls-tree" in res.violations[0]
        assert bad_ref in res.violations[0]


def test_check_antigravity_tool_allowlist_scans_legacy_mapping_rows_in_antigravity_tools(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)
    tools_ref = repo / "skills" / "poteto-mode" / "references" / "antigravity-tools.md"

    # Legitimate legacy Cursor -> Antigravity mapping rows remain allowed.
    tools_ref.write_text(
        "| `AskQuestion` | `ask_question` tool for interactive questions |\n"
        '| `subagent_type: generalPurpose` | `TypeName: "self"` |\n'
        "| `run_in_background: true` | Default. Antigravity subagents run concurrently |\n",
        encoding="utf-8",
    )
    clean_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert clean_res.status == CheckStatus.PASS, clean_res.violations
    assert _run_purity("--repo", str(repo), "--json").returncode == 0

    # Phantom Antigravity tools inside otherwise-allowed mapping rows must fail Check 4.
    tools_ref.write_text(
        '| `subagent_type: bad1` | `TypeName: "self"` with schedule(DurationSeconds: 300) |\n'
        '| `subagent_type: bad2` | `TypeName: "self"` with `schedule` |\n'
        "| `AskQuestion` | `ask_question` or `edit_file` |\n"
        "| `run_in_background: true` | Default. Antigravity subagents call `read_file` |\n",
        encoding="utf-8",
    )
    bad_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert bad_res.status == CheckStatus.FAIL
    joined = "\n".join(bad_res.violations)
    for lineno in range(1, 5):
        assert f"skills/poteto-mode/references/antigravity-tools.md:{lineno}" in joined


def test_check_antigravity_tool_allowlist_rejects_single_out_of_scope_read_file_clause(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)
    guide = repo / "docs" / "guide" / "07-overnight.md"
    guide.parent.mkdir(parents=True, exist_ok=True)

    guide.write_text(
        "Use `read_file` on repo files, and stage images in `browser_sandbox/references`.\n"
        "Use `read_file` on `src/app.py`, and stage images in `browser_sandbox/references`.\n"
        "Stage images in `browser_sandbox/references` or call `read_file` on `src/app.py`.\n"
        "Stage images in `browser_sandbox/references`, then call `read_file` on `src/app.py`.\n"
        "Use `read_file` on `src/app.py`. Stage images in `browser_sandbox/references`.\n",
        encoding="utf-8",
    )
    fail_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert fail_res.status == CheckStatus.FAIL
    joined = "\n".join(fail_res.violations)
    for lineno in range(1, 6):
        assert f"docs/guide/07-overnight.md:{lineno}" in joined

    # Legitimate single-clause browser_sandbox/references doc and the real repo still pass.
    guide.write_text(
        "Stage files in `browser_sandbox/references/mock.png` for `read_file` inspection.\n",
        encoding="utf-8",
    )
    pass_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert pass_res.status == CheckStatus.PASS, pass_res.violations
    repo_res = check_antigravity_tool_allowlist(repo_root=REPO_ROOT)
    assert repo_res.status == CheckStatus.PASS, repo_res.violations
