from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECK_STATECHARTS = REPO_ROOT / "formal" / "lib" / "check_statecharts.py"
TLC_SH = REPO_ROOT / "formal" / "lib" / "tlc.sh"


def _verified_jar() -> str:
    proc = subprocess.run(
        ["sh", str(TLC_SH), "--print-jar"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_statechart_fixture(root: Path, *, max_x: int = 2, slug: str = "toy") -> Path:
    model_dir = root / "formal" / slug
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "Toy.tla").write_text(
        "---- MODULE Toy ----\n"
        "EXTENDS Integers\n"
        "CONSTANT MaxX\n"
        "VARIABLE x\n"
        "Init == x = 0\n"
        "Step == x < MaxX /\\ x' = x + 1\n"
        "Done == x = MaxX /\\ UNCHANGED x\n"
        "Next == Step \\/ Done\n"
        "Spec == Init /\\ [][Next]_x\n"
        "Safe == x \\in 0..MaxX\n"
        "====\n",
        encoding="utf-8",
    )
    (model_dir / "Toy.cfg").write_text(
        f"SPECIFICATION Spec\nCONSTANTS\n  MaxX = {max_x}\nINVARIANTS\n  Safe\n",
        encoding="utf-8",
    )
    (model_dir / "view.mjs").write_text(
        'export const title = "Toy";\n'
        'export const state = (v) => `step ${v.x}`;\n'
        'export const step = (a) => (a === "Step" ? "advance" : "stay");\n',
        encoding="utf-8",
    )
    (root / "formal" / "traceability.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "models": {
                    slug: {
                        "spec": f"formal/{slug}/Toy.tla",
                        "base_cfgs": [f"formal/{slug}/Toy.cfg"],
                        "safety_invariants": ["Safe"],
                        "liveness_properties": [],
                    }
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return model_dir


def _run_gate(root: Path, *args: str, jar: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["TLA2TOOLS"] = jar
    return subprocess.run(
        [sys.executable, str(CHECK_STATECHARTS), "--root", str(root), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_statechart_freshness_write_check_drift_and_missing(tmp_path: Path) -> None:
    jar = _verified_jar()
    tree = tmp_path / "repo"
    model_dir = _make_statechart_fixture(tree)
    statechart_md = model_dir / "statechart.md"

    res_missing = _run_gate(tree, "--check", jar=jar)
    assert res_missing.returncode == 1
    assert "missing formal/toy/statechart.md" in res_missing.stderr

    res_write = _run_gate(tree, "--write", jar=jar)
    assert res_write.returncode == 0, res_write.stdout + res_write.stderr
    assert statechart_md.is_file()
    assert stat.S_IMODE(statechart_md.stat().st_mode) == 0o644
    content = statechart_md.read_text(encoding="utf-8")
    assert "# Verified TLC Model: `toy`" in content
    assert "```mermaid" in content
    assert "## Rules that hold" in content

    res_ok = _run_gate(tree, jar=jar)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr

    statechart_md.write_text(content + "drift\n", encoding="utf-8")
    res_drift = _run_gate(tree, "--check", jar=jar)
    assert res_drift.returncode == 1
    assert "drifted" in res_drift.stderr
    assert "+drift" in res_drift.stderr or "-drift" in res_drift.stderr

    (model_dir / "view.mjs").unlink()
    res_no_view = _run_gate(tree, "--check", jar=jar)
    assert res_no_view.returncode == 1
    assert "view.mjs" in res_no_view.stderr


def test_statechart_freshness_rejects_oversized_chart_over_500_states(tmp_path: Path) -> None:
    jar = _verified_jar()
    tree = tmp_path / "oversized"
    model_dir = _make_statechart_fixture(tree, max_x=505)
    res = _run_gate(tree, "--write", jar=jar)
    assert res.returncode == 1
    assert "chart.mmd" in res.stderr
    assert not (model_dir / "statechart.md").exists()


def test_statechart_chart_cfg_rule_parity_and_base_cfg_validation(tmp_path: Path) -> None:
    jar = _verified_jar()
    tree = tmp_path / "parity"
    model_dir = _make_statechart_fixture(tree, max_x=3)
    chart_cfg = model_dir / "Toy-chart.cfg"
    chart_cfg.write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  MaxX = 1\n",
        encoding="utf-8",
    )

    res_stripped = _run_gate(tree, "--write", jar=jar)
    assert res_stripped.returncode == 1
    assert "omits safety_invariants ['Safe']" in res_stripped.stderr

    chart_cfg.write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  MaxX = 1\nINVARIANTS\n  Safe\n",
        encoding="utf-8",
    )
    (model_dir / "Toy.cfg").unlink()
    res_no_base = _run_gate(tree, "--write", jar=jar)
    assert res_no_base.returncode == 1
    assert "base config 'formal/toy/Toy.cfg'" in res_no_base.stderr


def test_statechart_jar_fail_closed_symlink_slug_and_multi_model_collection(tmp_path: Path) -> None:
    jar = _verified_jar()
    tree = tmp_path / "security"
    _make_statechart_fixture(tree, slug="alpha")
    model_b = tree / "formal" / "beta"
    model_b.mkdir(parents=True, exist_ok=True)
    trace_path = tree / "formal" / "traceability.json"
    trace_doc = json.loads(trace_path.read_text(encoding="utf-8"))
    trace_doc["models"]["../evil"] = {
        "spec": "formal/alpha/Toy.tla",
        "base_cfgs": ["formal/alpha/Toy.cfg"],
        "safety_invariants": ["Safe"],
        "liveness_properties": [],
    }
    trace_doc["models"]["beta"] = {
        "spec": "formal/alpha/Toy.tla",
        "base_cfgs": ["formal/alpha/Toy.cfg"],
        "safety_invariants": ["Safe"],
        "liveness_properties": [],
    }
    trace_path.write_text(json.dumps(trace_doc, indent=2) + "\n", encoding="utf-8")

    res_multi = _run_gate(tree, "--check", jar=jar)
    assert res_multi.returncode == 1
    assert "invalid model slug '../evil'" in res_multi.stderr
    assert "beta: spec must be a regular non-symlink .tla path under formal/beta/" in res_multi.stderr
    assert "alpha: missing formal/alpha/statechart.md" in res_multi.stderr

    bad_jar = tmp_path / "bad.jar"
    bad_jar.write_bytes(b"corrupt")
    res_bad_jar = _run_gate(tree, "--check", jar=str(bad_jar))
    assert res_bad_jar.returncode == 1
    assert "SHA-256 mismatch" in res_bad_jar.stderr

    symlink_jar = tmp_path / "linked-tla.jar"
    symlink_jar.symlink_to(jar)
    res_symlink_jar = _run_gate(tree, "--write", jar=str(symlink_jar))
    assert res_symlink_jar.returncode == 1
    trace_doc["models"].pop("../evil")
    trace_doc["models"].pop("beta")
    trace_path.write_text(json.dumps(trace_doc, indent=2) + "\n", encoding="utf-8")
    res_symlink_clean = _run_gate(tree, "--write", jar=str(symlink_jar))
    assert res_symlink_clean.returncode == 0, res_symlink_clean.stdout + res_symlink_clean.stderr
