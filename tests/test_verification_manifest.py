from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TypeAlias

REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (REPO_ROOT, REPO_ROOT / "scripts"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import verification_manifest  # noqa: E402
from tools.guardrails.win_compat import rmtree_force  # noqa: E402

JsonScalar: TypeAlias = str | int | float | bool | None
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]

VERIFY_MANIFEST = REPO_ROOT / "scripts" / "verification_manifest.py"


def _make_full_fixture(base: Path) -> Path:
    (base / "scripts").mkdir(parents=True, exist_ok=True)
    (base / "skills/setup-agystack/scripts").mkdir(parents=True, exist_ok=True)
    (base / "skills/cloud-swarm/scripts").mkdir(parents=True, exist_ok=True)
    (base / "formal/demo").mkdir(parents=True, exist_ok=True)
    (base / ".agents/skills/verify-agystack/scripts").mkdir(parents=True, exist_ok=True)
    (base / ".agents/skills/verify-agystack-formal").mkdir(parents=True, exist_ok=True)

    (base / "scripts/check_upstream_purity.py").write_text(
        "def run_check() -> int:\n    return 0\n", encoding="utf-8"
    )
    (base / "skills/setup-agystack/scripts/setup_runtime.py").write_text(
        "def run_doctor() -> int:\n    return 0\n", encoding="utf-8"
    )
    (base / "skills/cloud-swarm/scripts/storage_messenger.py").write_text(
        "class StorageMessenger:\n"
        "    def send_steer(self, seq: int) -> int:\n"
        "        val = seq + 1\n"
        "        return val\n",
        encoding="utf-8",
    )

    (base / "Makefile").write_text(
        ".PHONY: test-formal\n"
        "test-formal:\n"
        "\tsh formal/demo/check.sh --allow-open-bugs\n",
        encoding="utf-8",
    )

    (base / "formal/demo/Demo.tla").write_text(
        "---- MODULE Demo ----\nVARIABLE x\nInit == x = 0\nNext == x' = 1\n"
        "Safe == x >= 0\nLive == <>(x = 1)\n====\n",
        encoding="utf-8",
    )
    (base / "formal/demo/Demo.cfg").write_text(
        "SPECIFICATION Spec\nINVARIANTS\n  Safe\nPROPERTIES\n  Live\n",
        encoding="utf-8",
    )
    (base / "formal/demo/Demo-mut-safe.cfg").write_text(
        "SPECIFICATION Spec\nINVARIANTS\n  Safe\n",
        encoding="utf-8",
    )
    (base / "formal/demo/trace_conformance_test.py").write_text(
        "def validate_tla_trace() -> bool:\n    return True\n",
        encoding="utf-8",
    )
    (base / "formal/demo/check.sh").write_text(
        "#!/bin/sh\n"
        "# Demo.cfg Demo-mut-safe.cfg trace_conformance_test.py\n"
        "exit 0\n",
        encoding="utf-8",
    )

    (base / ".agents/skills/verify-agystack/SKILL.md").write_text(
        "---\nname: verify-agystack\ndescription: test\n---\n"
        "Features: `demo-feature`.\n",
        encoding="utf-8",
    )
    (base / ".agents/skills/verify-agystack/scripts/verify_agystack.py").write_text(
        'FEATURES = ("demo-feature",)\n'
        'FEATURE_DRIVERS = {"demo-feature": lambda *a: None}\n',
        encoding="utf-8",
    )
    (base / ".agents/skills/verify-agystack-formal/SKILL.md").write_text(
        "---\nname: verify-agystack-formal\ndescription: formal\n---\n"
        "Models: `demo`.\n",
        encoding="utf-8",
    )

    modules: dict[str, dict[str, JsonValue]] = {}
    for rel in verification_manifest.discover_runtime_modules(base):
        modules[rel] = {
            "sha256": verification_manifest.sha256_lf_file(base / rel),
            "features": ["demo-feature"],
            "formal_models": (
                ["demo"]
                if rel == "skills/cloud-swarm/scripts/storage_messenger.py"
                else []
            ),
        }
    behavioral_doc: dict[str, JsonValue] = {
        "schema_version": 1,
        "skill_path": ".agents/skills/verify-agystack",
        "features": {"demo-feature": {"description": "Synthetic feature"}},
        "modules": modules,
    }
    (base / ".agents/skills/verify-agystack/coverage-manifest.json").write_text(
        json.dumps(behavioral_doc, indent=2) + "\n", encoding="utf-8"
    )

    sym_src, sym_err = verification_manifest.extract_python_symbol_source(
        (base / "skills/cloud-swarm/scripts/storage_messenger.py").read_text(
            encoding="utf-8"
        ),
        "StorageMessenger.send_steer",
    )
    assert sym_err is None and sym_src is not None
    formal_doc: dict[str, JsonValue] = {
        "schema_version": 1,
        "skill_path": ".agents/skills/verify-agystack-formal",
        "models": {
            "demo": {
                "spec": "formal/demo/Demo.tla",
                "base_cfgs": ["formal/demo/Demo.cfg"],
                "check_script": "formal/demo/check.sh",
                "trace_validator": "formal/demo/trace_conformance_test.py",
                "source_modules": ["skills/cloud-swarm/scripts/storage_messenger.py"],
                "modeled_symbols": [
                    {
                        "file": "skills/cloud-swarm/scripts/storage_messenger.py",
                        "symbol": "StorageMessenger.send_steer",
                        "sha256": verification_manifest.sha256_lf_text(sym_src),
                    }
                ],
                "safety_invariants": ["Safe"],
                "liveness_properties": ["Live"],
                "mutation_cfgs": {"Safe": "formal/demo/Demo-mut-safe.cfg"},
                "behavioral_features": ["demo-feature"],
            }
        },
    }
    (base / "formal/traceability.json").write_text(
        json.dumps(formal_doc, indent=2) + "\n", encoding="utf-8"
    )
    return base


