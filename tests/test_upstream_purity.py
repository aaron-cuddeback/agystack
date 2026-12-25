import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_upstream_purity.py"
PSTACK_LIVE_DIR = Path("/tmp/rearch_cursor_plugins/pstack")
PRE_REVERT_SHA = "329240ce301b217d7269ce3d65cc5e2bbab78a4c"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "skills" / "setup-agystack" / "scripts"))
import setup_runtime
from check_upstream_purity import (
    ANTIGRAVITY_TOOL_ALLOWLIST,
    CheckStatus,
    _GitBatchObjectReader,
    _git_show_bytes,
    _iter_layer2_markdown_docs,
    _iter_markdown_docs,
    check_antigravity_tool_allowlist,
    check_cursor_leakage,
    check_fork_pollution,
    check_model_and_overlay_purity,
    check_pstack_base_parity,
    main,
    run_purity_checks,
)


def _render_synthetic_setup_skill(
    *,
    preset1_body: str | None = None,
    preset2_body: str | None = None,
) -> str:
    p1 = (
        preset1_body
        if preset1_body is not None
        else setup_runtime.render_models_markdown("universal")
    )
    p2 = (
        preset2_body
        if preset2_body is not None
        else setup_runtime.render_models_markdown("cascaded")
    )
    return (
        "# Setup agystack\n\n"
        "### 5. Write the model rule\n\n"
        "**Preset 1: Universal Tiers (Default):**\n\n"
        f"```\n{p1.rstrip()}\n```\n\n"
        "**Preset 2: Gemini 4 Effort-Balanced (Neon / Carbon / Hydrogen):**\n\n"
        f"```\n{p2.rstrip()}\n```\n"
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
    _git(path, "config", "core.autocrlf", "false")


def _commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    _git(repo, "add", *files.keys())
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _build_synthetic_repo(
    root: Path, *, include_setup_runtime: bool = True
) -> tuple[Path, str, str]:
    """Create a minimal valid git repo with 24 principle files and base hashes."""
    repo = root / "synth-agystack"
    _init_repo(repo)

    pstack_sha = "aa9d1dfec8a1e0a24e6cd71fb4f85d8ce66e75cb"
    ported_sha = "4d5593ed7f5d978ab643800443aad3d8c131d289"

    base_files: dict[str, str] = {
        "agystack-models.md": setup_runtime.render_models_markdown("universal"),
        "skills/poteto-mode/SKILL.md": "# Poteto mode\nClean base.\n",
        "skills/poteto-mode/references/antigravity-tools.md": (
            "| `AskQuestion` | `ask_question` tool for interactive questions |\n"
        ),
        "skills/poteto-mode/scripts/watch-pr/cli.ts": "export const v = 1;\n",
        "skills/agystack/SKILL.md": "# agystack\nClean adapter.\n",
        "skills/setup-agystack/SKILL.md": _render_synthetic_setup_skill(),
        "rules/AGENTS.md": "# Rules\nClean.\n",
        "agents/poteto-agent.md": "# Agent\nClean.\n",
    }
    if include_setup_runtime:
        setup_runtime_rel = "skills/setup-agystack/scripts/setup_runtime.py"
        base_files[setup_runtime_rel] = (REPO_ROOT / setup_runtime_rel).read_text(
            encoding="utf-8"
        )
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
    assert len(report["checks"]) == 5
    by_name = {c["name"]: c for c in report["checks"]}
    assert by_name["pstack_base_parity"]["status"] == "pass"
    assert by_name["fork_pollution_guard"]["status"] == "pass"
    assert by_name["cursor_token_leakage"]["status"] == "pass"
    assert by_name["antigravity_tool_allowlist"]["status"] == "pass"
    assert "23 Layer-2 markdown files" in by_name["antigravity_tool_allowlist"]["summary"]
    assert by_name["model_and_overlay_purity"]["status"] == "pass"
    assert "23 Layer-2 markdown files" in by_name["model_and_overlay_purity"]["summary"]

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
        target.write_text(original + " ", encoding="utf-8", newline="\n")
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
        assert by_name["model_and_overlay_purity"]["status"] == "pass"

        # Inject Cursor token leakage in an adapter skill -> Check 3 fails.
        leaked = repo / "skills" / "agystack" / "SKILL.md"
        leaked.write_text("Load `.cursor/rules/pstack-models.mdc`.\n", encoding="utf-8", newline="\n")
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
            "drifted upstream\n", encoding="utf-8", newline="\n"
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
    target.write_text(approved_content + "\nsneaky merge edit\n", encoding="utf-8", newline="\n")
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
        encoding="utf-8", newline="\n",
    )
    (repo / "agents" / "poteto-agent.md").write_text(
        "---\n"
        "name: poteto-agent\n"
        "tools: [view_file, replace_file_content, create_trigger, delete_trigger]\n"
        "---\n"
        "Use `create_trigger` and `delete_trigger`.\n",
        encoding="utf-8", newline="\n",
    )
    (repo / "skills" / "why").mkdir(parents=True, exist_ok=True)
    (repo / "skills" / "why" / "SKILL.md").write_text(
        'Frozen Layer-1 file with TimerCondition: "never" and `schedule`.\n',
        encoding="utf-8", newline="\n",
    )

    clean_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert clean_res.status == CheckStatus.PASS, clean_res.violations

    # Reject phantom schedule(DurationSeconds: 300), TimerCondition, backticked `schedule`, `edit_file`,
    # bare `read_file`, and unknown tools in agents/poteto-agent.md frontmatter.
    (repo / "rules" / "AGENTS.md").write_text(
        'Arm schedule(DurationSeconds: 300, TimerCondition: "never").\n',
        encoding="utf-8", newline="\n",
    )
    (repo / "skills" / "agystack" / "SKILL.md").write_text(
        "Pair `/goal` with `schedule` and CronExpression.\n"
        "Call `edit_file` and `read_file` directly.\n",
        encoding="utf-8", newline="\n",
    )
    (repo / "agents" / "poteto-agent.md").write_text(
        "---\n"
        "name: poteto-agent\n"
        "tools: [view_file, phantom_tool]\n"
        "---\n"
        "Body.\n",
        encoding="utf-8", newline="\n",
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
    (repo / "rules" / "AGENTS.md").write_text('TimerCondition: "never"\n', encoding="utf-8", newline="\n")
    (repo / "skills" / "agystack" / "SKILL.md").write_text("CronExpression\n", encoding="utf-8", newline="\n")
    (repo / "agents" / "poteto-agent.md").write_text(
        "---\n"
        "name: poteto-agent\n"
        "tools:\n"
        "  - view_file\n"
        "  - bogus_agent_tool\n"
        "---\n"
        "Body.\n",
        encoding="utf-8", newline="\n",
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
    (repo / "agents" / "empty-fm.md").write_text("---\n---\nBody.\n", encoding="utf-8", newline="\n")
    (repo / "agents" / "nested-ok.md").write_text(
        "---\n"
        "name: nested-ok\n"
        "description: |\n"
        "  example:\n"
        "  tools: [view_file]\n"
        "tools: [view_file]\n"
        "---\n"
        "Body.\n",
        encoding="utf-8", newline="\n",
    )
    ok_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert ok_res.status == CheckStatus.PASS, ok_res.violations

    # (a) Unclosed YAML frontmatter must fail Check 4.
    (repo / "agents" / "unclosed.md").write_text(
        "---\nname: unclosed\ntools: [view_file]\n",
        encoding="utf-8", newline="\n",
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
        encoding="utf-8", newline="\n",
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
        encoding="utf-8", newline="\n",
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
        encoding="utf-8", newline="\n",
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
        encoding="utf-8", newline="\n",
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
        encoding="utf-8", newline="\n",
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
        encoding="utf-8", newline="\n",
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
        encoding="utf-8", newline="\n",
    )
    fail_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert fail_res.status == CheckStatus.FAIL
    joined = "\n".join(fail_res.violations)
    for lineno in range(1, 6):
        assert f"docs/guide/07-overnight.md:{lineno}" in joined

    # Legitimate single-clause browser_sandbox/references doc and the real repo still pass.
    guide.write_text(
        "Stage files in `browser_sandbox/references/mock.png` for `read_file` inspection.\n",
        encoding="utf-8", newline="\n",
    )
    pass_res = check_antigravity_tool_allowlist(repo_root=repo)
    assert pass_res.status == CheckStatus.PASS, pass_res.violations
    repo_res = check_antigravity_tool_allowlist(repo_root=REPO_ROOT)
    assert repo_res.status == CheckStatus.PASS, repo_res.violations


def test_check_model_and_overlay_purity_catches_drifted_and_missing_models_config(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)
    assert check_model_and_overlay_purity(repo_root=repo).status == CheckStatus.PASS

    models_path = repo / "agystack-models.md"
    original = models_path.read_text(encoding="utf-8")

    models_path.write_text(
        original.replace("swarm workers: flash", "swarm workers: pro"),
        encoding="utf-8", newline="\n",
    )
    drift_res = check_model_and_overlay_purity(repo_root=repo)
    assert drift_res.status == CheckStatus.FAIL
    drift_joined = "\n".join(drift_res.violations)
    assert "agystack-models.md" in drift_joined
    assert "swarm workers" in drift_joined
    assert "python3 skills/setup-agystack/scripts/setup_runtime.py --preset universal" in drift_joined

    models_path.write_text(
        original.replace("swarm workers: flash", "swarm workers: gemini-99-bogus"),
        encoding="utf-8", newline="\n",
    )
    invalid_res = check_model_and_overlay_purity(repo_root=repo)
    assert invalid_res.status == CheckStatus.FAIL
    invalid_joined = "\n".join(invalid_res.violations)
    assert "gemini-99-bogus" in invalid_joined
    assert "python3 skills/setup-agystack/scripts/setup_runtime.py --preset universal" in invalid_joined

    models_path.unlink()
    missing_res = check_model_and_overlay_purity(repo_root=repo)
    assert missing_res.status == CheckStatus.FAIL
    missing_joined = "\n".join(missing_res.violations)
    assert "agystack-models.md" in missing_joined
    assert "python3 skills/setup-agystack/scripts/setup_runtime.py --preset universal" in missing_joined


def test_check_model_and_overlay_purity_catches_drifted_setup_presets(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)
    setup_skill = repo / "skills" / "setup-agystack" / "SKILL.md"

    drifted_p2 = setup_runtime.render_models_markdown("cascaded").replace(
        "swarm workers: gemini-helium-medium",
        "swarm workers: gemini-4-neon-high",
    )
    setup_skill.write_text(
        _render_synthetic_setup_skill(preset2_body=drifted_p2),
        encoding="utf-8", newline="\n",
    )
    p2_res = check_model_and_overlay_purity(repo_root=repo)
    assert p2_res.status == CheckStatus.FAIL
    p2_joined = "\n".join(p2_res.violations)
    assert "Preset 2" in p2_joined
    assert "swarm workers" in p2_joined
    assert "--preset cascaded" in p2_joined

    drifted_p1 = setup_runtime.render_models_markdown("universal").replace(
        "how explorer: flash",
        "how explorer: pro",
    )
    setup_skill.write_text(
        _render_synthetic_setup_skill(preset1_body=drifted_p1),
        encoding="utf-8", newline="\n",
    )
    p1_res = check_model_and_overlay_purity(repo_root=repo)
    assert p1_res.status == CheckStatus.FAIL
    p1_joined = "\n".join(p1_res.violations)
    assert "Preset 1" in p1_joined
    assert "how explorer" in p1_joined
    assert "--preset universal" in p1_joined

    setup_skill.write_text("# Setup agystack\nNo presets.\n", encoding="utf-8", newline="\n")
    missing_res = check_model_and_overlay_purity(repo_root=repo)
    assert missing_res.status == CheckStatus.FAIL
    assert "missing Preset 1" in "\n".join(missing_res.violations)
    assert "missing Preset 2" in "\n".join(missing_res.violations)


def test_check_model_and_overlay_purity_catches_overlay_leaks_and_stale_model_prose(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)
    (repo / "docs" / "guide").mkdir(parents=True, exist_ok=True)
    (repo / "skills" / "interrogate").mkdir(parents=True, exist_ok=True)
    (repo / "skills" / "interrogate" / "SKILL.md").write_text(
        "Frozen Layer-1 skill translating Gemini 4 effort-suffixed entries to `pro`, `inherit`, `flash`.\n",
        encoding="utf-8", newline="\n",
    )

    (repo / "rules" / "AGENTS.md").write_text(
        "Keep GEMINI.md aligned with Rule 1 and Rule 3.\n"
        'Write Preset 2 operator overlays and respawn a lone pro worker on Model: "inherit".\n',
        encoding="utf-8", newline="\n",
    )
    (repo / "docs" / "guide" / "01-setup.md").write_text(
        "Set a role to `auto` and agystack omits the subagent `model` field.\n"
        "Also omits the subagent model field here.\n",
        encoding="utf-8", newline="\n",
    )
    (repo / "skills" / "agystack" / "SKILL.md").write_text(
        "Panel translating Gemini 4 effort-suffixed entries to `pro`, `inherit`, `flash`.\n",
        encoding="utf-8", newline="\n",
    )

    res = check_model_and_overlay_purity(repo_root=repo)
    assert res.status == CheckStatus.FAIL
    joined = "\n".join(res.violations)
    assert "rules/AGENTS.md:1" in joined
    assert "rules/AGENTS.md:2" in joined
    assert "~/.gemini/skills/<handle>-mode/SKILL.md" in joined
    assert "N-1" in joined
    assert "docs/guide/01-setup.md:1" in joined
    assert "docs/guide/01-setup.md:2" in joined
    assert 'Model: "inherit"' in joined
    assert "setup_runtime.normalize_model_for_surface" in joined
    assert "skills/agystack/SKILL.md:1" in joined
    assert "setup_runtime.py --resolve-models" in joined
    assert '["pro", "pro", "flash"]' in joined
    assert "skills/interrogate/SKILL.md" not in joined


def test_check_model_and_overlay_purity_target_ref_reads_committed_blobs_and_rejects_bad_ref(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path, include_setup_runtime=False)
    setup_runtime_rel = "skills/setup-agystack/scripts/setup_runtime.py"
    _commit_files(
        repo,
        {setup_runtime_rel: (REPO_ROOT / setup_runtime_rel).read_text(encoding="utf-8")},
        "test: include setup_runtime.py in target_ref fixture",
    )
    clean_sha = _git(repo, "rev-parse", "HEAD")

    for bad_ref in (
        "nonexistent-ref",
        "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
        f"{clean_sha}^{{tree}}",
    ):
        bad_ref_res = check_model_and_overlay_purity(repo_root=repo, target_ref=bad_ref)
        assert bad_ref_res.status == CheckStatus.FAIL
        assert bad_ref_res.violations
        assert bad_ref in bad_ref_res.violations[0]

    (repo / "agystack-models.md").write_text("swarm workers: pro\n", encoding="utf-8", newline="\n")
    (repo / "docs" / "guide").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "guide" / "01-setup.md").write_text(
        "agystack omits the subagent `model` field.\n", encoding="utf-8", newline="\n"
    )
    assert check_model_and_overlay_purity(repo_root=repo).status == CheckStatus.FAIL
    assert (
        check_model_and_overlay_purity(repo_root=repo, target_ref=clean_sha).status
        == CheckStatus.PASS
    )

    bad_sha = _commit_files(
        repo,
        {
            "agystack-models.md": "swarm workers: pro\n",
            "docs/guide/01-setup.md": "agystack omits the subagent `model` field.\n",
        },
        "test: commit Check 5 violations",
    )
    _commit_files(
        repo,
        {
            "agystack-models.md": setup_runtime.render_models_markdown("universal"),
            "docs/guide/01-setup.md": "Normalized via setup_runtime.py.\n",
        },
        "test: restore clean Check 5 state",
    )

    assert check_model_and_overlay_purity(repo_root=repo).status == CheckStatus.PASS
    bad_ref_check = check_model_and_overlay_purity(repo_root=repo, target_ref=bad_sha)
    assert bad_ref_check.status == CheckStatus.FAIL
    bad_joined = "\n".join(bad_ref_check.violations)
    assert "agystack-models.md" in bad_joined
    assert "docs/guide/01-setup.md:1" in bad_joined
    assert _run_purity("--repo", str(repo), "--target-ref", bad_sha, "--json").returncode != 0


def test_check_model_and_overlay_purity_target_ref_loads_committed_setup_runtime(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path, include_setup_runtime=False)
    setup_runtime_rel = "skills/setup-agystack/scripts/setup_runtime.py"
    clean_setup_runtime = (REPO_ROOT / setup_runtime_rel).read_text(encoding="utf-8")
    _commit_files(
        repo,
        {setup_runtime_rel: clean_setup_runtime},
        "test: commit setup_runtime.py matching agystack-models.md",
    )

    dirty_setup_runtime = clean_setup_runtime.replace(
        '"swarm workers": ["flash"],',
        '"swarm workers": ["pro"],',
        1,
    )
    assert dirty_setup_runtime != clean_setup_runtime
    (repo / setup_runtime_rel).write_text(dirty_setup_runtime, encoding="utf-8", newline="\n")

    # Working tree (target_ref=None) must fail against dirty setup_runtime.py.
    wt_res = check_model_and_overlay_purity(repo_root=repo)
    assert wt_res.status == CheckStatus.FAIL
    assert "swarm workers" in "\n".join(wt_res.violations)

    # Committed target_ref="HEAD" must load committed setup_runtime.py and pass.
    head_res = check_model_and_overlay_purity(repo_root=repo, target_ref="HEAD")
    assert head_res.status == CheckStatus.PASS, head_res.violations
    cli_proc = _run_purity("--repo", str(repo), "--target-ref", "HEAD", "--json")
    assert cli_proc.returncode == 0, f"{cli_proc.stdout}\n{cli_proc.stderr}"


def test_check_model_and_overlay_purity_target_ref_fails_when_setup_runtime_missing_in_ref(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path, include_setup_runtime=False)
    setup_runtime_rel = "skills/setup-agystack/scripts/setup_runtime.py"
    clean_setup_runtime = (REPO_ROOT / setup_runtime_rel).read_text(encoding="utf-8")

    # Case 1: setup_runtime.py is absent from HEAD even if an uncommitted copy exists in working tree.
    uncommitted_path = repo / setup_runtime_rel
    uncommitted_path.parent.mkdir(parents=True, exist_ok=True)
    uncommitted_path.write_text(clean_setup_runtime, encoding="utf-8", newline="\n")

    absent_res = check_model_and_overlay_purity(repo_root=repo, target_ref="HEAD")
    assert absent_res.status == CheckStatus.FAIL
    assert "Missing skills/setup-agystack/scripts/setup_runtime.py" in "\n".join(
        absent_res.violations
    )
    assert _run_purity("--repo", str(repo), "--target-ref", "HEAD", "--json").returncode != 0

    # Case 2: setup_runtime.py was committed and then deleted from HEAD while working tree still has it.
    _commit_files(
        repo,
        {setup_runtime_rel: clean_setup_runtime},
        "test: commit setup_runtime.py",
    )
    _git(repo, "rm", setup_runtime_rel)
    _git(repo, "commit", "-m", "test: remove setup_runtime.py from HEAD")
    uncommitted_path.parent.mkdir(parents=True, exist_ok=True)
    uncommitted_path.write_text(clean_setup_runtime, encoding="utf-8", newline="\n")

    deleted_res = check_model_and_overlay_purity(repo_root=repo, target_ref="HEAD")
    assert deleted_res.status == CheckStatus.FAIL
    assert "Missing skills/setup-agystack/scripts/setup_runtime.py" in "\n".join(
        deleted_res.violations
    )


def test_check_antigravity_tool_allowlist_splits_comma_clauses_for_read_file(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)
    guide = repo / "docs" / "guide" / "07-overnight.md"
    guide.parent.mkdir(parents=True, exist_ok=True)
    guide.write_text(
        "Call read_file on secrets.env, not browser_sandbox/references.\n",
        encoding="utf-8", newline="\n",
    )
    res = check_antigravity_tool_allowlist(repo_root=repo)
    assert res.status == CheckStatus.FAIL
    assert any("docs/guide/07-overnight.md:1" in v for v in res.violations)


def test_root_readme_scanned_by_check_4_and_check_5(tmp_path: Path) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)
    clean_readme = (
        "# agystack\n\n"
        "Use `create_trigger` and `delete_trigger` for `/schedule` wakeups.\n"
        "Writes `agystack-models.md` mapping each role.\n"
    )
    _commit_files(repo, {"README.md": clean_readme}, "docs: add clean README")
    assert check_antigravity_tool_allowlist(repo_root=repo).status == CheckStatus.PASS
    assert check_model_and_overlay_purity(repo_root=repo).status == CheckStatus.PASS
    assert (
        check_antigravity_tool_allowlist(repo_root=repo, target_ref="HEAD").status
        == CheckStatus.PASS
    )
    assert (
        check_model_and_overlay_purity(repo_root=repo, target_ref="HEAD").status
        == CheckStatus.PASS
    )

    bad_readme = (
        "# agystack\n\n"
        "Use `schedule` for `/loop` wakeups.\n"
        "Keep GEMINI.md aligned with Rule 1 and Rule 3.\n"
    )
    (repo / "README.md").write_text(bad_readme, encoding="utf-8", newline="\n")

    wt_c4 = check_antigravity_tool_allowlist(repo_root=repo)
    assert wt_c4.status == CheckStatus.FAIL
    assert any("README.md:3" in v for v in wt_c4.violations)

    wt_c5 = check_model_and_overlay_purity(repo_root=repo)
    assert wt_c5.status == CheckStatus.FAIL
    assert any("README.md:4" in v for v in wt_c5.violations)

    bad_sha = _commit_files(repo, {"README.md": bad_readme}, "docs: inject README violations")
    _commit_files(repo, {"README.md": clean_readme}, "docs: restore clean README")

    ref_c4 = check_antigravity_tool_allowlist(repo_root=repo, target_ref=bad_sha)
    assert ref_c4.status == CheckStatus.FAIL
    assert any("README.md:3" in v for v in ref_c4.violations)

    ref_c5 = check_model_and_overlay_purity(repo_root=repo, target_ref=bad_sha)
    assert ref_c5.status == CheckStatus.FAIL
    assert any("README.md:4" in v for v in ref_c5.violations)


