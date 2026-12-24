#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

FEATURES: tuple[str, ...] = (
    "purity-gate",
    "upstream-sync-dryrun",
    "runtime-and-model-policy",
    "cloud-swarm-simulation",
    "plugin-packaging",
    "guardrails-core",
)

RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HEAD_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SCRIPTS_DIR_PATH = Path(__file__).resolve().parent
_SCRIPTS_DIR = str(_SCRIPTS_DIR_PATH)
REPO_ROOT = _SCRIPTS_DIR_PATH.parents[3]
_REPO_ROOT_STR = str(REPO_ROOT)
_SIBLING_MODULES = (
    "_verify_drivers_core",
    "_verify_drivers_swarm_pkg",
)
for _mod_name in _SIBLING_MODULES:
    _loaded = sys.modules.get(_mod_name)
    if _loaded is not None:
        _loaded_file = getattr(_loaded, "__file__", None)
        _same_dir = False
        if isinstance(_loaded_file, str) and bool(_loaded_file):
            try:
                _same_dir = Path(_loaded_file).resolve().parent == _SCRIPTS_DIR_PATH
            except (OSError, ValueError):
                _same_dir = False
        if not _same_dir:
            sys.modules.pop(_mod_name, None)
if _SCRIPTS_DIR in sys.path:
    sys.path.remove(_SCRIPTS_DIR)
sys.path.insert(0, _SCRIPTS_DIR)
if _REPO_ROOT_STR in sys.path:
    sys.path.remove(_REPO_ROOT_STR)
sys.path.insert(1, _REPO_ROOT_STR)
_wc_loaded = sys.modules.get("tools.guardrails.win_compat")
if _wc_loaded is not None:
    _wc_file = getattr(_wc_loaded, "__file__", None)
    _wc_same_root = False
    if isinstance(_wc_file, str) and bool(_wc_file):
        try:
            _wc_same_root = Path(_wc_file).resolve().is_relative_to(REPO_ROOT)
        except (OSError, ValueError):
            _wc_same_root = False
    if not _wc_same_root:
        for _mod_name in ("tools.guardrails.win_compat", "tools.guardrails", "tools"):
            sys.modules.pop(_mod_name, None)

from _verify_drivers_core import (
    PY_NET_GUARD_CODE as PY_NET_GUARD_CODE,
    _count_net_attempts,
    _drive_runtime_and_model_policy,
    _drive_upstream_sync_dryrun,
    _ensure_net_guard,
    _guarded_env as _guarded_env,
    _parse_pytest_counts,
    _resolve_pytest_cmd,
    _run,
)
from _verify_drivers_swarm_pkg import (
    _drive_cloud_swarm_simulation,
    _drive_guardrails_core,
    _drive_plugin_packaging,
)
from tools.guardrails.win_compat import (
    atomic_replace as atomic_replace,
    atomic_write_text as _atomic_write_text,
    is_link_or_junction,
    rmtree_force,
)

def _validate_run_id(run_id: str) -> str:
    if not run_id or RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError(
            f"invalid --run-id {run_id!r} (expected 1..64 alphanumeric/._- chars)"
        )
    return run_id


def _scratch_dir_for(run_id: str) -> Path:
    return Path(tempfile.gettempdir()) / f"verify-agystack-{run_id}"


def _default_evidence_dir_for(run_id: str) -> Path:
    return Path(tempfile.gettempdir()) / f"verify-agystack-evidence-{run_id}"


def _reject_symlink(path: Path, label: str) -> None:
    if is_link_or_junction(path):
        raise RuntimeError(f"{label} must not be a symlink or junction: {path}")
    tmp_root = Path(tempfile.gettempdir())
    tmp_resolved = tmp_root.resolve()
    cur = path
    while cur != cur.parent:
        if cur == tmp_root or cur == tmp_resolved:
            break
        if is_link_or_junction(cur):
            raise RuntimeError(
                f"{label} must not traverse a symlink or junction ({cur}): {path}"
            )
        cur = cur.parent


def _resolve_abs_no_symlink(raw_path: str | Path, label: str) -> Path:
    p = Path(raw_path).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    _reject_symlink(p, label)
    resolved = Path(os.path.realpath(p))
    _reject_symlink(resolved, label)
    return resolved



def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(target, json.dumps(payload, indent=2) + "\n")


def _live_head_sha(repo_root: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"cannot resolve git HEAD in {repo_root}: {proc.stderr.strip()}")
    sha = proc.stdout.strip()
    if HEAD_SHA_RE.fullmatch(sha) is None:
        raise RuntimeError(f"unexpected git HEAD SHA {sha!r}")
    return sha


