"""Behavioral and non-vacuity tests for staged git index pre-commit guardrails."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(REPO_ROOT), str(REPO_ROOT / "scripts"), str(REPO_ROOT / "skills" / "setup-agystack" / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import check_upstream_purity  # noqa: E402
import setup_runtime  # noqa: E402
import verification_manifest  # noqa: E402
from tools.guardrails import (  # noqa: E402
    bootstrap_guardrails,
    policy_exceptions,
    run_pre_commit,
    windows_portability_ast,
)
from tools.guardrails.formal_runner import sync_runners  # noqa: E402
from tools.guardrails.git_index import StagedIndexSnapshot  # noqa: E402

GIT_BIN = shutil.which("git") or "git"
SH_BIN = shutil.which("sh") or "sh"


def _git(
    repo: Path,
    *args: str,
    input_bytes: bytes | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(
        [GIT_BIN, "-C", str(repo), *args],
        input=input_bytes,
        capture_output=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed (rc={proc.returncode}):\n"
            f"{proc.stdout.decode('utf-8', errors='replace')}\n"
            f"{proc.stderr.decode('utf-8', errors='replace')}"
        )
    return proc


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run([GIT_BIN, "init", "-b", "main", str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.name", "Staged Test")
    _git(repo, "config", "user.email", "staged-test@example.com")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "commit.gpgsign", "false")


def _stage_blob(repo: Path, rel_posix: str, payload: bytes, *, mode: str = "100644") -> str:
    oid = _git(repo, "hash-object", "-w", "--stdin", input_bytes=payload).stdout.decode("ascii").strip()
    _git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{oid},{rel_posix}")
    return oid


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _render_setup_skill() -> str:
    p1 = setup_runtime.render_models_markdown("universal").rstrip()
    p2 = setup_runtime.render_models_markdown("cascaded").rstrip()
    return (
        "# Setup agystack\n\n"
        "**Preset 1: Universal Tiers (Default):**\n\n"
        f"```\n{p1}\n```\n\n"
        "**Preset 2: Gemini 4 Effort-Balanced:**\n\n"
        f"```\n{p2}\n```\n"
    )


def _build_full_staged_repo(root: Path) -> Path:
    repo = root / "full-staged-repo"
    _init_git_repo(repo)

    copied_files = (
        "tools/guardrails/__init__.py",
        "tools/guardrails/antigravity_paths.py",
        "tools/guardrails/bootstrap_guardrails.py",
        "tools/guardrails/git_index.py",
        "tools/guardrails/http_safe.py",
        "tools/guardrails/module_bootstrap.py",
        "tools/guardrails/policy_exceptions.py",
        "tools/guardrails/run_pre_commit.py",
        "tools/guardrails/win_compat.py",
        "tools/guardrails/windows_portability_ast.py",
        "tools/guardrails/formal_runner/sync_runners.py",
        "tools/guardrails/formal_runner/tlc.sh",
        "tools/guardrails/formal_runner/check_statecharts.py",
        "formal/lib/tlc.sh",
        "formal/lib/check_statecharts.py",
        "scripts/_git_sync_common.py",
        "scripts/_purity_git_objects.py",
        "scripts/_purity_markdown_checks.py",
        "scripts/_purity_model_overlay.py",
        "scripts/check_upstream_purity.py",
        "scripts/verification_manifest.py",
        "skills/setup-agystack/scripts/setup_runtime.py",
    )
    for rel in copied_files:
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, dst)

    _write_text(repo / "agystack-models.md", setup_runtime.render_models_markdown("universal"))
    _write_text(repo / "skills/setup-agystack/SKILL.md", _render_setup_skill())
    _write_text(repo / "skills/poteto-mode/SKILL.md", "# Poteto Mode\nClean base.\n")
    _write_text(
        repo / "skills/poteto-mode/references/antigravity-tools.md",
        "| `AskQuestion` | `ask_question` tool for interactive questions |\n",
    )
    _write_text(repo / "skills/agystack/SKILL.md", "# agystack\nClean adapter.\n")
    _write_text(repo / "rules/AGENTS.md", "# Rules\nClean.\n")
    _write_text(repo / "agents/poteto-agent.md", "---\nname: poteto-agent\ntools: [view_file]\n---\nBody.\n")
    _write_text(
        repo / "policy/exceptions.json",
        json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": []}, indent=2) + "\n",
    )

    pstack_sha = "aa9d1dfec8a1e0a24e6cd71fb4f85d8ce66e75cb"
    principle_hashes: dict[str, str] = {}
    for idx in range(24):
        slug = "prove-it-works" if idx == 0 else f"p{idx:02d}"
        rel = f"skills/principle-{slug}/SKILL.md"
        content = f"---\nname: principle-{slug}\ndescription: test\n---\nPrinciple {idx}\n"
        _write_text(repo / rel, content)
        principle_hashes[rel] = hashlib.sha256(content.encode("utf-8")).hexdigest()

    _write_text(
        repo / ".agents/skills/verify-agystack/scripts/verify_agystack.py",
        'FEATURES = ("guardrails-core",)\nFEATURE_DRIVERS = {"guardrails-core": lambda *a: None}\n',
    )
    modules_map: dict[str, object] = {}
    for rel in verification_manifest.discover_runtime_modules(repo):
        modules_map[rel] = {
            "sha256": verification_manifest.sha256_lf_file(repo / rel),
            "features": ["guardrails-core"],
            "formal_models": [],
        }
    _write_text(
        repo / ".agents/skills/verify-agystack/coverage-manifest.json",
        json.dumps(
            {
                "schema_version": 1,
                "skill_path": ".agents/skills/verify-agystack",
                "features": {"guardrails-core": {"description": "Guardrails"}},
                "modules": modules_map,
            },
            indent=2,
        )
        + "\n",
    )

    hook_path = repo / ".githooks/pre-commit"
    _write_text(
        hook_path,
        bootstrap_guardrails._render_pre_commit_hook(
            ["tools", "scripts", "skills", ".agents", "formal", "tests"]
        ),
    )
    if os.name != "nt":
        os.chmod(hook_path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: initial clean repo")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.decode("ascii").strip()

    manifest = {
        "schema_version": 1,
        "agystack_upstream": "https://github.com/example/agystack.git",
        "agystack_sha": base_sha,
        "pstack_upstream": "https://github.com/example/plugins.git",
        "pstack_subdir": "pstack",
        "pstack_sha": pstack_sha,
        "cooldown_days": 0,
        "ported_pstack_commits": [],
    }
    hashes_doc = {
        "schema_version": 1,
        "pstack_sha": pstack_sha,
        "pstack_subdir": "pstack",
        "file_count": len(principle_hashes),
        "files": principle_hashes,
    }
    _write_text(repo / ".agystack-sync/manifest.json", json.dumps(manifest, indent=2) + "\n")
    _write_text(repo / ".agystack-sync/pstack_base_hashes.json", json.dumps(hashes_doc, indent=2) + "\n")
    _git(repo, "add", ".agystack-sync/manifest.json", ".agystack-sync/pstack_base_hashes.json")
    _git(repo, "commit", "-m", "chore: add sync metadata")
    return repo


def test_staged_index_snapshot_unborn_head_symlinks_renames_and_cache(tmp_path: Path) -> None:
    repo = tmp_path / "snap-repo"
    _init_git_repo(repo)
    _write_text(repo / "tools/a.py", "X = 1\n")
    _git(repo, "add", "tools/a.py")

    with StagedIndexSnapshot.from_repo(repo) as snap:
        assert snap.has_path("tools/a.py")
        assert snap.changed_paths == frozenset({"tools/a.py"})
        assert snap.all_diff_paths == frozenset({"tools/a.py"})
        assert snap.read_blob("tools/a.py") == b"X = 1\n"
        assert snap.read_blob("tools/a.py") == b"X = 1\n"
        assert snap.iter_paths(prefixes=("tools",), suffixes=(".py",), changed_only=True) == ["tools/a.py"]

    _git(repo, "commit", "-m", "init")
    _write_text(repo / "tools/b.py", "Y = 2\n")
    _git(repo, "add", "tools/b.py")
    _git(repo, "mv", "tools/a.py", "tools/a_moved.py")
    _stage_blob(repo, "tools/sym.py", b"target.py", mode="120000")
    _stage_blob(repo, "tools/symdir", b"realdir", mode="120000")

    with StagedIndexSnapshot.from_repo(repo) as snap2:
        assert snap2.is_staged_symlink("tools/sym.py")
        is_sym_fn = snap2.is_symlink
        assert is_sym_fn("tools/sym.py") is True
        assert is_sym_fn("tools/symdir/nested.py") is True
        assert snap2.is_staged_symlink("tools/symdir/nested.py")
        assert snap2.read_blob("tools/sym.py") is None
        assert snap2.read_blob("tools/symdir/nested.py") is None
        assert "tools/a.py" in snap2.all_diff_paths
        assert "tools/a_moved.py" in snap2.changed_paths
        assert "tools/b.py" in snap2.changed_paths
        assert "tools/a.py" not in snap2.changed_paths


def test_staged_windows_portability_ast_catches_reverted_and_ignores_unstaged(tmp_path: Path) -> None:
    repo = tmp_path / "ast-repo"
    _init_git_repo(repo)
    _write_text(repo / "tools/clean.py", "VALUE = 1\n")
    _git(repo, "add", "tools/clean.py")
    _git(repo, "commit", "-m", "base")

    _write_text(repo / "tools/clean.py", "import os\nos.replace('a', 'b')\n")
    _git(repo, "add", "tools/clean.py")
    _write_text(repo / "tools/clean.py", "VALUE = 1\n")

    rep_fail = windows_portability_ast.scan_staged([repo / "tools"], repo_root=repo)
    assert not rep_fail.ok
    assert any(v.rule == "unguarded_atomic_replace" for v in rep_fail.violations)

    cli_fail = subprocess.run(
        [sys.executable, str(REPO_ROOT / "tools/guardrails/windows_portability_ast.py"), "--repo-root", str(repo), "--staged", "--roots", "tools"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_fail.returncode == 1

    _stage_blob(repo, "tools/clean.py", b"VALUE = 2\n")
    _write_text(repo / "tools/clean.py", "import os\nos.replace('a', 'b')\n")
    rep_clean = windows_portability_ast.scan_staged([repo / "tools"], repo_root=repo)
    assert rep_clean.ok, rep_clean.violations

    _stage_blob(repo, "tools/bad_link.py", b"clean.py", mode="120000")
    rep_sym = windows_portability_ast.scan_staged([repo / "tools"], repo_root=repo)
    assert not rep_sym.ok
    assert any(v.rule == "W000_INVALID_ROOT" and "Refusing staged symlink" in v.message for v in rep_sym.violations)


def test_staged_policy_exceptions_and_sync_runners_non_vacuity(tmp_path: Path) -> None:
    repo = tmp_path / "exc-sync-repo"
    _init_git_repo(repo)
    valid_json = json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": []}) + "\n"
    _write_text(repo / "policy/exceptions.json", valid_json)
    (repo / "tools/guardrails/formal_runner").mkdir(parents=True, exist_ok=True)
    (repo / "formal/lib").mkdir(parents=True, exist_ok=True)
    for fname in ("tlc.sh", "check_statecharts.py"):
        shutil.copy2(REPO_ROOT / "tools/guardrails/formal_runner" / fname, repo / "tools/guardrails/formal_runner" / fname)
        shutil.copy2(REPO_ROOT / "formal/lib" / fname, repo / "formal/lib" / fname)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")

    _write_text(repo / "policy/exceptions.json", "{bad json\n")
    _git(repo, "add", "policy/exceptions.json")
    _write_text(repo / "policy/exceptions.json", valid_json)
    ev_bad = policy_exceptions.evaluate_ledger(Path("policy/exceptions.json"), repo_root=repo, staged=True)
    assert not ev_bad.ok

    _stage_blob(repo, "policy/exceptions.json", b"other.json", mode="120000")
    ev_sym = policy_exceptions.evaluate_ledger(Path("policy/exceptions.json"), repo_root=repo, staged=True)
    assert not ev_sym.ok and any("symlink" in v for v in ev_sym.violations)

    _stage_blob(repo, "policy/exceptions.json", valid_json.encode("utf-8"))
    _write_text(repo / "policy/exceptions.json", "{broken working tree\n")
    assert policy_exceptions.evaluate_ledger(Path("policy/exceptions.json"), repo_root=repo, staged=True).ok

    _write_text(repo / "formal/lib/tlc.sh", "#!/bin/sh\necho drifted\n")
    _git(repo, "add", "formal/lib/tlc.sh")
    shutil.copy2(REPO_ROOT / "formal/lib/tlc.sh", repo / "formal/lib/tlc.sh")
    sr_drift = sync_runners.check_or_sync_runners(
        canonical_root=repo / "tools/guardrails/formal_runner",
        target_root=repo,
        staged=True,
    )
    assert not sr_drift.ok
    assert any(f.name == "tlc.sh" and f.status == "drifted" for f in sr_drift.files)

    _stage_blob(repo, "formal/lib/tlc.sh", b"../tools/guardrails/formal_runner/tlc.sh", mode="120000")
    sr_sym = sync_runners.check_or_sync_runners(
        canonical_root=repo / "tools/guardrails/formal_runner",
        target_root=repo,
        staged=True,
    )
    assert not sr_sym.ok
    assert any(f.name == "tlc.sh" and f.status == "symlink" for f in sr_sym.files)

    assert sync_runners.main(["--target-root", str(repo), "--sync", "--staged"]) == 2


def test_run_pre_commit_and_hook_staged_non_vacuity_and_unstaged_isolation(tmp_path: Path) -> None:
    repo = _build_full_staged_repo(tmp_path)

    rc_clean, payload_clean = run_pre_commit.run_pre_commit(
        repo_root=repo,
        staged=True,
        roots=[repo / name for name in ("tools", "scripts", "skills", ".agents", "formal", "tests")],
        json_output=True,
    )
    assert rc_clean == 0, payload_clean

    hook_ok = subprocess.run([SH_BIN, str(repo / ".githooks/pre-commit")], cwd=repo, capture_output=True, text=True, check=False)
    assert hook_ok.returncode == 0, hook_ok.stdout + hook_ok.stderr

    _write_text(repo / "tools/guardrails/unstaged_bad.py", "import os\nos.replace('x', 'y')\n")
    _write_text(repo / "skills/poteto-mode/SKILL.md", "# Poteto Mode\nUnstaged fork edit.\n")
    hook_unstaged = subprocess.run([SH_BIN, str(repo / ".githooks/pre-commit")], cwd=repo, capture_output=True, text=True, check=False)
    assert hook_unstaged.returncode == 0, hook_unstaged.stdout + hook_unstaged.stderr
    (repo / "tools/guardrails/unstaged_bad.py").unlink()
    _write_text(repo / "skills/poteto-mode/SKILL.md", "# Poteto Mode\nClean base.\n")

    saved_poteto = (repo / "skills/poteto-mode/SKILL.md").read_bytes()
    _write_text(repo / "skills/poteto-mode/SKILL.md", "# Poteto Mode\nStaged fork edit.\n")
    _git(repo, "add", "skills/poteto-mode/SKILL.md")
    _write_text(repo / "skills/poteto-mode/SKILL.md", saved_poteto.decode("utf-8"))
    with StagedIndexSnapshot.from_repo(repo) as snap_fork:
        purity_fork = check_upstream_purity.run_purity_checks(
            repo_root=repo, fail_on_skip=True, staged_index=snap_fork
        )
        assert not purity_fork.ok
        assert any("Staged fork edit" in v for c in purity_fork.checks for v in c.violations)
    rc_fork = subprocess.run([SH_BIN, str(repo / ".githooks/pre-commit")], cwd=repo, capture_output=True, text=True, check=False)
    assert rc_fork.returncode != 0
    _git(repo, "reset", "HEAD", "--", "skills/poteto-mode/SKILL.md")

    _write_text(
        repo / "tools/guardrails/bad_net.py",
        "import urllib.request\ndef fetch(req):\n    return urllib.request.urlopen(req)\n",
    )
    _git(repo, "add", "tools/guardrails/bad_net.py")
    (repo / "tools/guardrails/bad_net.py").unlink()
    with StagedIndexSnapshot.from_repo(repo) as snap_net:
        purity_net = check_upstream_purity.run_purity_checks(
            repo_root=repo, fail_on_skip=True, staged_index=snap_net
        )
        assert not purity_net.ok
        assert any("raw urllib.request.urlopen" in v for c in purity_net.checks for v in c.violations)
    rc_net = subprocess.run([SH_BIN, str(repo / ".githooks/pre-commit")], cwd=repo, capture_output=True, text=True, check=False)
    assert rc_net.returncode != 0
    _git(repo, "reset", "HEAD", "--", "tools/guardrails/bad_net.py")

    saved_purity = (repo / "scripts/check_upstream_purity.py").read_bytes()
    _write_text(
        repo / "scripts/check_upstream_purity.py",
        saved_purity.decode("utf-8") + "\nEXTRA_FLAG = 1\n",
    )
    _git(repo, "add", "scripts/check_upstream_purity.py")
    (repo / "scripts/check_upstream_purity.py").write_bytes(saved_purity)
    rc_manifest = subprocess.run([SH_BIN, str(repo / ".githooks/pre-commit")], cwd=repo, capture_output=True, text=True, check=False)
    assert rc_manifest.returncode != 0
    assert "verify-manifest-stale-module" in rc_manifest.stderr
    _git(repo, "reset", "HEAD", "--", "scripts/check_upstream_purity.py")

    saved_exc = (repo / "policy/exceptions.json").read_bytes()
    _write_text(repo / "policy/exceptions.json", "{invalid\n")
    _git(repo, "add", "policy/exceptions.json")
    (repo / "policy/exceptions.json").write_bytes(saved_exc)
    rc_exc = subprocess.run([SH_BIN, str(repo / ".githooks/pre-commit")], cwd=repo, capture_output=True, text=True, check=False)
    assert rc_exc.returncode != 0
    _git(repo, "reset", "HEAD", "--", "policy/exceptions.json")

    saved_tlc = (repo / "formal/lib/tlc.sh").read_bytes()
    _write_text(repo / "formal/lib/tlc.sh", "#!/bin/sh\necho drifted\n")
    _git(repo, "add", "formal/lib/tlc.sh")
    (repo / "formal/lib/tlc.sh").write_bytes(saved_tlc)
    rc_sync = subprocess.run([SH_BIN, str(repo / ".githooks/pre-commit")], cwd=repo, capture_output=True, text=True, check=False)
    assert rc_sync.returncode != 0
    _git(repo, "reset", "HEAD", "--", "formal/lib/tlc.sh")

    _write_text(repo / "tools/guardrails/bad_ast.py", "import os\nos.replace('a', 'b')\n")
    _git(repo, "add", "tools/guardrails/bad_ast.py")
    (repo / "tools/guardrails/bad_ast.py").unlink()
    rc_ast = subprocess.run([SH_BIN, str(repo / ".githooks/pre-commit")], cwd=repo, capture_output=True, text=True, check=False)
    assert rc_ast.returncode != 0
    _git(repo, "reset", "HEAD", "--", "tools/guardrails/bad_ast.py")

    assert subprocess.run([sys.executable, str(REPO_ROOT / "scripts/verification_manifest.py"), "--root", str(repo), "--update", "--staged"], capture_output=True, check=False).returncode == 2
    assert subprocess.run([sys.executable, str(REPO_ROOT / "scripts/check_upstream_purity.py"), "--repo", str(repo), "--staged", "--target-ref", "HEAD"], capture_output=True, check=False).returncode == 2
