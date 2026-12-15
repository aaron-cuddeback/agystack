from __future__ import annotations

import json
import os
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


def _make_statechart_fixture(root: Path, *, max_x: int = 2) -> Path:
    model_dir = root / "formal" / "toy"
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
                    "toy": {
                        "spec": "formal/toy/Toy.tla",
                        "base_cfgs": ["formal/toy/Toy.cfg"],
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