def _live_branch(repo_root: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else "HEAD"



def _validate_proof_dict(
    proof: dict[str, Any],
    *,
    expected_run_id: str,
    expected_feature: str,
    expected_head_sha: str,
) -> None:
    if proof.get("run_id") != expected_run_id:
        raise RuntimeError(
            f"proof schema error: run_id {proof.get('run_id')!r} != {expected_run_id!r}"
        )
    if proof.get("feature") != expected_feature:
        raise RuntimeError(
            f"proof schema error: feature {proof.get('feature')!r} != {expected_feature!r}"
        )
    head_sha = proof.get("head_sha")
    if not isinstance(head_sha, str) or HEAD_SHA_RE.fullmatch(head_sha) is None:
        raise RuntimeError(f"proof schema error: invalid head_sha {head_sha!r}")
    if head_sha != expected_head_sha:
        raise RuntimeError(
            f"proof schema error: head_sha {head_sha!r} != {expected_head_sha!r}"
        )
    if proof.get("status") != "PASS":
        raise RuntimeError(f"proof schema error: status {proof.get('status')!r} != 'PASS'")
    net = proof.get("network_attempts")
    if type(net) is not int or net != 0:
        raise RuntimeError(f"proof schema error: network_attempts {net!r} != 0")
    mb = proof.get("manifest_bootstrap")
    if type(mb) is not bool or mb is not False:
        raise RuntimeError(
            f"proof schema error: manifest_bootstrap must be strict False, got {mb!r}"
        )
    cw = proof.get("clean_worktree")
    if type(cw) is not bool:
        raise RuntimeError(
            f"proof schema error: clean_worktree must be strict bool, got {cw!r}"
        )
    verdict = proof.get("verdict")
    if not isinstance(verdict, dict):
        raise RuntimeError(f"proof schema error: verdict must be dict, got {verdict!r}")
    for key in ("passed", "failed", "skipped", "xfail", "xpass"):
        if type(verdict.get(key)) is not int:
            raise RuntimeError(
                f"proof schema error: verdict.{key} must be strict int, got {verdict.get(key)!r}"
            )
    if (
        verdict["passed"] <= 0
        or verdict["failed"] != 0
        or verdict["skipped"] != 0
        or verdict["xpass"] != 0
        or verdict["xfail"] < 0
    ):
        raise RuntimeError(f"proof schema error: invalid verdict counts {verdict!r}")


def _load_meta(run_id: str) -> tuple[Path, dict[str, Any]]:
    scratch_dir = _scratch_dir_for(run_id)
    _reject_symlink(scratch_dir, "scratch directory")
    meta_file = scratch_dir / "run-meta.json"
    if not scratch_dir.is_dir() or not meta_file.is_file() or is_link_or_junction(meta_file):
        raise RuntimeError(f"missing {meta_file} (run launch --run-id {run_id} first)")
    if os.name != "nt" and sys.platform != "win32":
        mode = stat.S_IMODE(scratch_dir.stat().st_mode)
        if mode != 0o700:
            raise RuntimeError(f"scratch directory mode {oct(mode)} != 0o700: {scratch_dir}")
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise RuntimeError(f"invalid run-meta.json in {meta_file}")
    for key in ("run_id", "repo_root", "head_sha", "branch", "evidence_dir", "started_at"):
        val = meta.get(key)
        if not isinstance(val, str) or not val:
            raise RuntimeError(f"run-meta.json missing {key}")
    if meta["run_id"] != run_id:
        raise RuntimeError("run_id mismatch in run-meta.json")
    if Path(meta["repo_root"]).resolve() != REPO_ROOT.resolve():
        raise RuntimeError(f"repo_root mismatch in run-meta.json: {meta['repo_root']}")
    return scratch_dir, meta


def _drive_purity_gate(
    scratch_sub: Path,
    guard_dir: Path,
    net_log: Path,
) -> tuple[int, dict[str, Any], dict[str, Any], str]:
    env = _guarded_env(guard_dir, net_log)
    script = str(REPO_ROOT / "scripts" / "check_upstream_purity.py")
    lines: list[str] = []
    passed = 0

    clean = _run([sys.executable, script, "--fail-on-skip", "--json"], cwd=REPO_ROOT, env=env)
    lines.append(f"[purity --fail-on-skip] rc={clean.returncode}")
    assert clean.returncode == 0, clean.stdout + clean.stderr
    clean_report = json.loads(clean.stdout)
    assert clean_report["ok"] is True
    statuses = {c["name"]: c["status"] for c in clean_report["checks"]}
    assert all(st == "pass" for st in statuses.values()), statuses
    passed += 1

    bad_base = "0000000000000000000000000000000000000000"
    skip_ok = _run([sys.executable, script, "--base-ref", bad_base, "--json"], cwd=REPO_ROOT, env=env)
    lines.append(f"[purity bad-base default] rc={skip_ok.returncode}")
    assert skip_ok.returncode == 0, skip_ok.stdout + skip_ok.stderr
    skip_ok_report = json.loads(skip_ok.stdout)
    assert skip_ok_report["ok"] is True
    assert {c["name"]: c["status"] for c in skip_ok_report["checks"]}["fork_pollution_guard"] == "skip"
    passed += 1

    skip_fail = _run(
        [sys.executable, script, "--base-ref", bad_base, "--fail-on-skip", "--json"],
        cwd=REPO_ROOT,
        env=env,
    )
    lines.append(f"[purity bad-base --fail-on-skip] rc={skip_fail.returncode}")
    assert skip_fail.returncode == 1, skip_fail.stdout + skip_fail.stderr
    skip_fail_report = json.loads(skip_fail.stdout)
    assert skip_fail_report["ok"] is False
    passed += 1

    hist_fail = _run(
        [sys.executable, script, "--target-ref", "be6e9e5", "--json"],
        cwd=REPO_ROOT,
        env=env,
    )
    lines.append(f"[purity --target-ref be6e9e5] rc={hist_fail.returncode}")
    assert hist_fail.returncode == 1, hist_fail.stdout + hist_fail.stderr
    hist_report = json.loads(hist_fail.stdout)
    assert hist_report["ok"] is False
    passed += 1

    pytest_cmd = _resolve_pytest_cmd()
    pytest_res = _run(
        [*pytest_cmd, "-v", str(REPO_ROOT / "tests" / "test_verification_manifest.py")],
        cwd=REPO_ROOT,
        env=env,
    )
    lines.append(f"[pytest test_verification_manifest.py] rc={pytest_res.returncode}")
    lines.append(pytest_res.stdout.strip())
    assert pytest_res.returncode == 0, pytest_res.stdout + pytest_res.stderr
    p_passed, p_failed, p_skipped, p_xfail, p_xpass = _parse_pytest_counts(pytest_res.stdout)
    assert p_passed > 0 and p_failed == 0 and p_skipped == 0 and p_xfail == 0 and p_xpass == 0, (
        pytest_res.stdout
    )
    passed += p_passed

    user_visible = {
        "purity_clean_checks": statuses,
        "bad_base_without_flag_rc": skip_ok.returncode,
        "bad_base_fail_on_skip_rc": skip_fail.returncode,
        "be6e9e5_target_ref_rc": hist_fail.returncode,
        "manifest_unit_tests_passed": p_passed,
    }
    side_effects = {
        "scratch_dir": str(scratch_sub),
        "checks_executed": 4,
        "be6e9e5_violations_count": sum(
            len(c.get("violations", [])) for c in hist_report.get("checks", [])
        ),
    }
    return passed, user_visible, side_effects, "\n".join(lines) + "\n"



FEATURE_DRIVERS = {
    "purity-gate": _drive_purity_gate,
    "upstream-sync-dryrun": _drive_upstream_sync_dryrun,
    "runtime-and-model-policy": _drive_runtime_and_model_policy,
    "cloud-swarm-simulation": _drive_cloud_swarm_simulation,
    "plugin-packaging": _drive_plugin_packaging,
    "guardrails-core": _drive_guardrails_core,
}

def cmd_launch(args: argparse.Namespace) -> int:
    run_id = _validate_run_id(args.run_id)
    scratch_dir = _scratch_dir_for(run_id)
    _reject_symlink(scratch_dir, "scratch directory")

    raw_evidence = (
        args.evidence_dir if args.evidence_dir else str(_default_evidence_dir_for(run_id))
    )
    evidence_dir = _resolve_abs_no_symlink(raw_evidence, "--evidence-dir")
    scratch_real = Path(os.path.realpath(scratch_dir))
    if evidence_dir == scratch_real or scratch_real in evidence_dir.parents:
        raise RuntimeError(
            f"--evidence-dir ({evidence_dir}) must be outside scratch workspace ({scratch_real})"
        )

    try:
        if os.name == "nt" or sys.platform == "win32":
            os.mkdir(scratch_dir)
        else:
            os.mkdir(scratch_dir, 0o700)
    except FileExistsError as exc:
        raise RuntimeError(
            f"scratch workspace already exists at {scratch_dir}; "
            f"run cleanup --run-id {run_id} first or pick a distinct --run-id"
        ) from exc

    created_scratch = True
    try:
        if os.name != "nt" and sys.platform != "win32":
            os.chmod(scratch_dir, 0o700)
        _ensure_net_guard(scratch_dir)
        evidence_dir.mkdir(parents=True, exist_ok=True)
        _reject_symlink(evidence_dir, "--evidence-dir")
        if not evidence_dir.is_dir():
            raise RuntimeError(f"--evidence-dir is not a directory: {evidence_dir}")
        if os.name != "nt" and sys.platform != "win32":
            os.chmod(evidence_dir, 0o700)

        head_sha = _live_head_sha(REPO_ROOT)
        branch = _live_branch(REPO_ROOT)
        started_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        meta = {
            "run_id": run_id,
            "repo_root": str(REPO_ROOT),
            "head_sha": head_sha,
            "branch": branch,
            "evidence_dir": str(evidence_dir),
            "scratch_dir": str(scratch_dir),
            "started_at": started_at,
        }
        _atomic_write_json(scratch_dir / "run-meta.json", meta)
        created_scratch = False
    finally:
        if created_scratch and scratch_dir.exists():
            rmtree_force(scratch_dir, ignore_errors=True)

    sys.stdout.write(
        f"READY run_id={run_id} scratch={scratch_dir} evidence={evidence_dir}\n"
    )
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    run_id = _validate_run_id(args.run_id)
    scratch_dir, meta = _load_meta(run_id)
    live_head = _live_head_sha(REPO_ROOT)
    if meta["head_sha"] != live_head:
        raise RuntimeError(
            f"doctor error: git HEAD moved since launch ({meta['head_sha']} != {live_head}); re-run launch"
        )

    shallow_res = _run(["git", "-C", str(REPO_ROOT), "rev-parse", "--is-shallow-repository"], cwd=REPO_ROOT)
    if shallow_res.returncode == 0 and shallow_res.stdout.strip() == "true":
        raise RuntimeError(
            "doctor error: shallow git clone breaks history checks; unshallow repository first"
        )

    evidence_dir = _resolve_abs_no_symlink(meta["evidence_dir"], "evidence_dir")
    if not evidence_dir.is_dir():
        raise RuntimeError(f"doctor error: evidence_dir missing at {evidence_dir}")

    for tool in ("git", "bun", "zip", "unzip"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"doctor error: required binary {tool!r} missing from PATH")
    _resolve_pytest_cmd()

    for rel in (
        "scripts/check_upstream_purity.py",
        "scripts/upstream_sync.py",
        "scripts/package-plugin.sh",
        "skills/setup-agystack/scripts/setup_runtime.py",
        "skills/setup-agystack/scripts/pre_tool_model_policy.py",
        "skills/cloud-swarm/scripts/simulate_cloud_swarm.py",
        "skills/cloud-swarm/scripts/storage_messenger.py",
    ):
        if not (REPO_ROOT / rel).is_file():
            raise RuntimeError(f"doctor error: missing required file {rel}")

    guard_dir = _ensure_net_guard(scratch_dir)
    probe_log = scratch_dir / "doctor-net-probe.log"
    probe_log.write_text("", encoding="utf-8")
    probe_env = _guarded_env(guard_dir, probe_log)
    trap_res = _run(
        [
            sys.executable,
            "-c",
            "import urllib.request\ntry:\n    urllib.request.urlopen('https://example.invalid')\nexcept RuntimeError as exc:\n    assert 'OFFLINE_NETWORK_TRAP' in str(exc), exc\nelse:\n    raise SystemExit(1)\n",
        ],
        cwd=REPO_ROOT,
        env=probe_env,
    )
    if trap_res.returncode != 0 or _count_net_attempts(probe_log) != 1:
        raise RuntimeError("doctor error: offline network trap did not intercept urlopen")

    doc_log = scratch_dir / "doctor-runtime-net.log"
    doc_log.write_text("", encoding="utf-8")
    doc_res = _run(
        [
            sys.executable,
            str(REPO_ROOT / "skills" / "setup-agystack" / "scripts" / "setup_runtime.py"),
            "--doctor",
        ],
        cwd=REPO_ROOT,
        env=_guarded_env(guard_dir, doc_log),
    )
    if doc_res.returncode != 0:
        raise RuntimeError(f"doctor error: setup_runtime.py --doctor failed:\n{doc_res.stdout}\n{doc_res.stderr}")
    doc_data = json.loads(doc_res.stdout)
    if doc_data.get("status") != "OK":
        raise RuntimeError(f"doctor error: setup_runtime.py --doctor status != OK: {doc_data.get('status')}")
    if _count_net_attempts(doc_log) != 0:
        raise RuntimeError("doctor error: setup_runtime.py --doctor attempted network access")

    sys.stdout.write(f"DOCTOR_OK run_id={run_id} head_sha={live_head}\n")
    return 0


def _is_worktree_clean(repo_root: Path) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain", "--untracked-files=all"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"unable to inspect git worktree cleanliness in {repo_root}: {proc.stderr.strip()}"
        )
    return not bool(proc.stdout.strip())