def _make_two_feature_fixture(base: Path) -> Path:
    tree = _make_full_fixture(base)
    verify_py = tree / ".agents/skills/verify-agystack/scripts/verify_agystack.py"
    verify_py.write_text(
        'FEATURES = ("demo-feature", "other-feature")\n'
        'FEATURE_DRIVERS = {"demo-feature": None, "other-feature": None}\n',
        encoding="utf-8",
    )
    b_path = tree / ".agents/skills/verify-agystack/coverage-manifest.json"
    b_doc = json.loads(b_path.read_text(encoding="utf-8"))
    b_doc["features"]["other-feature"] = {"description": "Second feature"}
    b_doc["modules"]["skills/setup-agystack/scripts/setup_runtime.py"]["features"] = [
        "other-feature"
    ]
    b_path.write_text(json.dumps(b_doc, indent=2) + "\n", encoding="utf-8")
    return tree


def _run_manifest(
    root: Path, mode: str, *extra: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(VERIFY_MANIFEST), "--root", str(root), mode, *extra],
        capture_output=True,
        text=True,
        check=False,
    )


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _ensure_git_head(root: Path) -> str:
    if not (root / ".git").exists():
        assert _git(root, "init", "-b", "main").returncode == 0
        assert _git(root, "config", "user.email", "dev@example.test").returncode == 0
        assert _git(root, "config", "user.name", "Fixture").returncode == 0
    status = _git(root, "status", "--porcelain")
    assert status.returncode == 0
    if status.stdout.strip() or _git(root, "rev-parse", "--verify", "HEAD").returncode != 0:
        assert _git(root, "add", "-A").returncode == 0
        committed = _git(root, "-c", "commit.gpgsign=false", "commit", "-m", "fixture")
        assert committed.returncode == 0, committed.stderr
    head = _git(root, "rev-parse", "HEAD")
    assert head.returncode == 0
    return head.stdout.strip()


def _write_proof(
    root: Path,
    sha: str,
    status: str = "PASS",
    *,
    feature: str = "demo-feature",
    run_id: str = "run-1",
    network_attempts: JsonValue = 0,
    verdict: dict[str, JsonValue] | None = None,
    manifest_bootstrap: JsonValue | None = False,
    clean_worktree: JsonValue | None = True,
    name: str | None = None,
) -> Path:
    path = root.parent / (name or f"{root.name}-proof.json")
    resolved_verdict: dict[str, JsonValue] = (
        verdict
        if verdict is not None
        else {"passed": 5, "failed": 0, "skipped": 0, "xfail": 0, "xpass": 0}
    )
    payload: dict[str, JsonValue] = {
        "feature": feature,
        "run_id": run_id,
        "head_sha": sha,
        "status": status,
        "network_attempts": network_attempts,
        "verdict": resolved_verdict,
    }
    if manifest_bootstrap is not None:
        payload["manifest_bootstrap"] = manifest_bootstrap
    if clean_worktree is not None:
        payload["clean_worktree"] = clean_worktree
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    return path