def test_working_tree_check_5_fails_closed_when_setup_runtime_deleted_and_ignores_cached_sys_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types

    repo, _, _ = _build_synthetic_repo(tmp_path)
    sr_path = repo / "skills" / "setup-agystack" / "scripts" / "setup_runtime.py"
    clean_sr = sr_path.read_text(encoding="utf-8")

    # Even if sys.modules["setup_runtime"] points to sr_path, in-process edits are never masked.
    stale_mod = types.ModuleType("setup_runtime")
    stale_mod.__file__ = str(sr_path.resolve())
    stale_mod.parse_model_config = setup_runtime.parse_model_config
    stale_mod.MODEL_PRESETS = setup_runtime.MODEL_PRESETS
    stale_mod.KNOWN_MODEL_ROLES = setup_runtime.KNOWN_MODEL_ROLES
    monkeypatch.setitem(sys.modules, "setup_runtime", stale_mod)

    assert check_model_and_overlay_purity(repo_root=repo).status == CheckStatus.PASS

    sr_path.write_text(
        clean_sr.replace('"swarm workers": ["flash"],', '"swarm workers": ["pro"],', 1),
        encoding="utf-8", newline="\n",
    )
    edited_res = check_model_and_overlay_purity(repo_root=repo)
    assert edited_res.status == CheckStatus.FAIL
    assert "swarm workers" in "\n".join(edited_res.violations)

    # Deleting setup_runtime.py from repo_root must fail closed in working-tree Check 5 too.
    sr_path.unlink()
    missing_res = check_model_and_overlay_purity(repo_root=repo)
    assert missing_res.status == CheckStatus.FAIL
    assert "setup_runtime.py" in "\n".join(missing_res.violations)
    assert _run_purity("--repo", str(repo), "--json").returncode != 0