def _write_summary(evidence_dir: Path, run_id: str, head_sha: str) -> None:
    feature_entries: dict[str, Any] = {}
    for slug in FEATURES:
        proof_path = evidence_dir / slug / "proof.json"
        if is_link_or_junction(proof_path):
            raise RuntimeError(f"summary error: refusing symlinked proof at {proof_path}")
        if not proof_path.is_file():
            continue
        proof_data = json.loads(proof_path.read_text(encoding="utf-8"))
        if not isinstance(proof_data, dict):
            continue
        if (
            proof_data.get("run_id") != run_id
            or proof_data.get("head_sha") != head_sha
            or proof_data.get("status") != "PASS"
        ):
            continue
        feature_entries[slug] = {
            "status": proof_data.get("status"),
            "head_sha": proof_data.get("head_sha"),
            "clean_worktree": proof_data.get("clean_worktree"),
            "network_attempts": proof_data.get("network_attempts"),
            "verdict": proof_data.get("verdict"),
            "proof_path": str(proof_path),
        }
    summary = {
        "run_id": run_id,
        "head_sha": head_sha,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "features": feature_entries,
    }
    _atomic_write_json(evidence_dir / "summary.json", summary)


def _clear_feature_artifacts(evidence_dir: Path, slug: str) -> tuple[Path, Path, Path]:
    feature_ev = evidence_dir / slug
    _reject_symlink(feature_ev, f"evidence dir for {slug}")
    proof_file = feature_ev / "proof.json"
    transcript_file = feature_ev / "transcript.txt"
    for fpath in (proof_file, transcript_file):
        if is_link_or_junction(fpath):
            raise RuntimeError(f"drive error: refusing symlink at {fpath}")
        if fpath.exists():
            fpath.unlink()
    return feature_ev, proof_file, transcript_file