def _write_formal_proof(
    root: Path,
    sha: str,
    *,
    model: str = "demo",
    kind: str = "formal-check",
    status: str = "PASS",
    tlc_holds_passed: JsonValue = 1,
    mutation_checks_passed: JsonValue = 1,
    trace_checks_passed: JsonValue = 1,
    clean_worktree: JsonValue | None = True,
    name: str | None = None,
) -> Path:
    path = root.parent / (name or f"{root.name}-{model}-formal-proof.json")
    payload: dict[str, JsonValue] = {
        "kind": kind,
        "model": model,
        "status": status,
        "head_sha": sha,
        "tlc_holds_passed": tlc_holds_passed,
        "mutation_checks_passed": mutation_checks_passed,
        "trace_checks_passed": trace_checks_passed,
    }
    if clean_worktree is not None:
        payload["clean_worktree"] = clean_worktree
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    return path


def test_clean_fixture_passes_check(tmp_path: Path) -> None:
    tree = _make_full_fixture(tmp_path / "clean")
    res = _run_manifest(tree, "--check")
    assert res.returncode == 0, res.stdout + res.stderr
    assert '"status": "PASS"' in res.stdout


def test_behavioral_staleness_uncovered_test_exclusion_and_feature_parity(
    tmp_path: Path,
) -> None:
    tree = _make_full_fixture(tmp_path / "behavioral_stale")
    purity = tree / "scripts/check_upstream_purity.py"
    purity.write_text("def run_check() -> int:\n    return 1\n", encoding="utf-8")

    res_stale = _run_manifest(tree, "--check")
    assert res_stale.returncode == 1
    assert "verify-manifest-stale-module: scripts/check_upstream_purity.py" in res_stale.stderr

    proof = _write_proof(tree, _ensure_git_head(tree))
    res_upd = _run_manifest(tree, "--update", "--proof", str(proof))
    assert res_upd.returncode == 0, res_upd.stdout + res_upd.stderr
    assert _run_manifest(tree, "--check").returncode == 0

    uncovered = tree / "scripts/new_runtime_tool.py"
    uncovered.write_text("VALUE = 1\n", encoding="utf-8")
    res_uncov = _run_manifest(tree, "--check")
    assert res_uncov.returncode == 1
    assert "verify-manifest-uncovered-module: runtime module scripts/new_runtime_tool.py" in res_uncov.stderr
    uncovered.unlink()

    b_path = tree / ".agents/skills/verify-agystack/coverage-manifest.json"
    saved_b = b_path.read_text(encoding="utf-8")
    b_doc = json.loads(saved_b)
    (tree / "scripts/test_helper_ignore.py").write_text("x = 1\n", encoding="utf-8")
    b_doc["modules"]["scripts/test_helper_ignore.py"] = {
        "sha256": verification_manifest.sha256_lf_file(
            tree / "scripts/test_helper_ignore.py"
        ),
        "features": ["demo-feature"],
        "formal_models": [],
    }
    b_path.write_text(json.dumps(b_doc, indent=2) + "\n", encoding="utf-8")
    res_test_mod = _run_manifest(tree, "--check")
    assert res_test_mod.returncode == 1
    assert "must not be mapped as a runtime module" in res_test_mod.stderr
    b_path.write_text(saved_b, encoding="utf-8")
    (tree / "scripts/test_helper_ignore.py").unlink()

    verify_py = tree / ".agents/skills/verify-agystack/scripts/verify_agystack.py"
    saved_v = verify_py.read_text(encoding="utf-8")
    verify_py.write_text(
        'FEATURES = ("demo-feature", "extra-feature")\n'
        'FEATURE_DRIVERS = {"demo-feature": None, "extra-feature": None}\n',
        encoding="utf-8",
    )
    res_parity = _run_manifest(tree, "--check")
    assert res_parity.returncode == 1
    assert "verify-manifest-feature-parity:" in res_parity.stderr
    verify_py.write_text(saved_v, encoding="utf-8")

    b_path.unlink()
    res_missing = _run_manifest(tree, "--check")
    assert res_missing.returncode == 1
    assert "verify-manifest-missing:" in res_missing.stderr
    b_path.write_text(saved_b, encoding="utf-8")
    assert _run_manifest(tree, "--check").returncode == 0