def test_target_ref_check_5_loads_partner_engine_from_target_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path, include_setup_runtime=False)
    sr_rel = "skills/setup-agystack/scripts/setup_runtime.py"
    pe_rel = "skills/cloud-swarm/scripts/worker/partner_engine.py"
    exec_rel = "skills/cloud-swarm/scripts/worker/execution.py"
    custom_alias = "custom-partner-alias"

    sr_custom = (REPO_ROOT / sr_rel).read_text(encoding="utf-8").replace(
        '"swarm workers": ["flash"],',
        f'"swarm workers": ["{custom_alias}"],',
        1,
    )
    assert sr_custom != (REPO_ROOT / sr_rel).read_text(encoding="utf-8")

    pe_orig = (REPO_ROOT / pe_rel).read_text(encoding="utf-8")
    pe_custom = pe_orig.replace(
        'PARTNER_MODEL_ALIASES = {',
        f'PARTNER_MODEL_ALIASES = {{\n    "{custom_alias}": "claude-3-5-sonnet-v2@20241022",',
        1,
    )
    assert pe_custom != pe_orig

    exec_orig = (REPO_ROOT / exec_rel).read_text(encoding="utf-8")
    models_custom = (repo / "agystack-models.md").read_text(encoding="utf-8").replace(
        "swarm workers: flash",
        f"swarm workers: {custom_alias}",
        1,
    )
    setup_skill_custom = _render_synthetic_setup_skill(preset1_body=models_custom)

    # Commit setup_runtime.py, execution.py, agystack-models.md, and setup-agystack/SKILL.md WITHOUT partner_engine.py.
    _commit_files(
        repo,
        {
            sr_rel: sr_custom,
            exec_rel: exec_orig,
            "agystack-models.md": models_custom,
            "skills/setup-agystack/SKILL.md": setup_skill_custom,
        },
        "test: commit custom alias without partner_engine.py",
    )

    # Dirty partner_engine.py in working tree / CWD must make working tree pass, but --target-ref HEAD must fail.
    dirty_pe = repo / pe_rel
    dirty_pe.parent.mkdir(parents=True, exist_ok=True)
    dirty_pe.write_text(pe_custom, encoding="utf-8", newline="\n")

    monkeypatch.chdir(repo)
    assert check_model_and_overlay_purity(repo_root=repo).status == CheckStatus.PASS
    ref_missing_pe = check_model_and_overlay_purity(repo_root=repo, target_ref="HEAD")
    assert ref_missing_pe.status == CheckStatus.FAIL
    assert custom_alias in "\n".join(ref_missing_pe.violations)
    assert _run_purity("--repo", str(repo), "--target-ref", "HEAD", "--json", cwd=repo).returncode != 0

    # Commit partner_engine.py with the custom alias at HEAD -> --target-ref HEAD passes even if dirty CWD lacks the alias.
    _commit_files(
        repo,
        {pe_rel: pe_custom},
        "test: commit custom alias in partner_engine.py",
    )
    dirty_pe.write_text(pe_orig, encoding="utf-8", newline="\n")

    assert check_model_and_overlay_purity(repo_root=repo).status == CheckStatus.FAIL
    ref_with_pe = check_model_and_overlay_purity(repo_root=repo, target_ref="HEAD")
    assert ref_with_pe.status == CheckStatus.PASS, ref_with_pe.violations
    cli_ok = _run_purity("--repo", str(repo), "--target-ref", "HEAD", "--json", cwd=repo)
    assert cli_ok.returncode == 0, f"{cli_ok.stdout}\n{cli_ok.stderr}"