def cmd_drive(args: argparse.Namespace) -> int:
    run_id = _validate_run_id(args.run_id)
    scratch_dir, meta = _load_meta(run_id)
    live_head = _live_head_sha(REPO_ROOT)
    if meta["head_sha"] != live_head:
        raise RuntimeError(
            f"drive error: git HEAD moved since launch ({meta['head_sha']} != {live_head}); re-run launch"
        )

    evidence_dir = _resolve_abs_no_symlink(meta["evidence_dir"], "evidence_dir")
    if args.evidence_dir:
        arg_ev = _resolve_abs_no_symlink(args.evidence_dir, "--evidence-dir")
        if arg_ev != evidence_dir:
            raise RuntimeError(
                f"drive error: --evidence-dir ({arg_ev}) != launch evidence_dir ({evidence_dir})"
            )

    targets = list(FEATURES) if args.feature == "all" else [args.feature]
    for feat in targets:
        if feat not in FEATURE_DRIVERS:
            raise ValueError(f"unknown feature {feat!r}; expected one of {', '.join(FEATURES)}, all")

    summary_file = evidence_dir / "summary.json"
    if is_link_or_junction(summary_file):
        raise RuntimeError(f"drive error: refusing symlink at {summary_file}")
    if summary_file.exists():
        summary_file.unlink()

    for feat in targets:
        _clear_feature_artifacts(evidence_dir, feat)

    guard_dir = _ensure_net_guard(scratch_dir)
    for feat in targets:
        scratch_sub = scratch_dir / f"drive-{feat}"
        if scratch_sub.exists():
            rmtree_force(scratch_sub)
        scratch_sub.mkdir(parents=True, exist_ok=True)

        feature_ev, proof_file, transcript_file = _clear_feature_artifacts(evidence_dir, feat)
        feature_ev.mkdir(parents=True, exist_ok=True)

        net_log = scratch_sub / "net-attempts.log"
        net_log.write_text("", encoding="utf-8")

        try:
            driver_fn = FEATURE_DRIVERS[feat]
            passed_count, user_visible, side_effects, transcript = driver_fn(
                scratch_sub, guard_dir, net_log
            )
            net_attempts = _count_net_attempts(net_log)
            if net_attempts != 0:
                raise RuntimeError(
                    f"drive error: {feat} recorded {net_attempts} offline network attempt(s)"
                )

            clean_wt = _is_worktree_clean(REPO_ROOT)
            proof_payload: dict[str, Any] = {
                "feature": feat,
                "run_id": run_id,
                "head_sha": live_head,
                "status": "PASS",
                "clean_worktree": clean_wt,
                "network_attempts": net_attempts,
                "manifest_bootstrap": False,
                "verdict": {
                    "passed": int(passed_count),
                    "failed": 0,
                    "skipped": 0,
                    "xfail": 0,
                    "xpass": 0,
                },
                "user_visible": user_visible,
                "second_view_side_effects": side_effects,
            }
            _validate_proof_dict(
                proof_payload,
                expected_run_id=run_id,
                expected_feature=feat,
                expected_head_sha=live_head,
            )
            _atomic_write_json(proof_file, proof_payload)
            _atomic_write_text(transcript_file, transcript)
        except Exception:
            if proof_file.exists() and not is_link_or_junction(proof_file):
                proof_file.unlink()
            raise
        sys.stdout.write(
            f"DRIVEN run_id={run_id} feature={feat} proof={proof_file} transcript={transcript_file}\n"
        )

    _write_summary(evidence_dir, run_id, live_head)
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    run_id = _validate_run_id(args.run_id)
    scratch_dir = _scratch_dir_for(run_id)
    _reject_symlink(scratch_dir, "scratch directory")

    evidence_dir: Path | None = None
    meta_file = scratch_dir / "run-meta.json"
    if meta_file.is_file() and not is_link_or_junction(meta_file):
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            if isinstance(meta.get("evidence_dir"), str) and meta["evidence_dir"]:
                evidence_dir = _resolve_abs_no_symlink(meta["evidence_dir"], "evidence_dir")
        except Exception:
            evidence_dir = None

    if evidence_dir is None:
        fallback = args.evidence_dir if args.evidence_dir else str(_default_evidence_dir_for(run_id))
        evidence_dir = _resolve_abs_no_symlink(fallback, "--evidence-dir")

    scratch_real = Path(os.path.realpath(scratch_dir))
    if evidence_dir == scratch_real or scratch_real in evidence_dir.parents:
        raise RuntimeError(
            f"cleanup error: refusing to delete scratch because evidence_dir ({evidence_dir}) is inside scratch ({scratch_real})"
        )

    if scratch_dir.exists():
        rmtree_force(scratch_dir)
    if scratch_dir.exists():
        raise RuntimeError(f"cleanup error: failed to remove {scratch_dir}")

    sys.stdout.write(f"CLEANED scratch={scratch_dir} preserved_evidence={evidence_dir}\n")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Offline verification harness for agystack.")
    sub = parser.add_subparsers(dest="command", required=True)

    launch_p = sub.add_parser("launch", help="Create isolated scratch and evidence workspaces.")
    launch_p.add_argument("--run-id", required=True)
    launch_p.add_argument("--evidence-dir", default=None)

    doctor_p = sub.add_parser("doctor", help="Check HEAD consistency, tools, and offline trap.")
    doctor_p.add_argument("--run-id", required=True)

    drive_p = sub.add_parser("drive", help="Drive one feature or all features offline.")
    drive_p.add_argument("--run-id", required=True)
    drive_p.add_argument("--evidence-dir", default=None)
    drive_p.add_argument("feature", help=f"One of: {', '.join(FEATURES)}, all")

    clean_p = sub.add_parser("cleanup", help="Remove scratch workspace while preserving evidence.")
    clean_p.add_argument("--run-id", required=True)
    clean_p.add_argument("--evidence-dir", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "launch":
            return cmd_launch(args)
        if args.command == "doctor":
            return cmd_doctor(args)
        if args.command == "drive":
            return cmd_drive(args)
        if args.command == "cleanup":
            return cmd_cleanup(args)
        return 2
    except Exception as exc:
        sys.stderr.write(f"verify_agystack error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