def test_formal_symbol_staleness_gates_and_bidirectional_links(tmp_path: Path) -> None:
    tree = _make_full_fixture(tmp_path / "formal_gates")
    sm = tree / "skills/cloud-swarm/scripts/storage_messenger.py"
    orig_sm = sm.read_text(encoding="utf-8")

    sm.write_text(orig_sm.replace("val = seq + 1", "val = seq + 2"), encoding="utf-8")
    res_stale = _run_manifest(tree, "--check")
    assert res_stale.returncode == 1
    assert "formal-symbol-stale: demo modeled symbol skills/cloud-swarm/scripts/storage_messenger.py::StorageMessenger.send_steer" in res_stale.stderr
    assert "verify-manifest-stale-module: skills/cloud-swarm/scripts/storage_messenger.py" in res_stale.stderr

    head = _ensure_git_head(tree)
    proof = _write_proof(tree, head)
    f_proof = _write_formal_proof(tree, head)
    res_upd = _run_manifest(
        tree, "--update", "--proof", str(proof), "--formal-proof", str(f_proof)
    )
    assert res_upd.returncode == 0, res_upd.stdout + res_upd.stderr
    assert _run_manifest(tree, "--check").returncode == 0

    sm.write_text("class StorageMessenger:\n    def renamed(self):\n        return 1\n", encoding="utf-8")
    res_miss_sym = _run_manifest(tree, "--check")
    assert res_miss_sym.returncode == 1
    assert "formal-symbol-missing: demo skills/cloud-swarm/scripts/storage_messenger.py::StorageMessenger.send_steer" in res_miss_sym.stderr
    sm.write_text(orig_sm.replace("val = seq + 1", "val = seq + 2"), encoding="utf-8")

    mut_cfg = tree / "formal/demo/Demo-mut-safe.cfg"
    saved_mut = mut_cfg.read_text(encoding="utf-8")
    mut_cfg.unlink()
    res_mut = _run_manifest(tree, "--check")
    assert res_mut.returncode == 1
    assert "formal-non-vacuity-missing:" in res_mut.stderr
    mut_cfg.write_text(saved_mut, encoding="utf-8")

    check_sh = tree / "formal/demo/check.sh"
    saved_chk = check_sh.read_text(encoding="utf-8")
    check_sh.write_text("#!/bin/sh\n# Demo.cfg trace_conformance_test.py\nexit 0\n", encoding="utf-8")
    res_unwired_mut = _run_manifest(tree, "--check")
    assert res_unwired_mut.returncode == 1
    assert "formal-non-vacuity-unwired:" in res_unwired_mut.stderr
    check_sh.write_text(saved_chk, encoding="utf-8")

    trace_py = tree / "formal/demo/trace_conformance_test.py"
    saved_tr = trace_py.read_text(encoding="utf-8")
    trace_py.write_text("def noop() -> None:\n    pass\n", encoding="utf-8")
    res_tr = _run_manifest(tree, "--check")
    assert res_tr.returncode == 1
    assert "formal-conformance-missing:" in res_tr.stderr
    trace_py.write_text(saved_tr, encoding="utf-8")

    mk = tree / "Makefile"
    saved_mk = mk.read_text(encoding="utf-8")
    mk.write_text("test-formal:\n\techo ok\n", encoding="utf-8")
    res_mk = _run_manifest(tree, "--check")
    assert res_mk.returncode == 1
    assert "formal-makefile-unwired:" in res_mk.stderr
    mk.write_text(saved_mk, encoding="utf-8")

    f_skill = tree / ".agents/skills/verify-agystack-formal/SKILL.md"
    saved_f_skill = f_skill.read_text(encoding="utf-8")
    f_skill.write_text("---\nname: verify-agystack-formal\ndescription: x\n---\nEmpty.\n", encoding="utf-8")
    assert "formal-skill-parity:" in _run_manifest(tree, "--check").stderr
    f_skill.write_text(saved_f_skill + "\n42 tests passed.\n", encoding="utf-8")
    assert "formal-skill-hardcoded-counts:" in _run_manifest(tree, "--check").stderr
    f_skill.write_text(saved_f_skill, encoding="utf-8")

    extra_dir = tree / "formal/unregistered"
    extra_dir.mkdir(parents=True, exist_ok=True)
    (extra_dir / "Extra.tla").write_text("---- MODULE Extra ----\n====\n", encoding="utf-8")
    assert "formal-traceability-unregistered-model: formal/unregistered" in _run_manifest(tree, "--check").stderr
    rmtree_force(extra_dir)

    b_path = tree / ".agents/skills/verify-agystack/coverage-manifest.json"
    saved_b = b_path.read_text(encoding="utf-8")
    b_doc = json.loads(saved_b)
    b_doc["modules"]["skills/cloud-swarm/scripts/storage_messenger.py"]["formal_models"] = []
    b_path.write_text(json.dumps(b_doc, indent=2) + "\n", encoding="utf-8")
    assert "traceability-bidirectional:" in _run_manifest(tree, "--check").stderr
    b_path.write_text(saved_b, encoding="utf-8")
    assert _run_manifest(tree, "--check").returncode == 0