def test_fail_on_skip_rejects_unresolvable_base_ref_and_shallow_while_head_passes(
    tmp_path: Path,
) -> None:
    bad_base = "0000000000000000000000000000000000000000"

    skip_ok = _run_purity("--base-ref", bad_base, "--json")
    assert skip_ok.returncode == 0, skip_ok.stdout + skip_ok.stderr
    skip_ok_report = json.loads(skip_ok.stdout)
    assert skip_ok_report["ok"] is True
    assert {c["name"]: c["status"] for c in skip_ok_report["checks"]}[
        "fork_pollution_guard"
    ] == "skip"

    skip_fail = _run_purity("--base-ref", bad_base, "--fail-on-skip", "--json")
    assert skip_fail.returncode == 1
    skip_fail_report = json.loads(skip_fail.stdout)
    assert skip_fail_report["ok"] is False
    assert {c["name"]: c["status"] for c in skip_fail_report["checks"]}[
        "fork_pollution_guard"
    ] == "skip"

    head_ok = _run_purity("--target-ref", "HEAD", "--fail-on-skip", "--json")
    assert head_ok.returncode == 0, head_ok.stdout + head_ok.stderr
    head_report = json.loads(head_ok.stdout)
    assert head_report["ok"] is True
    assert all(c["status"] == "pass" for c in head_report["checks"])

    repo, _, _ = _build_synthetic_repo(tmp_path)
    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "--depth", "1", f"file://{repo}", str(shallow)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert _run_purity("--repo", str(shallow), "--json").returncode == 0
    shallow_fail = _run_purity("--repo", str(shallow), "--fail-on-skip", "--json")
    assert shallow_fail.returncode == 1
    assert json.loads(shallow_fail.stdout)["ok"] is False


def test_git_batch_object_reader_missing_blobs_trees_spaces_and_crlf_bytes(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "batch-reader"
    _init_repo(repo)
    _git(repo, "config", "core.autocrlf", "false")

    fixtures: dict[str, bytes] = {
        "crlf.md": b"line1\r\nline2\r\n",
        "empty.md": b"",
        "skills/spaced dir/doc.md": b"spaced\r\ncontent\n",
        "binary.bin": b"\x00\r\n\xff\n",
    }
    for rel, raw in fixtures.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    _git(repo, "add", *fixtures.keys())
    _git(repo, "commit", "-m", "test: commit crlf, empty, spaced, and binary blobs")

    with _GitBatchObjectReader(repo) as reader:
        for rel, expected in fixtures.items():
            actual = reader.read_blob("HEAD", rel)
            assert actual == expected
            assert actual == _git_show_bytes(repo, "HEAD", rel)

        assert reader.read_blob("HEAD", "does/not/exist.md") is None
        assert reader.read_blob("HEAD", "skills/missing dir/file.md") is None
        assert reader.read_blob("nonexistent-ref", "crlf.md") is None
        assert (
            reader.read_blob("0000000000000000000000000000000000000000", "crlf.md")
            is None
        )
        assert reader.read_blob("HEAD", "skills") is None
        assert reader.read_blob("HEAD", "crlf.md") == fixtures["crlf.md"]

    assert reader._proc is None
    with pytest.raises(RuntimeError, match="closed"):
        reader.read_blob("HEAD", "crlf.md")

    non_git = tmp_path / "not-a-git-repo"
    non_git.mkdir()
    with _GitBatchObjectReader(non_git) as non_git_reader:
        assert non_git_reader.read_blob("HEAD", "crlf.md") is None
        assert non_git_reader.read_blob("HEAD", "empty.md") is None


def test_batched_fork_pollution_multi_commit_history_missing_blobs_renames_and_target_ref(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)
    manifest = json.loads(
        (repo / ".agystack-sync" / "manifest.json").read_text(encoding="utf-8")
    )
    ported_sha = manifest["ported_pstack_commits"][0]["sha"]
    poteto_rel = "skills/poteto-mode/SKILL.md"
    new_guide_rel = "skills/poteto-mode/playbooks/new-guide.md"
    unapproved_rel = "skills/poteto-mode/playbooks/unapproved.md"

    approved_v1 = (repo / poteto_rel).read_text(encoding="utf-8") + "\napproved v1\n"
    c1 = _commit_files(
        repo,
        {
            poteto_rel: approved_v1,
            new_guide_rel: "# New guide\nPorted from pstack.\n",
        },
        f"feat(poteto-mode): port batch 1\n\nUpstream-Pstack-Commit: {ported_sha}\n",
    )
    c2 = _commit_files(
        repo,
        {
            poteto_rel: approved_v1 + "unapproved edit\n",
            unapproved_rel: "# Unapproved v1\n",
        },
        "docs(poteto-mode): unapproved edit 1",
    )
    c3 = _commit_files(
        repo,
        {unapproved_rel: "# Unapproved v2\n"},
        "docs(poteto-mode): unapproved edit 2",
    )

    (repo / poteto_rel).write_text(approved_v1, encoding="utf-8", newline="\n")
    _git(repo, "add", poteto_rel)
    _git(repo, "rm", unapproved_rel)
    _git(repo, "commit", "-m", "revert: restore approved poteto-mode and drop unapproved file")
    c4 = _git(repo, "rev-parse", "HEAD")

    (repo / poteto_rel).write_text(approved_v1 + "approved v2\n", encoding="utf-8", newline="\n")
    _git(repo, "add", poteto_rel)
    _git(repo, "rm", new_guide_rel)
    _git(
        repo,
        "commit",
        "-m",
        f"feat(poteto-mode): port batch 2\n\nUpstream-Pstack-Commit: {ported_sha}\n",
    )
    c5 = _git(repo, "rev-parse", "HEAD")

    assert check_fork_pollution(repo_root=repo, manifest=manifest, target_ref=c1).status == CheckStatus.PASS

    c2_res = check_fork_pollution(repo_root=repo, manifest=manifest, target_ref=c2)
    assert c2_res.status == CheckStatus.FAIL
    c2_text = "\n".join(c2_res.violations)
    assert f"{poteto_rel}: modified in commit(s) {c2[:12]}" in c2_text
    assert f"{unapproved_rel}: modified in commit(s) {c2[:12]}" in c2_text

    c3_res = check_fork_pollution(repo_root=repo, manifest=manifest, target_ref=c3)
    assert c3_res.status == CheckStatus.FAIL
    c3_text = "\n".join(c3_res.violations)
    assert f"{unapproved_rel}: modified in commit(s) {c2[:12]}, {c3[:12]}" in c3_text

    assert check_fork_pollution(repo_root=repo, manifest=manifest, target_ref=c4).status == CheckStatus.PASS
    assert check_fork_pollution(repo_root=repo, manifest=manifest, target_ref=c5).status == CheckStatus.PASS

    _git(repo, "mv", "skills/statechart/SKILL.md", "skills/statechart/RENAMED.md")
    _git(repo, "commit", "-m", "refactor: unapproved rename")
    c6 = _git(repo, "rev-parse", "HEAD")

    c6_res = check_fork_pollution(repo_root=repo, manifest=manifest, target_ref=c6)
    assert c6_res.status == CheckStatus.FAIL
    c6_text = "\n".join(c6_res.violations)
    assert f"skills/statechart/RENAMED.md: modified in commit(s) {c6[:12]}" in c6_text

    (repo / poteto_rel).write_text("dirty working tree\n", encoding="utf-8", newline="\n")
    assert check_fork_pollution(repo_root=repo, manifest=manifest).status == CheckStatus.FAIL
    assert check_fork_pollution(repo_root=repo, manifest=manifest, target_ref=c5).status == CheckStatus.PASS


def test_pstack_base_parity_and_markdown_scanners_preserve_crlf_under_target_ref(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)
    _git(repo, "config", "core.autocrlf", "false")

    principle_rel = "skills/principle-prove-it-works/SKILL.md"
    crlf_principle = (
        b"---\r\n"
        b"name: principle-prove-it-works\r\n"
        b"description: test crlf\r\n"
        b"---\r\n"
        b"Principle CRLF body\r\n"
    )
    lf_principle = crlf_principle.replace(b"\r\n", b"\n")
    assert hashlib.sha256(crlf_principle).hexdigest() != hashlib.sha256(lf_principle).hexdigest()

    hashes_path = repo / ".agystack-sync" / "pstack_base_hashes.json"
    hashes_doc = json.loads(hashes_path.read_text(encoding="utf-8"))
    hashes_doc["files"][principle_rel] = hashlib.sha256(crlf_principle).hexdigest()

    (repo / principle_rel).write_bytes(crlf_principle)
    hashes_path.write_text(json.dumps(hashes_doc, indent=2) + "\n", encoding="utf-8", newline="\n")
    (repo / "README.md").write_bytes(b"# agystack\r\n\r\nClean CRLF readme.\r\n")
    (repo / "rules" / "AGENTS.md").write_bytes(b"# Rules\r\nClean CRLF rules.\r\n")
    _git(repo, "add", principle_rel, ".agystack-sync/pstack_base_hashes.json", "README.md", "rules/AGENTS.md")
    manifest = json.loads(
        (repo / ".agystack-sync" / "manifest.json").read_text(encoding="utf-8")
    )
    ported_sha = manifest["ported_pstack_commits"][0]["sha"]
    _git(
        repo,
        "commit",
        "-m",
        f"test: commit crlf base and docs\n\nUpstream-Pstack-Commit: {ported_sha}\n",
    )
    crlf_sha = _git(repo, "rev-parse", "HEAD")

    wt_report = run_purity_checks(repo_root=repo, fail_on_skip=True)
    ref_report = run_purity_checks(repo_root=repo, target_ref=crlf_sha, fail_on_skip=True)
    assert wt_report.ok is True, wt_report.to_dict()
    assert ref_report.to_dict() == wt_report.to_dict()
    ref_md = dict(_iter_markdown_docs(repo, crlf_sha))
    wt_md_raw = {
        rel: (repo / rel).read_bytes().decode("utf-8")
        for rel, _ in _iter_markdown_docs(repo, None)
    }
    assert ref_md == wt_md_raw
    assert "\r\n" in ref_md["rules/AGENTS.md"]

    ref_l2 = dict(_iter_layer2_markdown_docs(repo, crlf_sha))
    wt_l2_raw = {
        rel: (repo / rel).read_bytes().decode("utf-8")
        for rel, _ in _iter_layer2_markdown_docs(repo, None)
    }
    assert ref_l2 == wt_l2_raw
    assert "\r\n" in ref_l2["README.md"]

    (repo / principle_rel).write_bytes(lf_principle)
    (repo / "rules" / "AGENTS.md").write_bytes(
        b"# Rules\r\nUse StrReplace, `schedule`, and GEMINI.md.\r\n"
    )
    _git(repo, "add", principle_rel, "rules/AGENTS.md")
    _git(repo, "commit", "-m", "test: mutate crlf to lf and inject line-2 violations")
    bad_sha = _git(repo, "rev-parse", "HEAD")

    expected_sha = hashlib.sha256(crlf_principle).hexdigest()
    actual_sha = hashlib.sha256(lf_principle).hexdigest()

    base_res = check_pstack_base_parity(
        repo_root=repo,
        manifest=manifest,
        hashes_path=hashes_path,
        target_ref=bad_sha,
    )
    assert base_res.status == CheckStatus.FAIL
    assert base_res.violations == [
        f"Hash mismatch for {principle_rel}: "
        f"actual={actual_sha[:12]} expected={expected_sha[:12]}"
    ]

    cursor_res = check_cursor_leakage(repo_root=repo, target_ref=bad_sha)
    assert cursor_res.status == CheckStatus.FAIL
    assert cursor_res.violations == [
        "rules/AGENTS.md:2: banned token 'StrReplace'"
    ]

    tool_res = check_antigravity_tool_allowlist(repo_root=repo, target_ref=bad_sha)
    assert tool_res.status == CheckStatus.FAIL
    assert tool_res.violations == [
        "rules/AGENTS.md:2: disallowed phantom_schedule_backtick ('`schedule`')"
    ]

    overlay_res = check_model_and_overlay_purity(repo_root=repo, target_ref=bad_sha)
    assert overlay_res.status == CheckStatus.FAIL
    assert overlay_res.violations == [
        "rules/AGENTS.md:2: personal Layer-3 overlay leakage ('GEMINI.md'); "
        "keep personal operator overlays in Layer-3 ~/.gemini/skills/<handle>-mode/SKILL.md "
        "or agystack-models.md and use N-1 / partial-result dropout rules in Layer 2"
    ]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX non-UTF-8 byte paths are unsupported on Windows",
)
def test_non_utf8_git_path_fails_closed_across_fork_and_markdown_checks(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)
    manifest = json.loads(
        (repo / ".agystack-sync" / "manifest.json").read_text(encoding="utf-8")
    )
    expected_display_path = "skills/poteto-mode/bad_\\xff_file.md"
    expected_rule_display_path = "rules/bad_\\xff_rule.md"
    payload = b"Use StrReplace\nSee .cursor/rules\n"
    rule_payload = b"Use `schedule` and GEMINI.md\n"
    raw_file = os.fsencode(repo / "skills" / "poteto-mode") + b"/bad_\xff_file.md"
    raw_rule_file = os.fsencode(repo / "rules") + b"/bad_\xff_rule.md"

    try:
        with open(raw_file, "wb") as fh:
            fh.write(payload)
        with open(raw_rule_file, "wb") as fh:
            fh.write(rule_payload)
        on_disk = True
    except OSError:
        on_disk = False

    if on_disk:
        wt_fork = check_fork_pollution(repo_root=repo, manifest=manifest)
        assert wt_fork.status == CheckStatus.FAIL
        assert wt_fork.violations == [
            f"{expected_display_path}: uncommitted modification on pstack-origin skill"
        ]
        wt_cursor = check_cursor_leakage(repo_root=repo)
        assert wt_cursor.status == CheckStatus.FAIL
        assert wt_cursor.violations == [
            f"{expected_display_path}:1: banned token 'StrReplace'",
            f"{expected_display_path}:2: banned token '.cursor/rules'",
        ]

        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "test: add unapproved non-utf8 skill and rule files")
        bad_sha = _git(repo, "rev-parse", "HEAD")

        wt_cli = _run_purity("--repo", str(repo), "--fail-on-skip", "--json")
        assert wt_cli.returncode == 1
        wt_payload = json.loads(wt_cli.stdout)
        assert wt_payload["ok"] is False
    else:
        blob_sha = subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
            input=payload,
            capture_output=True,
            check=True,
        ).stdout.decode("ascii").strip()
        rule_blob_sha = subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
            input=rule_payload,
            capture_output=True,
            check=True,
        ).stdout.decode("ascii").strip()
        subprocess.run(
            ["git", "-C", str(repo), "update-index", "--index-info"],
            input=(
                f"100644 blob {blob_sha}\t".encode("ascii")
                + b"skills/poteto-mode/bad_\xff_file.md\n"
                + f"100644 blob {rule_blob_sha}\t".encode("ascii")
                + b"rules/bad_\xff_rule.md\n"
            ),
            capture_output=True,
            check=True,
        )
        tree_sha = _git(repo, "write-tree")
        parent_sha = _git(repo, "rev-parse", "HEAD")
        bad_sha = _git(
            repo,
            "commit-tree",
            tree_sha,
            "-p",
            parent_sha,
            "-m",
            "test: add unapproved non-utf8 skill and rule files",
        )

    ref_fork = check_fork_pollution(
        repo_root=repo, manifest=manifest, target_ref=bad_sha
    )
    assert ref_fork.status == CheckStatus.FAIL
    assert ref_fork.violations == [
        f"{expected_display_path}: modified in commit(s) {bad_sha[:12]} "
        "without matching Upstream-Pstack-Commit trailer"
    ]

    ref_cursor = check_cursor_leakage(repo_root=repo, target_ref=bad_sha)
    assert ref_cursor.status == CheckStatus.FAIL
    assert ref_cursor.violations == [
        f"{expected_display_path}:1: banned token 'StrReplace'",
        f"{expected_display_path}:2: banned token '.cursor/rules'",
    ]

    ref_tool = check_antigravity_tool_allowlist(repo_root=repo, target_ref=bad_sha)
    assert ref_tool.status == CheckStatus.FAIL
    assert ref_tool.violations == [
        f"{expected_rule_display_path}:1: disallowed phantom_schedule_backtick ('`schedule`')"
    ]

    ref_overlay = check_model_and_overlay_purity(repo_root=repo, target_ref=bad_sha)
    assert ref_overlay.status == CheckStatus.FAIL
    assert ref_overlay.violations == [
        f"{expected_rule_display_path}:1: personal Layer-3 overlay leakage ('GEMINI.md'); "
        "keep personal operator overlays in Layer-3 ~/.gemini/skills/<handle>-mode/SKILL.md "
        "or agystack-models.md and use N-1 / partial-result dropout rules in Layer 2"
    ]

    ref_cli = _run_purity(
        "--repo", str(repo), "--target-ref", bad_sha, "--fail-on-skip", "--json"
    )
    assert ref_cli.returncode == 1
    ref_payload = json.loads(ref_cli.stdout)
    assert ref_payload["ok"] is False
    checks_by_name = {c["name"]: c for c in ref_payload["checks"]}
    assert checks_by_name["fork_pollution_guard"]["status"] == "fail"
    assert checks_by_name["cursor_token_leakage"]["status"] == "fail"
    assert checks_by_name["antigravity_tool_allowlist"]["status"] == "fail"
    assert checks_by_name["model_and_overlay_purity"]["status"] == "fail"