def test_red_team_forged_proof_stale_sha_wrong_feature_and_bootstrap_rejection(
    tmp_path: Path,
) -> None:
    tree = _make_two_feature_fixture(tmp_path / "red_team")
    sha_before = _ensure_git_head(tree)

    setup_py = tree / "skills/setup-agystack/scripts/setup_runtime.py"
    setup_py.write_text("def run_doctor() -> int:\n    return 2\n", encoding="utf-8")
    sm = tree / "skills/cloud-swarm/scripts/storage_messenger.py"
    sm.write_text(sm.read_text(encoding="utf-8").replace("seq + 1", "seq + 3"), encoding="utf-8")
    sha_after = _ensure_git_head(tree)

    b_path = tree / ".agents/skills/verify-agystack/coverage-manifest.json"
    f_path = tree / "formal/traceability.json"
    saved_b = b_path.read_text(encoding="utf-8")
    saved_f = f_path.read_text(encoding="utf-8")

    # 1. Forged 2-field proof
    forged = tree.parent / "forged-2field.json"
    forged.write_text(json.dumps({"head_sha": sha_after, "status": "PASS"}), encoding="utf-8")
    res_forged = _run_manifest(tree, "--update", "--proof", str(forged))
    assert res_forged.returncode == 1
    assert "manifest_bootstrap" in res_forged.stderr
    assert "run_id" in res_forged.stderr
    assert "verdict" in res_forged.stderr
    assert b_path.read_text(encoding="utf-8") == saved_b

    # 2. Stale head_sha proof
    stale_p = _write_proof(tree, sha_before, feature="other-feature", name="stale-p.json")
    ok_demo_p = _write_proof(tree, sha_after, feature="demo-feature", name="ok-demo.json")
    ok_formal_p = _write_formal_proof(tree, sha_after, name="ok-formal.json")
    res_stale = _run_manifest(
        tree,
        "--update",
        "--proof",
        str(stale_p),
        "--proof",
        str(ok_demo_p),
        "--formal-proof",
        str(ok_formal_p),
    )
    assert res_stale.returncode == 1
    assert "does not match HEAD" in res_stale.stderr
    assert b_path.read_text(encoding="utf-8") == saved_b

    # 3. Wrong feature proof (demo-feature provided, other-feature missing)
    res_wrong_feat = _run_manifest(
        tree,
        "--update",
        "--proof",
        str(ok_demo_p),
        "--formal-proof",
        str(ok_formal_p),
    )
    assert res_wrong_feat.returncode == 1
    assert "other-feature" in res_wrong_feat.stderr
    assert b_path.read_text(encoding="utf-8") == saved_b

    # 4. Missing --formal-proof
    ok_other_p = _write_proof(tree, sha_after, feature="other-feature", name="ok-other.json")
    res_no_formal = _run_manifest(
        tree,
        "--update",
        "--proof",
        str(ok_demo_p),
        "--proof",
        str(ok_other_p),
    )
    assert res_no_formal.returncode == 1
    assert "requires --formal-proof" in res_no_formal.stderr
    assert f_path.read_text(encoding="utf-8") == saved_f

    # 5. Bool counts, bad manifest_bootstrap=true, bad network_attempts
    for label, p_path, err_token in (
        (
            "bootstrap_true",
            _write_proof(tree, sha_after, feature="other-feature", manifest_bootstrap=True, name="mb-true.json"),
            "manifest_bootstrap",
        ),
        (
            "bool_net",
            _write_proof(tree, sha_after, feature="other-feature", network_attempts=False, name="bool-net.json"),
            "network_attempts",
        ),
        (
            "nonzero_net",
            _write_proof(tree, sha_after, feature="other-feature", network_attempts=1, name="nz-net.json"),
            "network_attempts",
        ),
        (
            "bool_passed",
            _write_proof(
                tree,
                sha_after,
                feature="other-feature",
                verdict={"passed": True, "failed": 0, "skipped": 0, "xfail": 0, "xpass": 0},
                name="bool-pass.json",
            ),
            "verdict.passed",
        ),
        (
            "skipped_nonzero",
            _write_proof(
                tree,
                sha_after,
                feature="other-feature",
                verdict={"passed": 5, "failed": 0, "skipped": 1, "xfail": 0, "xpass": 0},
                name="skip-nz.json",
            ),
            "verdict.skipped",
        ),
    ):
        res_bad = _run_manifest(
            tree,
            "--update",
            "--proof",
            str(ok_demo_p),
            "--proof",
            str(p_path),
            "--formal-proof",
            str(ok_formal_p),
        )
        assert res_bad.returncode == 1, f"{label} unexpectedly passed"
        assert err_token in res_bad.stderr, f"{label}: {res_bad.stderr}"
        assert b_path.read_text(encoding="utf-8") == saved_b

    # 6. Bad formal proof bool counts / insufficient holds / mutation
    for label, fp_path, err_token in (
        (
            "formal_bool_holds",
            _write_formal_proof(tree, sha_after, tlc_holds_passed=True, name="fp-bh.json"),
            "tlc_holds_passed",
        ),
        (
            "formal_zero_mut",
            _write_formal_proof(tree, sha_after, mutation_checks_passed=0, name="fp-zm.json"),
            "mutation_checks_passed",
        ),
        (
            "formal_zero_trace",
            _write_formal_proof(tree, sha_after, trace_checks_passed=0, name="fp-zt.json"),
            "trace_checks_passed",
        ),
    ):
        res_bad_f = _run_manifest(
            tree,
            "--update",
            "--proof",
            str(ok_demo_p),
            "--proof",
            str(ok_other_p),
            "--formal-proof",
            str(fp_path),
        )
        assert res_bad_f.returncode == 1, f"{label} unexpectedly passed"
        assert err_token in res_bad_f.stderr
        assert f_path.read_text(encoding="utf-8") == saved_f

    # 7. Dirty worktree refused
    setup_py.write_text("def run_doctor() -> int:\n    return 9\n", encoding="utf-8")
    res_dirty = _run_manifest(
        tree,
        "--update",
        "--proof",
        str(ok_demo_p),
        "--proof",
        str(ok_other_p),
        "--formal-proof",
        str(ok_formal_p),
    )
    assert res_dirty.returncode == 1
    assert "clean worktree" in res_dirty.stderr
    assert _git(tree, "checkout", "--", "skills/setup-agystack/scripts/setup_runtime.py").returncode == 0

    # 8. Valid update succeeds
    res_ok = _run_manifest(
        tree,
        "--update",
        "--proof",
        str(ok_demo_p),
        "--proof",
        str(ok_other_p),
        "--formal-proof",
        str(ok_formal_p),
    )
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert _run_manifest(tree, "--check").returncode == 0