def test_unreadable_blobs_fail_closed_in_fork_and_target_ref_scans(
    tmp_path: Path,
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)
    manifest = json.loads(
        (repo / ".agystack-sync" / "manifest.json").read_text(encoding="utf-8")
    )
    base_sha = manifest["agystack_sha"]
    skill_rel = "skills/poteto-mode/SKILL.md"
    (repo / skill_rel).write_text("unapproved change\n", encoding="utf-8", newline="\n")
    _git(repo, "add", skill_rel)
    _git(repo, "commit", "-m", "test: unapproved edit for unreadable blob guard")
    changed_sha = _git(repo, "rev-parse", "HEAD")

    class _NullMarkdownReader(_GitBatchObjectReader):
        def read_blob(self, ref: str, rel_posix: str) -> bytes | None:
            if rel_posix.endswith(".md"):
                return None
            return super().read_blob(ref, rel_posix)

    with _NullMarkdownReader(repo) as reader:
        fork_res = check_fork_pollution(
            repo_root=repo,
            manifest=manifest,
            target_ref=changed_sha,
            object_reader=reader,
        )
        assert fork_res.status == CheckStatus.FAIL
        assert fork_res.violations == [
            f"{skill_rel}: reported changed between {base_sha[:12]} and "
            f"{changed_sha[:12]} but blob unreadable at both base and target",
            f"skills/statechart/SKILL.md: reported changed between {base_sha[:12]} and "
            f"{changed_sha[:12]} but blob unreadable at both base and target",
        ]

        cursor_res = check_cursor_leakage(
            repo_root=repo, target_ref=changed_sha, object_reader=reader
        )
        assert cursor_res.status == CheckStatus.FAIL
        assert len(cursor_res.violations) == 1
        assert cursor_res.violations[0].startswith(
            f"Unable to read markdown blob {changed_sha}:"
        )

        tool_res = check_antigravity_tool_allowlist(
            repo_root=repo, target_ref=changed_sha, object_reader=reader
        )
        assert tool_res.status == CheckStatus.FAIL
        assert len(tool_res.violations) == 1
        assert tool_res.violations[0].startswith(
            f"Unable to read markdown blob {changed_sha}:"
        )

        overlay_res = check_model_and_overlay_purity(
            repo_root=repo, target_ref=changed_sha, object_reader=reader
        )
        assert overlay_res.status == CheckStatus.FAIL
        assert len(overlay_res.violations) == 1
        assert overlay_res.violations[0].startswith(
            f"Unable to read markdown blob {changed_sha}:"
        )


def test_commit_control_chars_and_git_trace_do_not_bypass_or_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, _ = _build_synthetic_repo(tmp_path)
    manifest = json.loads(
        (repo / ".agystack-sync" / "manifest.json").read_text(encoding="utf-8")
    )
    ported_sha = manifest["ported_pstack_commits"][0]["sha"]
    skill_rel = "skills/poteto-mode/SKILL.md"

    (repo / skill_rel).write_text("unapproved body with ctrl msg\n", encoding="utf-8", newline="\n")
    _git(repo, "add", skill_rel)
    _git(
        repo,
        "commit",
        "-m",
        "test: unapproved\x1efake-record\x1fpayload\x1f",
    )
    unapproved_sha = _git(repo, "rev-parse", "HEAD")

    (repo / skill_rel).write_text("later approved-looking edit\n", encoding="utf-8", newline="\n")
    _git(repo, "add", skill_rel)
    _git(
        repo,
        "commit",
        "-m",
        f"test: approved after unapproved\n\nUpstream-Pstack-Commit: {ported_sha}\n",
    )
    final_sha = _git(repo, "rev-parse", "HEAD")

    fork_res = check_fork_pollution(
        repo_root=repo, manifest=manifest, target_ref=final_sha
    )
    assert fork_res.status == CheckStatus.FAIL
    assert fork_res.violations == [
        f"{skill_rel}: modified in commit(s) {unapproved_sha[:12]}, {final_sha[:12]} "
        "without matching Upstream-Pstack-Commit trailer"
    ]

    monkeypatch.setenv("GIT_TRACE", "1")
    with _GitBatchObjectReader(repo) as reader:
        for _ in range(100):
            blob = reader.read_blob(final_sha, skill_rel)
            assert blob == b"later approved-looking edit\n"