def test_path_aliasing_bool_schema_symlink_refusal_and_atomic_rollback(
    tmp_path: Path,
) -> None:
    tree = _make_full_fixture(tmp_path / "aliasing_and_rollback")
    b_path = tree / ".agents/skills/verify-agystack/coverage-manifest.json"
    f_path = tree / "formal/traceability.json"
    saved_b = b_path.read_text(encoding="utf-8")
    saved_f = f_path.read_text(encoding="utf-8")

    # Bool schema_version rejected
    b_bool = json.loads(saved_b)
    b_bool["schema_version"] = True
    b_path.write_text(json.dumps(b_bool, indent=2) + "\n", encoding="utf-8")
    assert "schema_version must be 1" in _run_manifest(tree, "--check").stderr
    b_path.write_text(saved_b, encoding="utf-8")

    f_bool = json.loads(saved_f)
    f_bool["schema_version"] = True
    f_path.write_text(json.dumps(f_bool, indent=2) + "\n", encoding="utf-8")
    assert "schema_version must be 1" in _run_manifest(tree, "--check").stderr
    f_path.write_text(saved_f, encoding="utf-8")

    # ./ and ../ path aliasing rejected
    for field, bad_val in (
        ("spec", "formal/demo/./Demo.tla"),
        ("trace_validator", "formal/demo/../demo/trace_conformance_test.py"),
        ("base_cfgs", ["formal/demo/./Demo.cfg"]),
    ):
        aliased = json.loads(saved_f)
        aliased["models"]["demo"][field] = bad_val
        f_path.write_text(json.dumps(aliased, indent=2) + "\n", encoding="utf-8")
        res_alias = _run_manifest(tree, "--check")
        assert res_alias.returncode == 1
        assert "safe path" in res_alias.stderr
    mut_alias = json.loads(saved_f)
    mut_alias["models"]["demo"]["mutation_cfgs"]["Safe"] = "formal/demo/./Demo-mut-safe.cfg"
    f_path.write_text(json.dumps(mut_alias, indent=2) + "\n", encoding="utf-8")
    assert "safe mutation cfg" in _run_manifest(tree, "--check").stderr
    f_path.write_text(saved_f, encoding="utf-8")

    # Symlink proof rejected
    _ensure_git_head(tree)
    real_proof = _write_proof(tree, _ensure_git_head(tree), name="real-proof.json")
    sym_proof = tree.parent / "sym-proof.json"
    os.symlink(real_proof, sym_proof)
    res_sym = _run_manifest(tree, "--update", "--proof", str(sym_proof))
    assert res_sym.returncode == 1
    assert "not a regular file" in res_sym.stderr

    # Atomic rollback when post-update check fails (e.g., deleted mutation cfg)
    sm = tree / "skills/cloud-swarm/scripts/storage_messenger.py"
    sm.write_text(sm.read_text(encoding="utf-8").replace("seq + 1", "seq + 4"), encoding="utf-8")
    mut_safe = tree / "formal/demo/Demo-mut-safe.cfg"
    saved_mut_safe = mut_safe.read_text(encoding="utf-8")
    mut_safe.unlink()
    head_broken = _ensure_git_head(tree)
    saved_b_broken = b_path.read_text(encoding="utf-8")
    saved_f_broken = f_path.read_text(encoding="utf-8")

    p_broken = _write_proof(tree, head_broken, name="p-broken.json")
    f_broken = _write_formal_proof(tree, head_broken, name="f-broken.json")
    res_rb = _run_manifest(
        tree, "--update", "--proof", str(p_broken), "--formal-proof", str(f_broken)
    )
    assert res_rb.returncode == 1
    assert "rolled back" in res_rb.stderr
    assert b_path.read_text(encoding="utf-8") == saved_b_broken
    assert f_path.read_text(encoding="utf-8") == saved_f_broken

    mut_safe.write_text(saved_mut_safe, encoding="utf-8")
    head_fixed = _ensure_git_head(tree)
    res_final = _run_manifest(
        tree,
        "--update",
        "--proof",
        str(_write_proof(tree, head_fixed, name="p-fixed.json")),
        "--formal-proof",
        str(_write_formal_proof(tree, head_fixed, name="f-fixed.json")),
    )
    assert res_final.returncode == 0, res_final.stdout + res_final.stderr
    assert _run_manifest(tree, "--check").returncode == 0