def test_check_upstream_purity_evicts_foreign_sibling_and_win_compat_modules() -> None:
    saved_modules = dict(sys.modules)
    saved_path = list(sys.path)
    fake_common = types.ModuleType("_git_sync_common")
    fake_common.__file__ = "/tmp/foreign/_git_sync_common.py"
    fake_objects = types.ModuleType("_purity_git_objects")
    fake_objects.__file__ = "/tmp/foreign/_purity_git_objects.py"
    fake_win_compat = types.ModuleType("tools.guardrails.win_compat")
    fake_win_compat.__file__ = "/tmp/foreign/tools/guardrails/win_compat.py"
    try:
        sys.modules["_git_sync_common"] = fake_common
        sys.modules["_purity_git_objects"] = fake_objects
        sys.modules["tools.guardrails.win_compat"] = fake_win_compat
        spec = importlib.util.spec_from_file_location("check_upstream_purity_foreign_test", SCRIPT_PATH)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)

        loaded_common = sys.modules.get("_git_sync_common")
        loaded_objects = sys.modules.get("_purity_git_objects")
        loaded_win_compat = sys.modules.get("tools.guardrails.win_compat")
        assert loaded_common is not None and loaded_common is not fake_common
        assert loaded_objects is not None and loaded_objects is not fake_objects
        assert loaded_win_compat is not None and loaded_win_compat is not fake_win_compat
        assert Path(loaded_common.__file__).resolve() == (REPO_ROOT / "scripts" / "_git_sync_common.py").resolve()
        assert Path(loaded_objects.__file__).resolve() == (
            REPO_ROOT / "scripts" / "_purity_git_objects.py"
        ).resolve()
        assert Path(loaded_win_compat.__file__).resolve() == (
            REPO_ROOT / "tools" / "guardrails" / "win_compat.py"
        ).resolve()
    finally:
        sys.modules.clear()
        sys.modules.update(saved_modules)
        sys.path[:] = saved_path


def test_hooks_prefix_exempt_from_fork_pollution_guard() -> None:
    from _purity_git_objects import EXEMPT_SKILL_PREFIXES, is_exempt_skill_path

    assert "skills/poteto-mode/scripts/hooks/" in EXEMPT_SKILL_PREFIXES
    assert is_exempt_skill_path("skills/poteto-mode/scripts/hooks/pre_tool_delegation.py") is True
    assert is_exempt_skill_path("skills/poteto-mode/SKILL.md") is False


def test_ag1_ag3_ag4_structural_guards_catch_past_mistakes() -> None:
    from _purity_model_overlay import (
        _check_antigravity_paths_source,
        _check_hardcoded_sibling_modules_source,
        _check_raw_urlopen_source,
    )

    past_ag1 = 'if ".gemini/antigravity/brain" in clean_path or ".antigravity/brain" in clean_path:\n    pass\n'
    ag1_hits = _check_antigravity_paths_source(
        "skills/poteto-mode/scripts/hooks/pre_tool_delegation.py", past_ag1
    )
    assert len(ag1_hits) == 1
    assert "jetski" in ag1_hits[0] and "antigravity_paths" in ag1_hits[0]
    assert _check_antigravity_paths_source(
        "tools/guardrails/antigravity_paths.py", past_ag1
    ) == []
    assert _check_antigravity_paths_source(
        "skills/x/a.py", "from tools.guardrails.antigravity_paths import is_brain_store_path\n# .gemini/antigravity\n"
    ) == []

    past_ag3 = '_SIBLING_MODULES = ("_git_sync_common",)\n'
    ag3_hits = _check_hardcoded_sibling_modules_source("scripts/upstream_sync.py", past_ag3)
    assert len(ag3_hits) == 1
    assert "evict_foreign_siblings" in ag3_hits[0]
    assert _check_hardcoded_sibling_modules_source(
        "scripts/upstream_sync.py", "_mb_mod.evict_foreign_siblings(Path(__file__), repo_root=root)\n"
    ) == []

    past_ag4_attr = "import urllib.request\nwith urllib.request.urlopen(req, timeout=30) as resp:\n    pass\n"
    ag4_hits = _check_raw_urlopen_source("tools/guardrails/kms_sign_ci.py", past_ag4_attr)
    assert len(ag4_hits) == 1
    assert "urlopen_no_redirect" in ag4_hits[0]
    past_ag4_from = "from urllib.request import urlopen as uo\nuo(req)\n"
    assert len(_check_raw_urlopen_source("scripts/bad.py", past_ag4_from)) == 1
    assert _check_raw_urlopen_source("tools/guardrails/http_safe.py", past_ag4_attr) == []
    assert _check_raw_urlopen_source(
        "tools/guardrails/kms_sign_ci.py",
        "import urllib.request\nfrom tools.guardrails.http_safe import urlopen_no_redirect\nurlopen_no_redirect(req)\n",
    ) == []


def test_module_bootstrap_evicts_dynamic_siblings_and_foreign_namespace_tools(
    tmp_path: Path,
) -> None:
    from tools.guardrails.module_bootstrap import evict_foreign_siblings

    entry_dir = tmp_path / "scripts"
    entry_dir.mkdir()
    entry = entry_dir / "cli_main.py"
    entry.write_text("", encoding="utf-8", newline="\n")
    (entry_dir / "_dynamic_peer.py").write_text("", encoding="utf-8", newline="\n")
    foreign_peer = types.ModuleType("_dynamic_peer")
    foreign_peer.__file__ = "/tmp/other-checkout/_dynamic_peer.py"
    foreign_ns_tools = types.ModuleType("tools")
    foreign_ns_tools.__path__ = ["/tmp/other-checkout/tools"]
    foreign_sub = types.ModuleType("tools.guardrails.win_compat")
    foreign_sub.__file__ = "/tmp/other-checkout/tools/guardrails/win_compat.py"

    saved_modules = dict(sys.modules)
    saved_path = list(sys.path)
    try:
        sys.modules["_dynamic_peer"] = foreign_peer
        sys.modules["tools"] = foreign_ns_tools
        sys.modules["tools.guardrails.win_compat"] = foreign_sub
        evict_foreign_siblings(entry, repo_root=tmp_path)
        assert "_dynamic_peer" not in sys.modules
        assert "tools" not in sys.modules
        assert "tools.guardrails.win_compat" not in sys.modules
        assert sys.path[0] == str(entry_dir.resolve())
        assert sys.path[1] == str(tmp_path.resolve())
    finally:
        sys.modules.clear()
        sys.modules.update(saved_modules)
        sys.path[:] = saved_path