def test_interrogate_fail_closed_parity_dangling_backlinks_clean_worktree_parent_symlinks_and_rebinding(
    tmp_path: Path,
) -> None:
    tree = _make_full_fixture(tmp_path / "interrogate_hardening")
    verify_py = tree / ".agents/skills/verify-agystack/scripts/verify_agystack.py"
    saved_v = verify_py.read_text(encoding="utf-8")

    # 1. Missing, syntax-broken, empty, and mismatched verify_agystack.py fail closed
    verify_py.unlink()
    res_v_missing = _run_manifest(tree, "--check")
    assert res_v_missing.returncode == 1
    assert "verify-manifest-feature-parity:" in res_v_missing.stderr

    verify_py.write_text("FEATURES = (\n", encoding="utf-8")
    res_v_syntax = _run_manifest(tree, "--check")
    assert res_v_syntax.returncode == 1
    assert "syntax error" in res_v_syntax.stderr

    verify_py.write_text('FEATURES = ("demo-feature",)\n', encoding="utf-8")
    res_v_no_drivers = _run_manifest(tree, "--check")
    assert res_v_no_drivers.returncode == 1
    assert "FEATURE_DRIVERS" in res_v_no_drivers.stderr

    verify_py.write_text(
        'FEATURES = ("demo-feature",)\nFEATURE_DRIVERS = {"other": None}\n',
        encoding="utf-8",
    )
    res_v_mismatch = _run_manifest(tree, "--check")
    assert res_v_mismatch.returncode == 1
    assert "verify-manifest-feature-parity:" in res_v_mismatch.stderr
    verify_py.write_text(saved_v, encoding="utf-8")
    assert _run_manifest(tree, "--check").returncode == 0

    # 2. Dangling formal_models backlink detected even when formal/ and traceability.json are absent
    dangling_tree = _make_full_fixture(tmp_path / "dangling_formal")
    rmtree_force(dangling_tree / "formal")
    res_dangling = _run_manifest(dangling_tree, "--check")
    assert res_dangling.returncode == 1
    assert "traceability-bidirectional:" in res_dangling.stderr
    assert "unknown formal model 'demo'" in res_dangling.stderr

    # 3. clean_worktree missing / False rejected on both --proof and --formal-proof, and parent dir symlink rejected
    sm = tree / "skills/cloud-swarm/scripts/storage_messenger.py"
    orig_sm = sm.read_text(encoding="utf-8")
    sm.write_text(orig_sm.replace("val = seq + 1", "val = seq + 7"), encoding="utf-8")
    head = _ensure_git_head(tree)
    ok_b = _write_proof(tree, head, name="ok-b.json")
    ok_f = _write_formal_proof(tree, head, name="ok-f.json")

    for label, p_path, err_tok in (
        ("b_missing_cw", _write_proof(tree, head, clean_worktree=None, name="b-no-cw.json"), "clean_worktree"),
        ("b_false_cw", _write_proof(tree, head, clean_worktree=False, name="b-false-cw.json"), "clean_worktree"),
        ("b_int_cw", _write_proof(tree, head, clean_worktree=1, name="b-int-cw.json"), "clean_worktree"),
    ):
        res_cw = _run_manifest(tree, "--update", "--proof", str(p_path), "--formal-proof", str(ok_f))
        assert res_cw.returncode == 1, f"{label} unexpectedly passed"
        assert err_tok in res_cw.stderr

    for label, fp_path, err_tok in (
        ("f_missing_cw", _write_formal_proof(tree, head, clean_worktree=None, name="f-no-cw.json"), "clean_worktree"),
        ("f_false_cw", _write_formal_proof(tree, head, clean_worktree=False, name="f-false-cw.json"), "clean_worktree"),
    ):
        res_fcw = _run_manifest(tree, "--update", "--proof", str(ok_b), "--formal-proof", str(fp_path))
        assert res_fcw.returncode == 1, f"{label} unexpectedly passed"
        assert err_tok in res_fcw.stderr

    real_dir = tmp_path / "real_proof_dir"
    real_dir.mkdir()
    real_b_inside = real_dir / "proof.json"
    real_f_inside = real_dir / "formal.json"
    shutil.copy2(ok_b, real_b_inside)
    shutil.copy2(ok_f, real_f_inside)
    sym_dir = tmp_path / "sym_proof_dir"
    os.symlink(real_dir, sym_dir)

    res_parent_sym_b = _run_manifest(
        tree, "--update", "--proof", str(sym_dir / "proof.json"), "--formal-proof", str(ok_f)
    )
    assert res_parent_sym_b.returncode == 1
    assert "not a regular file" in res_parent_sym_b.stderr

    res_parent_sym_f = _run_manifest(
        tree, "--update", "--proof", str(ok_b), "--formal-proof", str(sym_dir / "formal.json")
    )
    assert res_parent_sym_f.returncode == 1
    assert "not a regular file" in res_parent_sym_f.stderr

    # 4. Post-class and post-def symbol rebindings detected
    sm_monkey = orig_sm.replace("val = seq + 1", "val = seq + 7") + "\nStorageMessenger.send_steer = lambda self, s: 99\n"
    sm.write_text(sm_monkey, encoding="utf-8")
    res_rebind = _run_manifest(tree, "--check")
    assert res_rebind.returncode == 1
    assert "rebound or deleted" in res_rebind.stderr

    src_fn, err_fn = verification_manifest.extract_python_symbol_source(
        "def fn():\n    return 1\n\nfn = lambda: 2\n",
        "fn",
    )
    assert src_fn is None and err_fn is not None and "rebound" in err_fn

    src_setattr, err_setattr = verification_manifest.extract_python_symbol_source(
        "class C:\n    def m(self):\n        return 1\n\nsetattr(C, 'm', lambda self: 2)\n",
        "C.m",
    )
    assert src_setattr is None and err_setattr is not None and "setattr" in err_setattr

