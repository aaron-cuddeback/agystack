"""Behavioral tests for tools/guardrails/ modules and guardrail integrations."""

from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.guardrails import (  # noqa: E402
    bootstrap_guardrails,
    kms_verify,
    policy_exceptions,
    trail_validator,
    win_compat,
    windows_portability_ast,
)
from tools.guardrails.formal_runner import sync_runners  # noqa: E402


def test_win_compat_atomic_replace_retry_and_rmtree_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("updated", encoding="utf-8")
    dst.write_text("initial", encoding="utf-8")

    attempts = {"count": 0}
    real_replace = os.replace

    def flaky_replace(a: object, b: object) -> None:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise PermissionError("transient lock")
        real_replace(a, b)  # type: ignore[arg-type]

    monkeypatch.setattr(win_compat.sys, "platform", "win32")
    monkeypatch.setattr(win_compat.os, "replace", flaky_replace)
    monkeypatch.setattr(win_compat.time, "sleep", lambda _s: None)
    win_compat.atomic_replace(src, dst)
    assert attempts["count"] == 3
    assert dst.read_text(encoding="utf-8") == "updated"

    ro_dir = tmp_path / "ro-tree"
    ro_dir.mkdir()
    ro_file = ro_dir / "locked.txt"
    ro_file.write_text("data", encoding="utf-8")
    os.chmod(ro_file, stat.S_IRUSR)
    os.chmod(ro_dir, stat.S_IRUSR | stat.S_IXUSR)
    monkeypatch.undo()
    win_compat.rmtree_force(ro_dir)
    assert not ro_dir.exists()


def test_win_compat_shared_file_lock_and_uid(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock.txt"
    lock_file.write_text("x", encoding="utf-8")
    with lock_file.open("r+", encoding="utf-8") as handle:
        with win_compat.shared_file_lock(handle, exclusive=True):
            assert handle.read() == "x"
    uid = win_compat.current_uid_or_none()
    if os.name == "nt":
        assert uid is None
    else:
        assert isinstance(uid, int)


def test_windows_portability_ast_catches_all_six_rules_and_runs_under_budget() -> None:
    bad_snippets = [
        ("unguarded_atomic_replace", "import os\nos.replace('a', 'b')\n"),
        ("unguarded_atomic_replace", "from pathlib import Path\np = Path('a')\np.replace('b')\n"),
        ("unguarded_posix_only", "import os\nuid = os.getuid()\n"),
        ("unguarded_posix_only", "import pwd\n"),
        ("bare_symlink_check", "from pathlib import Path\nx = Path('a').is_symlink()\n"),
        ("bare_symlink_check", "import os\nx = os.path.islink('a')\n"),
        ("unsafe_subprocess", "import subprocess\nsubprocess.run('echo hi', shell=True)\n"),
        ("unsafe_subprocess", "import subprocess\nsubprocess.run(['scripts/foo.py'])\n"),
        ("unsafe_subprocess", "import subprocess\nsubprocess.run(['tool.cmd'])\n"),
        ("bare_rmtree", "import shutil\nshutil.rmtree('tmp', ignore_errors=True)\n"),
        ("unguarded_fcntl_flock", "import fcntl\nfcntl.flock(3, fcntl.LOCK_EX)\n"),
    ]
    for expected_rule, code in bad_snippets:
        violations = windows_portability_ast.scan_source(code, filename="sample.py")
        assert any(v.rule == expected_rule for v in violations), (
            f"Expected {expected_rule} for:\n{code}\nGot: {violations}"
        )

    good_code = """
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tools.guardrails import win_compat

def safe(p: Path) -> None:
    win_compat.atomic_replace(p, p.with_suffix(".bak"))
    if win_compat.is_link_or_junction(p):
        return
    uid = win_compat.current_uid_or_none()
    if os.name != "nt":
        _ = os.getuid()
    s = "a\\nb".replace("\\n", " ")
    _ = (uid, s)
    subprocess.run([sys.executable, "script.py"], check=False)
    win_compat.rmtree_force(p, ignore_errors=True)
"""
    assert windows_portability_ast.scan_source(good_code, filename="clean.py") == []

    report = windows_portability_ast.scan_paths(
        [
            REPO_ROOT / "tools" / "guardrails",
            REPO_ROOT / ".agents" / "skills" / "verify-agystack" / "scripts",
        ],
        repo_root=REPO_ROOT,
    )
    assert report.ok, report.violations
    assert report.elapsed_ms < 2000.0

    # Paired junction checks pass while unrelated is_symlink/islink in the same function is still flagged
    paired_ok = """
import os
from pathlib import Path

def is_junction(p: Path) -> bool:
    return False

def is_link_or_junction(p: Path) -> bool:
    return p.is_symlink() or is_junction(p)

def split_branches(p: Path) -> None:
    if p.is_symlink():
        p.unlink()
    elif is_junction(p):
        os.rmdir(p)
"""
    assert windows_portability_ast.scan_source(paired_ok, filename="paired.py") == []

    unrelated_bad = """
import os
from pathlib import Path

def is_junction(p: Path) -> bool:
    return False

def is_link_or_junction(p: Path) -> bool:
    return False

def mixed_unrelated(p: Path, q: Path) -> bool:
    if is_link_or_junction(p):
        return True
    a = p.is_symlink() or is_junction(p)
    b = q.is_symlink()
    c = os.path.islink(str(p))
    return a or b or c
"""
    mixed_violations = windows_portability_ast.scan_source(unrelated_bad, filename="mixed.py")
    symlink_lines = sorted(v.line for v in mixed_violations if v.rule == "bare_symlink_check")
    assert len(symlink_lines) == 2
    assert symlink_lines == [15, 16]


def test_policy_exceptions_schema_duration_cap_and_base_ref_diff(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.test"], check=True, capture_output=True)

    ledger_path = repo / "policy" / "exceptions.json"
    ledger_path.parent.mkdir(parents=True)

    def make_entry(
        exc_id: str,
        *,
        created: str = "2026-12-01T00:00:00Z",
        expires: str = "2026-12-15T00:00:00Z",
        status: str = "open",
        notified: bool = True,
        tracking_issue: str | None = None,
    ) -> dict[str, object]:
        suffix = "".join(ch for ch in exc_id if ch.isdigit()) or "1"
        return {
            "id": exc_id,
            "scope": "scripts/package-plugin.sh",
            "check": "package-plugin-agy-cli",
            "reason": "Offline runner lacks agy binary.",
            "owner_notified": notified,
            "created_at": created,
            "expires_at": expires,
            "rectification_plan": "Install agy in CI.",
            "tracking_issue": tracking_issue or f"https://github.com/example-org/demo/issues/{int(suffix)}",
            "status": status,
        }

    ledger_path.write_text(
        json.dumps(
            {"schema_version": 1, "max_concurrent_open": 2, "exceptions": [make_entry("EXC-1")]},
            indent=2,
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "policy/exceptions.json"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "base ledger"], check=True, capture_output=True)
    base_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()

    now = datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)
    eval_clean = policy_exceptions.evaluate_ledger(
        ledger_path, now=now, base_ref=base_sha, repo_root=repo
    )
    assert eval_clean.ok, eval_clean.violations
    assert eval_clean.diff is not None and not eval_clean.diff.requires_human_approval

    ledger_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "max_concurrent_open": 2,
                "exceptions": [make_entry("EXC-1", expires="2026-12-16T00:00:01Z")],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    eval_long = policy_exceptions.evaluate_ledger(ledger_path, now=now)
    assert not eval_long.ok and any("14-day" in v for v in eval_long.violations)

    ledger_path.write_text(
        json.dumps(
            {"schema_version": 1, "max_concurrent_open": 2, "exceptions": [make_entry("EXC-1")]},
            indent=2,
        ),
        encoding="utf-8",
    )
    eval_expired = policy_exceptions.evaluate_ledger(
        ledger_path, now=datetime(2026, 12, 16, 0, 0, 0, tzinfo=timezone.utc)
    )
    assert not eval_expired.ok and any("expired" in v for v in eval_expired.violations)

    ledger_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "max_concurrent_open": 3,
                "exceptions": [make_entry("EXC-1"), make_entry("EXC-2"), make_entry("EXC-3")],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    eval_cap = policy_exceptions.evaluate_ledger(ledger_path, now=now)
    assert not eval_cap.ok
    assert any("max_concurrent_open" in v for v in eval_cap.violations)

    ledger_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "max_concurrent_open": 2,
                "exceptions": [make_entry("EXC-1"), make_entry("EXC-2")],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    eval_unapproved = policy_exceptions.evaluate_ledger(
        ledger_path, now=now, base_ref=base_sha, repo_root=repo, approved=False
    )
    assert not eval_unapproved.ok
    assert eval_unapproved.diff is not None and eval_unapproved.diff.requires_human_approval
    assert any("NEW OPEN WAIVER" in n for n in eval_unapproved.operator_notices)

    eval_approved = policy_exceptions.evaluate_ledger(
        ledger_path, now=now, base_ref=base_sha, repo_root=repo, approved=True
    )
    assert eval_approved.ok, eval_approved.violations


def test_trail_validator_enforces_header_timestamps_formulas_append_only_and_receipts(
    tmp_path: Path,
) -> None:
    base_tsv = tmp_path / "base.tsv"
    base_tsv.write_text(
        "ts\tphase\tdecision\twhy\tevidence\tresult\n"
        "2026-12-17T00:00:00Z\tinit\tUse ledger\tAudit trail\treceipts/run1.json\tok\n",
        encoding="utf-8",
        newline="\n",
    )
    assert trail_validator.validate_trail(base_tsv, check_receipts=True).ok

    cur_tsv = tmp_path / "cur.tsv"
    cur_tsv.write_text(
        base_tsv.read_text(encoding="utf-8")
        + "2026-12-17T00:05:00Z\tverify\tEscaped formula\tSafety\t'=SUM(1,2)\t'ok\n",
        encoding="utf-8",
        newline="\n",
    )
    assert trail_validator.validate_trail(cur_tsv, base_path=base_tsv, check_receipts=True).ok

    bad_ts = tmp_path / "bad_ts.tsv"
    bad_ts.write_text(
        base_tsv.read_text(encoding="utf-8")
        + "2026-12-16T23:59:59Z\tverify\tBackwards\tBad\treceipts/run2.json\tok\n",
        encoding="utf-8",
        newline="\n",
    )
    assert any("regresses" in v for v in trail_validator.validate_trail(bad_ts).violations)

    bad_fmt = tmp_path / "bad_fmt.tsv"
    bad_fmt.write_text(
        "ts\tphase\tdecision\twhy\tevidence\tresult\n"
        "2026-12-17T00:00:00Z\tinit\t[link](https://example.test)\t=CMD()\treceipts/r.json\tok\n",
        encoding="utf-8",
        newline="\n",
    )
    fmt_errs = trail_validator.validate_trail(bad_fmt).violations
    assert any("markdown links" in v for v in fmt_errs)
    assert any("formula" in v for v in fmt_errs)

    tampered = tmp_path / "tampered.tsv"
    tampered.write_text(
        "ts\tphase\tdecision\twhy\tevidence\tresult\n"
        "2026-12-17T00:00:00Z\tinit\tEdited history\tAudit trail\treceipts/run1.json\tok\n",
        encoding="utf-8",
        newline="\n",
    )
    assert any(
        "append-only" in v
        for v in trail_validator.validate_trail(tampered, base_path=base_tsv).violations
    )

    draft_tsv = tmp_path / "draft.tsv"
    draft_tsv.write_text(
        "ts\tphase\tdecision\twhy\tevidence\tresult\n"
        "2026-12-17T00:00:00Z\tplan\tPick design\tReview\tdocs/arch_proposal.md\tok\n"
        "2026-12-17T00:01:00Z\tplan\tPick design\tReview\tdraft-notes.txt\tok\n",
        encoding="utf-8",
        newline="\n",
    )
    draft_errs = trail_validator.validate_trail(draft_tsv, check_receipts=True).violations
    assert len(draft_errs) == 2

    no_trailing_lf = tmp_path / "no_lf.tsv"
    no_trailing_lf.write_bytes(
        b"ts\tphase\tdecision\twhy\tevidence\tresult\n"
        b"2026-12-17T00:00:00Z\tinit\tUse ledger\tAudit trail\treceipts/run1.json\tok"
    )
    no_lf_report = trail_validator.validate_trail(no_trailing_lf)
    assert not no_lf_report.ok
    assert any("trailing LF newline" in v for v in no_lf_report.violations)

    trailing_blank = tmp_path / "trailing_blank.tsv"
    trailing_blank.write_bytes(
        b"ts\tphase\tdecision\twhy\tevidence\tresult\n"
        b"2026-12-17T00:00:00Z\tinit\tUse ledger\tAudit trail\treceipts/run1.json\tok\n\n"
    )
    blank_report = trail_validator.validate_trail(trailing_blank)
    assert not blank_report.ok
    assert any("blank row" in v for v in blank_report.violations)


def test_bootstrap_guardrails_is_idempotent_and_preserves_existing_ledger(tmp_path: Path) -> None:
    repo = tmp_path / "boot-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)

    first = bootstrap_guardrails.bootstrap_repository(repo)
    assert set(first.created) == {
        ".githooks/pre-commit",
        "policy/exceptions.json",
        "policy/guardrails.json",
    }
    assert first.hooks_path == ".githooks"

    hook_val = subprocess.run(
        ["git", "-C", str(repo), "config", "--local", "--get", "core.hooksPath"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert hook_val == ".githooks"

    now = datetime.now(timezone.utc)
    (repo / "policy" / "exceptions.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "max_concurrent_open": 2,
                "exceptions": [
                    {
                        "id": "KEEP-ME",
                        "scope": "scripts/package-plugin.sh",
                        "check": "package-plugin-agy-cli",
                        "reason": "Kept across idempotent runs.",
                        "owner_notified": True,
                        "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "expires_at": (now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "rectification_plan": "Done soon.",
                        "tracking_issue": "https://github.com/example-org/boot-repo/issues/1",
                        "status": "open",
                    }
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    second = bootstrap_guardrails.bootstrap_repository(repo)
    assert second.created == ()
    assert second.updated == ()
    assert "KEEP-ME" in (repo / "policy" / "exceptions.json").read_text(encoding="utf-8")


def test_bootstrap_guardrails_preserves_custom_roots_and_force_uses_detected_roots(tmp_path: Path) -> None:
    repo = tmp_path / "custom-roots"
    for d in ("tools", "scripts", "skills", ".agents"):
        (repo / d).mkdir(parents=True)
    hook_path = repo / ".githooks" / "pre-commit"
    hook_path.parent.mkdir(parents=True)
    custom_hook = "#!/bin/sh\necho custom-hook\n"
    hook_path.write_text(custom_hook, encoding="utf-8")

    res = bootstrap_guardrails.bootstrap_repository(repo, configure_git_hooks=False, force=False)
    assert ".githooks/pre-commit" in res.unchanged
    assert hook_path.read_text(encoding="utf-8") == custom_hook

    forced = bootstrap_guardrails.bootstrap_repository(repo, configure_git_hooks=False, force=True)
    assert ".githooks/pre-commit" in forced.updated
    rendered = hook_path.read_text(encoding="utf-8")
    for expected in ("tools", "scripts", "skills", ".agents"):
        assert expected in rendered


def test_windows_portability_ast_fails_closed_on_missing_or_symlinked_roots(tmp_path: Path) -> None:
    missing = tmp_path / "missing_dir"
    rep = windows_portability_ast.scan_paths([missing], repo_root=tmp_path)
    assert not rep.ok
    assert any(v.rule == "W000_INVALID_ROOT" for v in rep.violations)
    assert windows_portability_ast.main(["--repo-root", str(tmp_path), "--roots", "missing_dir"]) == 1

    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    (real_dir / "ok.py").write_text("x = 1\n", encoding="utf-8")
    link_dir = tmp_path / "link_dir"
    try:
        link_dir.symlink_to(real_dir, target_is_directory=True)
    except OSError:
        return
    link_rep = windows_portability_ast.scan_paths([link_dir], repo_root=tmp_path)
    assert not link_rep.ok
    assert any(v.rule == "W000_INVALID_ROOT" for v in link_rep.violations)
    assert windows_portability_ast.main(["--repo-root", str(tmp_path), "--roots", "link_dir"]) == 1


def test_kms_verify_round_trip_and_committed_public_key(tmp_path: Path) -> None:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    committed_pem = (REPO_ROOT / "tools" / "guardrails" / "ci-signer-pub.pem").read_bytes()
    committed_key = serialization.load_pem_public_key(committed_pem)
    assert isinstance(committed_key, ec.EllipticCurvePublicKey)
    assert isinstance(committed_key.curve, ec.SECP256R1)

    priv = ec.generate_private_key(ec.SECP256R1())
    pub_pem = priv.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    payload = b"artifact-release-digest=abc123\n"
    sig_der = priv.sign(payload, ec.ECDSA(hashes.SHA256()))

    art_path = tmp_path / "artifact.txt"
    pub_path = tmp_path / "pub.pem"
    sig_path = tmp_path / "sig.bin"
    b64_path = tmp_path / "sig.b64"
    art_path.write_bytes(payload)
    pub_path.write_bytes(pub_pem)
    sig_path.write_bytes(sig_der)
    b64_path.write_bytes(base64.b64encode(sig_der))

    for backend in ("cryptography", "openssl"):
        if backend == "openssl" and shutil.which("openssl") is None:
            continue
        ok_res = kms_verify.verify_files(art_path, sig_path, pub_path, backend=backend)
        assert ok_res.ok, ok_res.detail
        ok_b64 = kms_verify.verify_files(art_path, b64_path, pub_path, backend=backend)
        assert ok_b64.ok, ok_b64.detail

        tampered = tmp_path / "tampered.txt"
        tampered.write_bytes(b"tampered\n")
        bad_res = kms_verify.verify_files(tampered, sig_path, pub_path, backend=backend)
        assert not bad_res.ok


def test_sync_runners_detects_drift_and_syncs_cleanly(tmp_path: Path) -> None:
    live_report = sync_runners.check_or_sync_runners(target_root=REPO_ROOT, sync=False)
    assert live_report.ok, live_report.to_dict()

    fake_repo = tmp_path / "target-repo"
    (fake_repo / "h2f" / "formal" / "lib").mkdir(parents=True)
    drifted = sync_runners.check_or_sync_runners(target_root=fake_repo, sync=False)
    assert not drifted.ok
    assert all(f.status == "missing" for f in drifted.files)

    synced = sync_runners.check_or_sync_runners(target_root=fake_repo, sync=True)
    assert synced.ok
    assert (fake_repo / "h2f" / "formal" / "lib" / "tlc.sh").is_file()
    assert (fake_repo / "h2f" / "formal" / "lib" / "check_statecharts.py").is_file()


def test_package_plugin_sh_excludes_guardrails_and_fails_closed_without_agy(tmp_path: Path) -> None:
    pkg_script = REPO_ROOT / "scripts" / "package-plugin.sh"
    no_agy_path = os.pathsep.join(
        p for p in os.environ.get("PATH", "").split(os.pathsep) if p and not (Path(p) / "agy").exists()
    )
    env = dict(os.environ)
    env["PATH"] = no_agy_path

    res_fail = subprocess.run(
        ["bash", str(pkg_script), "--test"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_fail.returncode != 0
    assert "failing closed" in res_fail.stderr

    expired_exc = tmp_path / "expired.json"
    expired_exc.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "max_concurrent_open": 2,
                "exceptions": [
                    {
                        "id": "EXC-OLD",
                        "scope": "scripts/package-plugin.sh",
                        "check": "package-plugin-agy-cli",
                        "reason": "Old expired waiver.",
                        "owner_notified": True,
                        "created_at": "2020-01-01T00:00:00Z",
                        "expires_at": "2020-01-10T00:00:00Z",
                        "rectification_plan": "Upgrade.",
                        "tracking_issue": "https://github.com/example-org/demo/issues/99",
                        "status": "open",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    res_expired = subprocess.run(
        [
            "bash",
            str(pkg_script),
            "--test",
            "--allow-missing-agy",
            "--exception-id",
            "EXC-OLD",
            "--exceptions-file",
            str(expired_exc),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_expired.returncode != 0

    import zipfile

    out_dir = tmp_path / "pkg-out"
    res_build = subprocess.run(
        ["bash", str(pkg_script), "--output-dir", str(out_dir)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_build.returncode == 0, res_build.stdout + res_build.stderr
    zips = list(out_dir.glob("*.zip"))
    assert len(zips) == 1
    with zipfile.ZipFile(zips[0]) as zf:
        names = zf.namelist()
    for forbidden_prefix in ("tools/", "policy/", ".githooks/", ".agystack-cloud-policy.json"):
        assert not any(n == forbidden_prefix.rstrip("/") or n.startswith(forbidden_prefix) for n in names)


def test_verification_manifest_discovers_watch_pr_hooks_and_guardrails() -> None:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import verification_manifest

    discovered = set(verification_manifest.discover_runtime_modules(REPO_ROOT))
    for expected in (
        "skills/poteto-mode/scripts/watch-pr/cli.ts",
        "skills/poteto-mode/scripts/watch-pr/github.ts",
        "skills/poteto-mode/scripts/watch-pr/watch-pr",
        "skills/poteto-mode/scripts/hooks/pre_tool_safety.py",
        "tools/guardrails/win_compat.py",
        "tools/guardrails/windows_portability_ast.py",
        "tools/guardrails/policy_exceptions.py",
        "tools/guardrails/trail_validator.py",
        "tools/guardrails/bootstrap_guardrails.py",
        "tools/guardrails/kms_verify.py",
        "tools/guardrails/kms_sign_ci.py",
        "tools/guardrails/formal_runner/tlc.sh",
        "tools/guardrails/formal_runner/check_statecharts.py",
        "tools/guardrails/formal_runner/sync_runners.py",
    ):
        assert expected in discovered, f"{expected} missing from discover_runtime_modules"
    for excluded in (
        "skills/poteto-mode/scripts/watch-pr/cli.test.ts",
        "skills/poteto-mode/scripts/watch-pr/github.test.ts",
        "skills/poteto-mode/scripts/watch-pr/fakes.test-helper.ts",
        "skills/poteto-mode/scripts/watch-pr/types.compile.ts",
    ):
        assert excluded not in discovered, f"{excluded} must not be discovered as runtime module"


def test_check_upstream_purity_scans_tools_for_pii_and_local_paths(tmp_path: Path) -> None:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import check_upstream_purity

    assert not check_upstream_purity._scan_tools_public_safety(REPO_ROOT, None)

    fake_repo = tmp_path / "pii-repo"
    (fake_repo / "tools" / "guardrails").mkdir(parents=True)
    bad_file = fake_repo / "tools" / "guardrails" / "leak.py"
    bad_file.write_text(
        'OWNER = "alice@gmail.com"\nLOCAL = "/Users/alice/work"\n',
        encoding="utf-8",
    )
    hits = check_upstream_purity._scan_tools_public_safety(fake_repo, None)
    assert len(hits) == 2
    assert any("gmail.com" in h for h in hits)
    assert any("/Users/alice" in h for h in hits)

    # Also scans .github/workflows/*.yml for personal emails and machine-local user paths (WT and git ref)
    wf_repo = tmp_path / "wf-pii-repo"
    (wf_repo / ".github" / "workflows").mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main", str(wf_repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(wf_repo), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(wf_repo), "config", "user.email", "test@example.test"], check=True, capture_output=True)
    wf_file = wf_repo / ".github" / "workflows" / "ci.yml"
    wf_file.write_text(
        "name: Bad\nenv:\n  EMAIL: bob@yahoo.com\n  LOCAL: /home/bob/src\n  WIN: C:\\Users\\bob\\work\n",
        encoding="utf-8",
    )
    wf_hits = check_upstream_purity._scan_tools_public_safety(wf_repo, None)
    assert len(wf_hits) == 3
    assert any("yahoo.com" in h and ".github/workflows/" in h for h in wf_hits)
    assert any("/home/bob" in h for h in wf_hits)
    assert any("C:\\\\Users\\\\bob" in h for h in wf_hits)

    subprocess.run(["git", "-C", str(wf_repo), "add", ".github/workflows/ci.yml"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(wf_repo), "commit", "-m", "wf"], check=True, capture_output=True)
    wf_git_hits = check_upstream_purity._scan_tools_public_safety(wf_repo, "HEAD")
    assert len(wf_git_hits) == 3


def test_package_plugin_sh_non_test_verifies_archive_and_excludes_nested_caches(tmp_path: Path) -> None:
    import zipfile

    fake_repo = tmp_path / "pkg-repo"
    (fake_repo / "scripts").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "scripts" / "package-plugin.sh", fake_repo / "scripts" / "package-plugin.sh")
    (fake_repo / "plugin.json").write_text(json.dumps({"name": "agystack", "version": "0.1.0"}), encoding="utf-8")
    (fake_repo / "README.md").write_text("# readme\n", encoding="utf-8")
    (fake_repo / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (fake_repo / "agystack-models.md").write_text("swarm workers: flash\n", encoding="utf-8")
    (fake_repo / "agystack-runtime.json.example").write_text("{}\n", encoding="utf-8")
    (fake_repo / "hooks.json.example").write_text("{}\n", encoding="utf-8")
    (fake_repo / "assets").mkdir()
    (fake_repo / "assets" / "logo.txt").write_text("logo\n", encoding="utf-8")
    (fake_repo / "rules").mkdir()
    (fake_repo / "rules" / "r.md").write_text("rule\n", encoding="utf-8")
    (fake_repo / "agents").mkdir()
    (fake_repo / "agents" / "a.md").write_text("agent\n", encoding="utf-8")

    sc_dir = fake_repo / "skills" / "statechart" / "scripts"
    sc_dir.mkdir(parents=True)
    for name in ("statechart", "statechart.ts", "pipeline.ts"):
        (sc_dir / name).write_text("// ok\n", encoding="utf-8")

    # Nested caches/venv/pyc under skills/ that must be excluded from archive
    demo_dir = fake_repo / "skills" / "demo"
    (demo_dir / ".venv" / "lib").mkdir(parents=True)
    (demo_dir / ".venv" / "lib" / "site.py").write_text("x = 1\n", encoding="utf-8")
    (demo_dir / ".pytest_cache" / "v").mkdir(parents=True)
    (demo_dir / ".pytest_cache" / "v" / "nodeids").write_text("[]\n", encoding="utf-8")
    (demo_dir / ".ruff_cache" / "0.1").mkdir(parents=True)
    (demo_dir / ".ruff_cache" / "0.1" / "cache").write_text("c\n", encoding="utf-8")
    (demo_dir / "compiled.pyc").write_bytes(b"\x00\x01")
    (demo_dir / "SKILL.md").write_text("# Demo\n", encoding="utf-8")

    out_dir = tmp_path / "out-ok"
    res_ok = subprocess.run(
        ["bash", str(fake_repo / "scripts" / "package-plugin.sh"), "--output-dir", str(out_dir)],
        cwd=fake_repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    archive = out_dir / "agystack-0.1.0.zip"
    assert archive.is_file()
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
    assert "skills/demo/SKILL.md" in names
    assert not any(".venv" in n or ".pytest_cache" in n or ".ruff_cache" in n or n.endswith(".pyc") for n in names)

    # Non---test build must fail closed and remove archive if verify_archive fails (e.g. missing required file)
    (sc_dir / "pipeline.ts").unlink()
    out_bad = tmp_path / "out-bad"
    res_bad = subprocess.run(
        ["bash", str(fake_repo / "scripts" / "package-plugin.sh"), "--output-dir", str(out_bad)],
        cwd=fake_repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bad.returncode != 0
    assert "missing required files" in res_bad.stderr
    assert not (out_bad / "agystack-0.1.0.zip").exists()


def test_kms_sign_ci_round_trip_and_tamper_detection(tmp_path: Path, monkeypatch) -> None:
    import base64
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import Prehashed

    from tools.guardrails import kms_sign_ci, kms_verify

    priv = ec.generate_private_key(ec.SECP256R1())
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    pub_file = tmp_path / "test-pub.pem"
    pub_file.write_bytes(pub_pem)
    proof_file = tmp_path / "proof.json"
    proof_file.write_text('{"status":"PASS"}\n', encoding="utf-8")

    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://oidc.example.test/tok")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "oidc-bearer-req")

    calls: list[str] = []

    def fake_http_json(url, *, method="GET", headers=None, json_body=None, form_body=None, timeout=20.0):
        calls.append(url)
        if url.startswith("https://oidc.example.test/tok"):
            return {"value": "jwt-oidc-123"}
        if url == "https://sts.googleapis.com/v1/token":
            assert json_body["subjectToken"] == "jwt-oidc-123"
            return {"access_token": "sts-fed-tok"}
        if ":generateAccessToken" in url:
            assert headers["Authorization"] == "Bearer sts-fed-tok"
            assert json_body["scope"] == ["https://www.googleapis.com/auth/cloudkms"]
            assert json_body["lifetime"] == "300s"
            return {"accessToken": "sa-kms-tok"}
        if ":asymmetricSign" in url:
            assert headers["Authorization"] == "Bearer sa-kms-tok"
            digest_raw = base64.b64decode(json_body["digest"]["sha256"])
            sig_der = priv.sign(digest_raw, ec.ECDSA(Prehashed(hashes.SHA256())))
            return {"signature": base64.b64encode(sig_der).decode("ascii")}
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(kms_sign_ci, "_http_json", fake_http_json)

    out_dir = tmp_path / "out"
    res = kms_sign_ci.sign_ci_attestation(
        out_dir=out_dir,
        repo="example/repo",
        head_sha="a" * 40,
        run_id="999",
        workflow_ref="example/repo/.github/workflows/ci.yml@refs/heads/main",
        wif_provider="projects/123456/locations/global/workloadIdentityPools/p/providers/g",
        service_account="signer@example.test",
        key_version="projects/p/locations/global/keyRings/r/cryptoKeys/k/cryptoKeyVersions/1",
        proof_path=proof_file,
        pubkey_path=pub_file,
    )
    assert res["ok"] is True
    assert len(calls) == 4

    att_file = Path(res["attestation_file"])
    sig_file = Path(res["signature_file"])
    verified = kms_verify.verify_files(att_file, sig_file, pub_file, force_base64=True)
    assert verified.ok is True

    att_file.write_text(att_file.read_text(encoding="utf-8") + " ", encoding="utf-8")
    tampered = kms_verify.verify_files(att_file, sig_file, pub_file, force_base64=True)
    assert tampered.ok is False


def test_windows_portability_ast_flags_unguarded_fcntl_with_msvcrt_and_allows_guarded_imports() -> None:
    bad_snippets = [
        "import fcntl\nimport msvcrt\n",
        "from fcntl import flock\nimport msvcrt\n",
        "def lock_now() -> None:\n    import fcntl\n    import msvcrt\n",
        "import os\nif os.name == 'nt':\n    import msvcrt\nimport fcntl\n",
    ]
    for code in bad_snippets:
        violations = windows_portability_ast.scan_source(code, filename="bad_fcntl.py")
        assert any(v.rule == "unguarded_posix_only" and "fcntl" in v.symbol for v in violations), (
            f"Expected unguarded_posix_only for:\n{code}\nGot: {violations}"
        )

    good_snippets = [
        "import sys\nif sys.platform != 'win32':\n    import fcntl\n",
        "import os\nif os.name != 'nt':\n    import fcntl\n",
        "try:\n    import fcntl\nexcept ImportError:\n    fcntl = None\n",
        "try:\n    import fcntl\nexcept ModuleNotFoundError:\n    import msvcrt\n",
        "try:\n    from fcntl import flock\nexcept ImportError:\n    flock = None\n",
    ]
    for code in good_snippets:
        violations = windows_portability_ast.scan_source(code, filename="good_fcntl.py")
        assert violations == [], f"Unexpected violations for:\n{code}\nGot: {violations}"


def test_policy_exceptions_malformed_base_repair_and_allow_initial_ledger(tmp_path: Path) -> None:
    repo = tmp_path / "repo-repair"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.test"], check=True, capture_output=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init without ledger"], check=True, capture_output=True)
    no_ledger_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()

    now = datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)
    ledger_path = repo / "policy" / "exceptions.json"
    ledger_path.parent.mkdir(parents=True)

    valid_waiver = {
        "id": "EXC-INIT-1",
        "scope": "scripts/package-plugin.sh",
        "check": "package-plugin-agy-cli",
        "reason": "Initial waiver on new ledger.",
        "owner_notified": True,
        "created_at": "2026-12-01T00:00:00Z",
        "expires_at": "2026-12-14T00:00:00Z",
        "rectification_plan": "Remove once installed.",
        "tracking_issue": "https://github.com/example-org/repo-repair/issues/1",
        "status": "open",
    }
    ledger_path.write_text(
        json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": [valid_waiver]}, indent=2),
        encoding="utf-8",
    )

    eval_no_flag = policy_exceptions.evaluate_ledger(
        ledger_path, now=now, base_ref=no_ledger_sha, repo_root=repo, approved=False
    )
    assert not eval_no_flag.ok
    assert any("--approved" in v for v in eval_no_flag.violations)

    eval_initial = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        base_ref=no_ledger_sha,
        repo_root=repo,
        approved=False,
        allow_initial_ledger=True,
    )
    assert eval_initial.ok, eval_initial.violations
    assert eval_initial.diff is not None
    assert [e.id for e in eval_initial.diff.added_open] == ["EXC-INIT-1"]
    assert any("NEW OPEN WAIVER" in n for n in eval_initial.operator_notices)

    assert (
        policy_exceptions.main(
            [
                "--file",
                str(ledger_path),
                "--repo-root",
                str(repo),
                "--base-ref",
                no_ledger_sha,
                "--allow-initial-ledger",
                "--now",
                "2026-12-10T00:00:00Z",
            ]
        )
        == 0
    )

    bad_duration_waiver = dict(valid_waiver, expires_at="2026-12-20T00:00:00Z")
    ledger_path.write_text(
        json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": [bad_duration_waiver]}, indent=2),
        encoding="utf-8",
    )
    eval_bad_initial = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        base_ref=no_ledger_sha,
        repo_root=repo,
        approved=False,
        allow_initial_ledger=True,
    )
    assert not eval_bad_initial.ok
    assert any("14-day" in v for v in eval_bad_initial.violations)

    ledger_path.write_text(
        json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": [valid_waiver]}, indent=2),
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "policy/exceptions.json"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "commit initial ledger"], check=True, capture_output=True)
    existing_base_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()

    second_waiver = dict(
        valid_waiver,
        id="EXC-SECOND-2",
        tracking_issue="https://github.com/example-org/repo-repair/issues/2",
    )
    ledger_path.write_text(
        json.dumps(
            {"schema_version": 1, "max_concurrent_open": 2, "exceptions": [valid_waiver, second_waiver]},
            indent=2,
        ),
        encoding="utf-8",
    )
    eval_existing_unapproved = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        base_ref=existing_base_sha,
        repo_root=repo,
        approved=False,
        allow_initial_ledger=True,
    )
    assert not eval_existing_unapproved.ok
    assert any("--approved" in v for v in eval_existing_unapproved.violations)

    ledger_path.write_text(
        json.dumps({"schema_version": 99, "exceptions": "corrupt"}, indent=2),
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "policy/exceptions.json"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "malformed base ledger"], check=True, capture_output=True)
    malformed_base_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()

    ledger_path.write_text(
        json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": []}, indent=2),
        encoding="utf-8",
    )
    eval_repair = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        base_ref=malformed_base_sha,
        repo_root=repo,
        approved=False,
        allow_initial_ledger=True,
    )
    assert eval_repair.ok, eval_repair.violations
    assert any(n.startswith(f"[BASE LEDGER CORRUPT] base({malformed_base_sha}):") for n in eval_repair.operator_notices)

    ledger_path.write_text(
        json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": [valid_waiver]}, indent=2),
        encoding="utf-8",
    )
    eval_repair_with_open = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        base_ref=malformed_base_sha,
        repo_root=repo,
        approved=False,
        allow_initial_ledger=True,
    )
    assert not eval_repair_with_open.ok
    assert any("--approved" in v for v in eval_repair_with_open.violations)


def test_kms_sign_ci_fail_closed_proof_path_and_skipped_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import Prehashed

    from tools.guardrails import kms_sign_ci

    priv = ec.generate_private_key(ec.SECP256R1())
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    pub_file = tmp_path / "test-pub.pem"
    pub_file.write_bytes(pub_pem)

    default_payload = json.loads(
        kms_sign_ci.build_attestation_payload(
            repo="example/repo",
            head_sha="a" * 40,
            run_id="100",
            key_version="projects/p/locations/global/keyRings/r/cryptoKeys/k/cryptoKeyVersions/1",
        ).decode("utf-8")
    )
    assert default_payload["skipped_checks"] == []

    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://oidc.example.test/tok")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "oidc-bearer-req")

    def fake_http_json(url, *, method="GET", headers=None, json_body=None, form_body=None, timeout=20.0):
        if url.startswith("https://oidc.example.test/tok"):
            return {"value": "jwt-oidc-123"}
        if url == "https://sts.googleapis.com/v1/token":
            return {"access_token": "sts-fed-tok"}
        if ":generateAccessToken" in url:
            return {"accessToken": "sa-kms-tok"}
        if ":asymmetricSign" in url:
            digest_raw = base64.b64decode(json_body["digest"]["sha256"])
            sig_der = priv.sign(digest_raw, ec.ECDSA(Prehashed(hashes.SHA256())))
            return {"signature": base64.b64encode(sig_der).decode("ascii")}
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(kms_sign_ci, "_http_json", fake_http_json)

    missing_proof = tmp_path / "missing-proof.json"
    with pytest.raises(ValueError, match="Proof path"):
        kms_sign_ci.sign_ci_attestation(
            out_dir=tmp_path / "out-missing",
            repo="example/repo",
            head_sha="a" * 40,
            run_id="101",
            wif_provider="projects/123/locations/global/workloadIdentityPools/p/providers/g",
            service_account="signer@example.test",
            key_version="projects/p/locations/global/keyRings/r/cryptoKeys/k/cryptoKeyVersions/1",
            proof_path=missing_proof,
            pubkey_path=pub_file,
        )

    real_proof = tmp_path / "real-proof.json"
    real_proof.write_text('{"status":"PASS"}\n', encoding="utf-8")
    link_proof = tmp_path / "link-proof.json"
    can_symlink = True
    try:
        link_proof.symlink_to(real_proof)
    except OSError:
        can_symlink = False
    if can_symlink:
        with pytest.raises(ValueError, match="Proof path"):
            kms_sign_ci.sign_ci_attestation(
                out_dir=tmp_path / "out-link",
                repo="example/repo",
                head_sha="a" * 40,
                run_id="102",
                wif_provider="projects/123/locations/global/workloadIdentityPools/p/providers/g",
                service_account="signer@example.test",
                key_version="projects/p/locations/global/keyRings/r/cryptoKeys/k/cryptoKeyVersions/1",
                proof_path=link_proof,
                pubkey_path=pub_file,
            )

    cli_out = tmp_path / "out-cli"
    rc = kms_sign_ci.main(
        [
            "--out-dir",
            str(cli_out),
            "--repo",
            "example/repo",
            "--head-sha",
            "b" * 40,
            "--run-id",
            "103",
            "--proof-path",
            str(real_proof),
            "--skipped-checks",
            " formal_sync , windows_portability ",
            "--skipped-checks",
            "windows_portability",
            "--wif-provider",
            "projects/123/locations/global/workloadIdentityPools/p/providers/g",
            "--service-account",
            "signer@example.test",
            "--key-version",
            "projects/p/locations/global/keyRings/r/cryptoKeys/k/cryptoKeyVersions/1",
            "--public-key",
            str(pub_file),
        ]
    )
    assert rc == 0
    att_doc = json.loads((cli_out / "guardrails-attestation.json").read_text(encoding="utf-8"))
    assert att_doc["skipped_checks"] == ["formal_sync", "windows_portability"]
    assert att_doc["proof_digest_sha256"] != ""


def test_win_compat_current_umask_and_windows_lockfileex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools.guardrails.formal_runner import check_statecharts

    if os.name != "nt":
        real_umask = os.umask(0o022)
        os.umask(real_umask)
        assert win_compat._current_umask() == real_umask
        assert check_statecharts._current_umask() == real_umask

        monkeypatch.setattr(win_compat.sys, "platform", "darwin")
        monkeypatch.setattr(win_compat, "_CACHED_UMASK", None)
        assert win_compat._current_umask() == real_umask
        assert win_compat._CACHED_UMASK == real_umask
        monkeypatch.undo()

    lock_target = tmp_path / "real_lock.txt"
    lock_target.write_text("0123456789", encoding="utf-8")
    with lock_target.open("r+b") as h1, lock_target.open("r+b") as h2:
        h1.seek(4)
        with win_compat.shared_file_lock(h1, exclusive=False, blocking=True):
            assert h1.tell() == 4
            with win_compat.shared_file_lock(h2, exclusive=False, blocking=True):
                assert h2.tell() == 0
            with pytest.raises(OSError):
                with win_compat.shared_file_lock(h2, exclusive=True, blocking=False):
                    pass
        assert h1.tell() == 4

    import ctypes
    import types

    calls: list[tuple[str, tuple[object, ...]]] = []
    fail_lock = {"value": False}

    class FakeKernel32:
        def __init__(self) -> None:
            def _lock_file_ex(handle, flags, reserved, low, high, overlapped_ref):
                ov = overlapped_ref._obj
                calls.append(
                    (
                        "LockFileEx",
                        (handle.value, flags, reserved, low, high, ov.Offset, ov.OffsetHigh),
                    )
                )
                return 0 if fail_lock["value"] else 1

            def _unlock_file_ex(handle, reserved, low, high, overlapped_ref):
                ov = overlapped_ref._obj
                calls.append(
                    (
                        "UnlockFileEx",
                        (handle.value, reserved, low, high, ov.Offset, ov.OffsetHigh),
                    )
                )
                return 1

            self.LockFileEx = _lock_file_ex
            self.UnlockFileEx = _unlock_file_ex

    fake_msvcrt = types.ModuleType("msvcrt")
    fake_msvcrt.get_osfhandle = lambda fd: 4321 + fd  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    monkeypatch.setattr(win_compat.os, "name", "nt")
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, use_last_error=False: FakeKernel32(), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 33, raising=False)
    monkeypatch.setattr(
        ctypes,
        "WinError",
        lambda code=0: PermissionError(13, f"lock error {code}"),
        raising=False,
    )

    win_file = tmp_path / "win_lock.txt"
    win_file.write_text("abcdef", encoding="utf-8")
    with win_file.open("r+b") as handle:
        handle.seek(3)
        expected_handle = 4321 + handle.fileno()

        for exclusive, blocking, expected_flags in (
            (False, True, 0),
            (False, False, 1),
            (True, True, 2),
            (True, False, 3),
        ):
            calls.clear()
            with win_compat.shared_file_lock(handle, exclusive=exclusive, blocking=blocking):
                assert handle.tell() == 3
            assert handle.tell() == 3
            assert calls == [
                ("LockFileEx", (expected_handle, expected_flags, 0, 1, 0, 0, 0)),
                ("UnlockFileEx", (expected_handle, 0, 1, 0, 0, 0)),
            ]

        calls.clear()
        fail_lock["value"] = True
        with pytest.raises(PermissionError, match="lock error 33"):
            with win_compat.shared_file_lock(handle, exclusive=True, blocking=False):
                pass
        assert calls == [("LockFileEx", (expected_handle, 3, 0, 1, 0, 0, 0))]


def test_policy_exceptions_fails_closed_when_git_show_or_ls_tree_fails_on_base_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo-git-fail"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.test"], check=True, capture_output=True)

    ledger_path = repo / "policy" / "exceptions.json"
    ledger_path.parent.mkdir(parents=True)
    base_doc = {"schema_version": 1, "max_concurrent_open": 2, "exceptions": []}
    ledger_path.write_text(json.dumps(base_doc, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "policy/exceptions.json"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "base ledger"], check=True, capture_output=True)
    base_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()

    now = datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)
    head_doc = {
        "schema_version": 1,
        "max_concurrent_open": 2,
        "exceptions": [
            {
                "id": "EXC-UNAPPROVED-1",
                "scope": "scripts/package-plugin.sh",
                "check": "package-plugin-agy-cli",
                "reason": "Must fail closed if base ledger read fails.",
                "owner_notified": True,
                "created_at": "2026-12-01T00:00:00Z",
                "expires_at": "2026-12-14T00:00:00Z",
                "rectification_plan": "Fix read.",
                "tracking_issue": "https://github.com/example-org/repo-git-fail/issues/1",
                "status": "open",
            }
        ],
    }
    ledger_path.write_text(json.dumps(head_doc, indent=2) + "\n", encoding="utf-8")

    real_run = subprocess.run
    mode = {"fail_cmd": "show"}

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 4 and cmd[0] == "git" and cmd[3] == mode["fail_cmd"]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=128,
                stdout="",
                stderr=f"fatal: simulated {mode['fail_cmd']} failure",
            )
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(policy_exceptions.subprocess, "run", fake_run)

    eval_show_fail = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        base_ref=base_sha,
        repo_root=repo,
        approved=False,
        allow_initial_ledger=True,
    )
    assert not eval_show_fail.ok
    assert any("failed reading base exceptions ledger" in v for v in eval_show_fail.violations)

    mode["fail_cmd"] = "ls-tree"
    eval_ls_fail = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        base_ref=base_sha,
        repo_root=repo,
        approved=False,
        allow_initial_ledger=True,
    )
    assert not eval_ls_fail.ok
    assert any("failed inspecting base ref" in v for v in eval_ls_fail.violations)


def test_policy_exceptions_rejects_symlinked_parent_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo-symlink-parent"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.test"], check=True, capture_output=True)

    ledger_path = repo / "policy" / "exceptions.json"
    ledger_path.parent.mkdir(parents=True)
    ledger_path.write_text(
        json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": []}, indent=2) + "\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "policy/exceptions.json"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "base ledger"], check=True, capture_output=True)
    base_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()

    now = datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)
    waiver_doc = {
        "schema_version": 1,
        "max_concurrent_open": 2,
        "exceptions": [
            {
                "id": "EXC-BYPASS-1",
                "scope": "scripts/package-plugin.sh",
                "check": "package-plugin-agy-cli",
                "reason": "Symlinked parent dir must never bypass --approved.",
                "owner_notified": True,
                "created_at": "2026-12-01T00:00:00Z",
                "expires_at": "2026-12-14T00:00:00Z",
                "rectification_plan": "Reject symlinked parents.",
                "tracking_issue": "https://github.com/example-org/repo-symlink-parent/issues/1",
                "status": "open",
            }
        ],
    }

    alt_dir = tmp_path / "alt_dir"
    alt_dir.mkdir()
    alt_ledger = alt_dir / "exceptions.json"
    alt_ledger.write_text(json.dumps(waiver_doc, indent=2) + "\n", encoding="utf-8")

    alt_in_repo = repo / "alt_policy"
    alt_in_repo.mkdir()
    (alt_in_repo / "exceptions.json").write_text(json.dumps(waiver_doc, indent=2) + "\n", encoding="utf-8")

    win_compat.rmtree_force(ledger_path.parent)
    try:
        ledger_path.parent.symlink_to(alt_dir, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation requires elevated privilege on this platform")

    eval_bypass = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        repo_root=repo,
        base_ref=base_sha,
        allow_initial_ledger=True,
    )
    assert not eval_bypass.ok
    assert eval_bypass.exceptions == ()
    assert any("symlink or junction" in v for v in eval_bypass.violations)

    assert (
        policy_exceptions.main(
            [
                "--file",
                str(ledger_path),
                "--repo-root",
                str(repo),
                "--base-ref",
                base_sha,
                "--allow-initial-ledger",
                "--now",
                "2026-12-10T00:00:00Z",
            ]
        )
        == 1
    )

    eval_no_base_with_root = policy_exceptions.evaluate_ledger(
        ledger_path, now=now, repo_root=repo
    )
    assert not eval_no_base_with_root.ok
    assert any("symlink or junction" in v for v in eval_no_base_with_root.violations)

    eval_no_base_no_root = policy_exceptions.evaluate_ledger(ledger_path, now=now)
    assert not eval_no_base_no_root.ok
    assert any("symlink or junction" in v for v in eval_no_base_no_root.violations)

    with pytest.raises(ValueError, match="symlink or junction"):
        policy_exceptions.load_ledger_file(ledger_path)

    win_compat.rmtree_force(ledger_path.parent)
    ledger_path.parent.symlink_to(alt_in_repo, target_is_directory=True)
    eval_in_repo_link = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        repo_root=repo,
        base_ref=base_sha,
        allow_initial_ledger=True,
    )
    assert not eval_in_repo_link.ok
    assert any("symlink or junction" in v for v in eval_in_repo_link.violations)

    eval_dotdot = policy_exceptions.evaluate_ledger(
        repo / "policy" / ".." / "alt_policy" / "exceptions.json",
        now=now,
        repo_root=repo,
        base_ref=base_sha,
        allow_initial_ledger=True,
    )
    assert not eval_dotdot.ok
    assert any(".." in v for v in eval_dotdot.violations)

    monkeypatch.chdir(repo)
    with pytest.raises(ValueError, match="symlink or junction"):
        policy_exceptions.load_ledger_file(Path("policy/exceptions.json"))
    eval_rel = policy_exceptions.evaluate_ledger(
        Path("policy/exceptions.json"),
        now=now,
        repo_root=Path("."),
        base_ref=base_sha,
        allow_initial_ledger=True,
    )
    assert not eval_rel.ok
    assert any("symlink or junction" in v for v in eval_rel.violations)

    assert isinstance(policy_exceptions.load_ledger_file(alt_ledger), dict)
    eval_outside_no_base = policy_exceptions.evaluate_ledger(
        alt_ledger, now=now, repo_root=repo
    )
    assert eval_outside_no_base.ok, eval_outside_no_base.violations

    eval_outside_with_base = policy_exceptions.evaluate_ledger(
        alt_ledger, now=now, repo_root=repo, base_ref=base_sha
    )
    assert not eval_outside_with_base.ok
    assert any("must reside inside --repo-root" in v for v in eval_outside_with_base.violations)

    # Symlinked ancestor above tempfile.gettempdir() (like macOS /var -> /private/var) must not false-positive
    fake_private_var = tmp_path / "fake-private-var"
    fake_tmp = fake_private_var / "T"
    fake_tmp.mkdir(parents=True)
    fake_var = tmp_path / "fake-var"
    fake_var.symlink_to(fake_private_var, target_is_directory=True)
    logical_tmp = fake_var / "T"
    monkeypatch.setattr(policy_exceptions.tempfile, "gettempdir", lambda: str(logical_tmp))

    logical_ledger = logical_tmp / "valid-ledger.json"
    logical_ledger.write_text(json.dumps(waiver_doc, indent=2) + "\n", encoding="utf-8")
    assert isinstance(policy_exceptions.load_ledger_file(logical_ledger), dict)
    assert isinstance(policy_exceptions.load_ledger_file(fake_tmp / "valid-ledger.json"), dict)

    mac_repo = logical_tmp / "mac-repo"
    (mac_repo / "policy").mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main", str(mac_repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(mac_repo), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(mac_repo), "config", "user.email", "test@example.test"], check=True, capture_output=True)
    (mac_repo / "policy" / "exceptions.json").write_text(
        json.dumps(waiver_doc, indent=2) + "\n", encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(mac_repo), "add", "policy/exceptions.json"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(mac_repo), "commit", "-m", "mac base"], check=True, capture_output=True)
    mac_sha = subprocess.run(
        ["git", "-C", str(mac_repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    eval_mac = policy_exceptions.evaluate_ledger(
        mac_repo / "policy" / "exceptions.json",
        now=now,
        repo_root=mac_repo.resolve(),
        base_ref=mac_sha,
    )
    assert eval_mac.ok, eval_mac.violations


def test_policy_exceptions_tracking_issue_schema_repo_uniqueness_and_legacy_backfill(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo-tracking"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.test"], check=True, capture_output=True)

    ledger_path = repo / "policy" / "exceptions.json"
    ledger_path.parent.mkdir(parents=True)
    now = datetime(2026, 12, 18, 0, 0, 0, tzinfo=timezone.utc)

    legacy_entry = {
        "id": "EXC-LEGACY-1",
        "scope": "scripts/package-plugin.sh",
        "check": "package-plugin-agy-cli",
        "reason": "Legacy pre-standard waiver.",
        "owner_notified": True,
        "created_at": "2026-12-17T00:00:00Z",
        "expires_at": "2026-12-28T00:00:00Z",
        "rectification_plan": "Install agy.",
        "status": "open",
    }
    ledger_path.write_text(
        json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": [legacy_entry]}, indent=2),
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "policy/exceptions.json"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "legacy base without tracking_issue"], check=True, capture_output=True)
    legacy_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()

    # HEAD missing tracking_issue must fail closed
    eval_missing = policy_exceptions.evaluate_ledger(ledger_path, now=now)
    assert not eval_missing.ok
    assert any("tracking_issue" in v and "policy-waiver" in v for v in eval_missing.violations)

    # Malformed URLs must fail closed
    for bad_url in (
        "",
        "#19",
        "http://github.com/example-org/demo/issues/19",
        "https://github.com/example-org/demo/pull/19",
        "https://github.com/example-org/demo/issues/0",
        "https://github.com/example-org/demo/issues/19/",
        "https://github.com/example-org/demo/issues/19?foo=1",
        "https://github.com/example-org/demo.git/issues/19",
        "https://gitlab.com/example-org/demo/issues/19",
    ):
        ledger_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "max_concurrent_open": 2,
                    "exceptions": [dict(legacy_entry, tracking_issue=bad_url)],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        ev_bad = policy_exceptions.evaluate_ledger(ledger_path, now=now)
        assert not ev_bad.ok, f"Expected failure for bad tracking_issue={bad_url!r}"
        assert any("tracking_issue" in v for v in ev_bad.violations)

    # Backfilling valid tracking_issue onto an unchanged legacy base waiver passes without --approved
    backfilled = dict(legacy_entry, tracking_issue="https://github.com/example-org/demo/issues/19")
    ledger_path.write_text(
        json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": [backfilled]}, indent=2),
        encoding="utf-8",
    )
    eval_backfill = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        base_ref=legacy_sha,
        repo_root=repo,
        approved=False,
        expected_repo="example-org/demo",
    )
    assert eval_backfill.ok, eval_backfill.violations
    assert any("issue=https://github.com/example-org/demo/issues/19" in n for n in eval_backfill.operator_notices)

    # Wrong repository rejected when --expected-repo is set
    eval_wrong_repo = policy_exceptions.evaluate_ledger(
        ledger_path, now=now, expected_repo="example-org/other-repo"
    )
    assert not eval_wrong_repo.ok
    assert any("!= expected 'example-org/other-repo'" in v for v in eval_wrong_repo.violations)

    # Invalid --expected-repo rejected
    eval_bad_expected = policy_exceptions.evaluate_ledger(
        ledger_path, now=now, expected_repo="not-a-repo"
    )
    assert not eval_bad_expected.ok
    assert any("--expected-repo" in v for v in eval_bad_expected.violations)

    # Two open waivers sharing one GitHub issue must be rejected (individual issue required)
    dup_entry = dict(backfilled, id="EXC-DUP-2")
    ledger_path.write_text(
        json.dumps(
            {"schema_version": 1, "max_concurrent_open": 2, "exceptions": [backfilled, dup_entry]},
            indent=2,
        ),
        encoding="utf-8",
    )
    eval_dup = policy_exceptions.evaluate_ledger(ledger_path, now=now)
    assert not eval_dup.ok
    assert any("individual GitHub issues" in v for v in eval_dup.violations)

    # Extending a legacy waiver while backfilling still requires --approved
    extended_backfill = dict(backfilled, expires_at="2026-12-30T00:00:00Z")
    ledger_path.write_text(
        json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": [extended_backfill]}, indent=2),
        encoding="utf-8",
    )
    eval_ext = policy_exceptions.evaluate_ledger(
        ledger_path, now=now, base_ref=legacy_sha, repo_root=repo, approved=False
    )
    assert not eval_ext.ok
    assert any("--approved" in v for v in eval_ext.violations)


def test_policy_exceptions_live_github_issue_verification_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger_path = tmp_path / "exceptions.json"
    now = datetime(2026, 12, 18, 0, 0, 0, tzinfo=timezone.utc)

    waiver = {
        "id": "EXC-LIVE-1",
        "scope": "scripts/package-plugin.sh",
        "check": "package-plugin-agy-cli",
        "reason": "Offline runner lacks agy CLI.",
        "owner_notified": True,
        "created_at": "2026-12-17T00:00:00Z",
        "expires_at": "2026-12-31T00:00:00Z",
        "rectification_plan": "Install agy CLI.",
        "tracking_issue": "https://github.com/example-org/demo/issues/19",
        "status": "open",
    }
    ledger_path.write_text(
        json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": [waiver]}, indent=2),
        encoding="utf-8",
    )

    def good_payload() -> dict[str, object]:
        return {
            "number": 19,
            "html_url": "https://github.com/example-org/demo/issues/19",
            "state": "open",
            "labels": [{"name": "policy-waiver"}],
            "milestone": {
                "title": "Policy Waivers (2026-12-31)",
                "state": "open",
                "due_on": "2026-12-31T00:00:00Z",
            },
        }

    ev_ok = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        expected_repo="example-org/demo",
        verify_github_issues=True,
        issue_fetcher=lambda _o, _r, _n: good_payload(),
    )
    assert ev_ok.ok, ev_ok.violations
    assert ev_ok.github_issues_verified is True
    assert len(ev_ok.verified_issues) == 1
    assert ev_ok.verified_issues[0].milestone_due_on == "2026-12-31T00:00:00Z"

    # Pull request payload rejected
    pr_payload = dict(good_payload(), pull_request={"url": "https://api.github.com/repos/example-org/demo/pulls/19"})
    ev_pr = policy_exceptions.evaluate_ledger(
        ledger_path, now=now, verify_github_issues=True, issue_fetcher=lambda _o, _r, _n: pr_payload
    )
    assert not ev_pr.ok and ev_pr.github_issues_verified is False
    assert any("Pull Request" in v for v in ev_pr.violations)

    # Closed issue rejected
    ev_closed = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        verify_github_issues=True,
        issue_fetcher=lambda _o, _r, _n: dict(good_payload(), state="closed"),
    )
    assert not ev_closed.ok and any("state 'closed'" in v for v in ev_closed.violations)

    # Transferred issue (html_url mismatch) rejected
    ev_transferred = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        verify_github_issues=True,
        issue_fetcher=lambda _o, _r, _n: dict(
            good_payload(), html_url="https://github.com/example-org/other/issues/19"
        ),
    )
    assert not ev_transferred.ok and any("different URL" in v for v in ev_transferred.violations)

    # Missing policy-waiver label rejected
    ev_no_label = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        verify_github_issues=True,
        issue_fetcher=lambda _o, _r, _n: dict(good_payload(), labels=[{"name": "bug"}]),
    )
    assert not ev_no_label.ok and any("missing required label 'policy-waiver'" in v for v in ev_no_label.violations)

    # Missing milestone rejected
    ev_no_ms = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        verify_github_issues=True,
        issue_fetcher=lambda _o, _r, _n: dict(good_payload(), milestone=None),
    )
    assert not ev_no_ms.ok and any("open milestone" in v for v in ev_no_ms.violations)

    # Closed milestone rejected
    ev_closed_ms = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        verify_github_issues=True,
        issue_fetcher=lambda _o, _r, _n: dict(
            good_payload(),
            milestone={"title": "Policy Waivers (2026-12-31)", "state": "closed", "due_on": "2026-12-31T00:00:00Z"},
        ),
    )
    assert not ev_closed_ms.ok and any("has state 'closed'" in v for v in ev_closed_ms.violations)

    # Milestone due date mismatch rejected
    ev_wrong_due = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        verify_github_issues=True,
        issue_fetcher=lambda _o, _r, _n: dict(
            good_payload(),
            milestone={"title": "Wrong Date", "state": "open", "due_on": "2026-12-30T00:00:00Z"},
        ),
    )
    assert not ev_wrong_due.ok and any("milestone due date 2026-12-30 != waiver expires_at date 2026-12-31" in v for v in ev_wrong_due.violations)

    # Missing token fails closed even on empty open_exceptions
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    empty_ledger = tmp_path / "empty-exceptions.json"
    empty_ledger.write_text(
        json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": []}, indent=2),
        encoding="utf-8",
    )
    ev_no_tok = policy_exceptions.evaluate_ledger(
        empty_ledger, now=now, verify_github_issues=True, github_token=""
    )
    assert not ev_no_tok.ok and any("GH_TOKEN or GITHUB_TOKEN" in v for v in ev_no_tok.violations)

    # Non-HTTPS API URL rejected
    ev_http = policy_exceptions.evaluate_ledger(
        empty_ledger,
        now=now,
        verify_github_issues=True,
        github_token="dummy",
        github_api_url="http://api.github.com",
    )
    assert not ev_http.ok and any("https://" in v for v in ev_http.violations)

    # Empty ledger with token passes live verification cleanly without network calls
    ev_empty_ok = policy_exceptions.evaluate_ledger(
        empty_ledger,
        now=now,
        verify_github_issues=True,
        github_token="dummy",
    )
    assert ev_empty_ok.ok and ev_empty_ok.github_issues_verified is True and ev_empty_ok.verified_issues == ()

    # Mismatched issue number rejected
    ev_bad_num = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        verify_github_issues=True,
        issue_fetcher=lambda _o, _r, _n: dict(good_payload(), number=99),
    )
    assert not ev_bad_num.ok and any("mismatched issue number" in v for v in ev_bad_num.violations)

    # Milestone missing due_on rejected
    ev_no_due = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        verify_github_issues=True,
        issue_fetcher=lambda _o, _r, _n: dict(
            good_payload(),
            milestone={"title": "No Due Date", "state": "open", "due_on": None},
        ),
    )
    assert not ev_no_due.ok and any("missing valid due_on" in v for v in ev_no_due.violations)

    # Empty required_label fails closed
    ev_empty_label = policy_exceptions.evaluate_ledger(
        ledger_path,
        now=now,
        verify_github_issues=True,
        required_label="   ",
        issue_fetcher=lambda _o, _r, _n: good_payload(),
    )
    assert not ev_empty_label.ok and any("--required-label" in v for v in ev_empty_label.violations)

    # Malformed github_api_url variants (userinfo, ;params, ?query, #fragment) rejected
    for bad_api_url in (
        "https://user:pass@api.github.com",
        "https://api.github.com/v3;params=1",
        "https://api.github.com?foo=bar",
        "https://api.github.com#frag",
    ):
        ev_bad_api = policy_exceptions.evaluate_ledger(
            empty_ledger,
            now=now,
            verify_github_issues=True,
            github_token="dummy",
            github_api_url=bad_api_url,
        )
        assert not ev_bad_api.ok, f"Expected failure for bad github_api_url={bad_api_url!r}"
        assert any("--github-api-url" in v for v in ev_bad_api.violations)

    # Schema failure with verify_github_issues=True must keep github_issues_verified=False even if open_items is empty
    broken_ledger = tmp_path / "broken-exceptions.json"
    broken_waiver = dict(waiver)
    del broken_waiver["tracking_issue"]
    broken_ledger.write_text(
        json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": [broken_waiver]}, indent=2),
        encoding="utf-8",
    )
    ev_broken = policy_exceptions.evaluate_ledger(
        broken_ledger,
        now=now,
        verify_github_issues=True,
        issue_fetcher=lambda _o, _r, _n: good_payload(),
    )
    assert not ev_broken.ok and ev_broken.github_issues_verified is False

    # Case-insensitive duplicate tracking_issue across open waivers rejected
    case_dup_ledger = tmp_path / "case-dup-exceptions.json"
    w2 = dict(waiver, id="EXC-LIVE-2", tracking_issue="https://github.com/Example-Org/Demo/issues/19")
    case_dup_ledger.write_text(
        json.dumps({"schema_version": 1, "max_concurrent_open": 2, "exceptions": [waiver, w2]}, indent=2),
        encoding="utf-8",
    )
    ev_case_dup = policy_exceptions.evaluate_ledger(case_dup_ledger, now=now)
    assert not ev_case_dup.ok and any("individual GitHub issues" in v for v in ev_case_dup.violations)


def test_fetch_github_issue_blocks_redirects_without_leaking_bearer_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import email.message
    import http.client
    import io
    import urllib.request
    import urllib.response

    seen_requests: list[tuple[str, str | None]] = []
    mode: dict[str, object] = {"kind": "ok"}

    def _make_resp(
        body: bytes, hdrs: email.message.Message, url: str, code: int, msg: str = "OK"
    ) -> urllib.response.addinfourl:
        resp = urllib.response.addinfourl(io.BytesIO(body), hdrs, url, code=code)
        resp.msg = msg  # type: ignore[attr-defined]
        return resp

    class FakeHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request):  # type: ignore[override]
            seen_requests.append((req.full_url, req.get_header("Authorization")))
            kind = mode["kind"]
            if kind == "ok":
                body = json.dumps({"number": 19, "state": "open"}).encode("utf-8")
                hdrs = email.message.Message()
                hdrs["Content-Type"] = "application/json"
                return _make_resp(body, hdrs, req.full_url, 200, "OK")
            if kind == "redirect":
                code = int(mode["code"])  # type: ignore[arg-type]
                hdrs = email.message.Message()
                hdrs["Location"] = str(mode["location"])
                return _make_resp(b"", hdrs, req.full_url, code, "Redirect")
            if kind == "http_404":
                hdrs = email.message.Message()
                return _make_resp(b"{}", hdrs, req.full_url, 404, "Not Found")
            if kind == "http_exc":
                raise http.client.RemoteDisconnected("simulated disconnect")
            if kind == "bad_json":
                hdrs = email.message.Message()
                return _make_resp(b"not-json", hdrs, req.full_url, 200, "OK")
            raise AssertionError(f"unexpected mode: {kind}")

    class FailIfPlainHTTPHit(urllib.request.HTTPHandler):
        def http_open(self, req: urllib.request.Request):  # type: ignore[override]
            seen_requests.append((req.full_url, req.get_header("Authorization")))
            raise AssertionError(f"Plain HTTP redirect target was contacted: {req.full_url}")

    real_build_opener = urllib.request.build_opener

    def patched_build_opener(*handlers: object):
        return real_build_opener(FakeHTTPSHandler(), FailIfPlainHTTPHit(), *handlers)

    monkeypatch.setattr(policy_exceptions.urllib.request, "build_opener", patched_build_opener)

    # 1. 200 OK returns decoded JSON with Bearer auth sent only to api.github.com
    res = policy_exceptions._fetch_github_issue(
        "example-org", "demo", 19, api_url="https://api.github.com", token="SYNTHETIC_TOKEN"
    )
    assert res == {"number": 19, "state": "open"}
    assert seen_requests == [
        ("https://api.github.com/repos/example-org/demo/issues/19", "Bearer SYNTHETIC_TOKEN")
    ]

    # 2. HTTP 301/302/303/307/308 redirects fail closed and NEVER contact the redirect target
    for code, target in (
        (301, "https://api.github.com/repos/other/repo/issues/99"),
        (302, "http://evil.example.test/steal"),
        (303, "https://evil.example.test/steal"),
        (307, "http://evil.example.test/steal"),
        (308, "https://evil.example.test/steal"),
    ):
        seen_requests.clear()
        mode.update({"kind": "redirect", "code": code, "location": target})
        with pytest.raises(ValueError, match=f"HTTP {code} redirect refused"):
            policy_exceptions._fetch_github_issue(
                "example-org", "demo", 19, api_url="https://api.github.com", token="SYNTHETIC_TOKEN"
            )
        assert len(seen_requests) == 1
        assert seen_requests[0][0] == "https://api.github.com/repos/example-org/demo/issues/19"

    # 3. HTTP 404, HTTPException, and invalid JSON fail closed cleanly as ValueError
    mode["kind"] = "http_404"
    with pytest.raises(ValueError, match="HTTP 404"):
        policy_exceptions._fetch_github_issue(
            "example-org", "demo", 19, api_url="https://api.github.com", token="SYNTHETIC_TOKEN"
        )

    mode["kind"] = "http_exc"
    with pytest.raises(ValueError, match="request failed"):
        policy_exceptions._fetch_github_issue(
            "example-org", "demo", 19, api_url="https://api.github.com", token="SYNTHETIC_TOKEN"
        )

    mode["kind"] = "bad_json"
    with pytest.raises(ValueError, match="invalid JSON"):
        policy_exceptions._fetch_github_issue(
            "example-org", "demo", 19, api_url="https://api.github.com", token="SYNTHETIC_TOKEN"
        )


def test_windows_portability_ast_flags_adhoc_isjunction_without_reparse_fallback() -> None:
    bad_code = (
        "import os\n"
        "def is_j(p):\n"
        "    fn = getattr(os.path, 'isjunction', None)\n"
        "    return bool(fn(p)) if callable(fn) else False\n"
        "def unrelated():\n"
        "    return getattr(os.lstat('.'), 'st_reparse_tag', 0)\n"
    )
    violations = windows_portability_ast.scan_source(bad_code, filename="legacy.py")
    adhoc = [v for v in violations if v.rule == "adhoc_isjunction"]
    assert len(adhoc) == 1
    assert "tools.guardrails.win_compat.is_link_or_junction" in adhoc[0].message

    good_code = (
        "import os\n"
        "def is_j(p):\n"
        "    fn = getattr(os.path, 'isjunction', None)\n"
        "    if callable(fn):\n"
        "        return bool(fn(p))\n"
        "    return getattr(os.lstat(p), 'st_reparse_tag', 0) == 0xA0000003\n"
    )
    assert [v for v in windows_portability_ast.scan_source(good_code, filename="ok.py") if v.rule == "adhoc_isjunction"] == []
    assert "formal" in windows_portability_ast.DEFAULT_ROOTS
    assert "tests" in windows_portability_ast.DEFAULT_ROOTS


def test_http_safe_and_ci_oidc_upload_block_redirects_and_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import email.message
    import io
    import json
    import stat
    import urllib.request
    import urllib.response

    from tools.guardrails import ci_oidc_upload, http_safe

    seen_urls: list[str] = []
    fake_jwt = "aaa.bbb.ccc"
    mode = {"kind": "ok", "code": 302}

    class FakeHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request):  # type: ignore[override]
            seen_urls.append(req.full_url)
            hdrs = email.message.Message()
            if mode["kind"] == "redirect":
                hdrs["Location"] = "https://evil.example.test/steal"
                resp = urllib.response.addinfourl(io.BytesIO(b""), hdrs, req.full_url, int(mode["code"]))
                resp.msg = "Redirect"  # type: ignore[attr-defined]
                return resp
            if mode["kind"] == "bad_jwt":
                resp = urllib.response.addinfourl(
                    io.BytesIO(json.dumps({"value": "not-a-jwt"}).encode("utf-8")), hdrs, req.full_url, 200
                )
                resp.msg = "OK"  # type: ignore[attr-defined]
                return resp
            resp = urllib.response.addinfourl(
                io.BytesIO(json.dumps({"value": fake_jwt}).encode("utf-8")), hdrs, req.full_url, 200
            )
            resp.msg = "OK"  # type: ignore[attr-defined]
            return resp

    real_build_opener = urllib.request.build_opener
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *handlers: real_build_opener(FakeHTTPSHandler(), *handlers),
    )

    out_hdr = tmp_path / "oidc.hdr"
    env = {
        "ACTIONS_ID_TOKEN_REQUEST_URL": "https://issuer.example.test/token?foo=1&audience=old",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "req-tok",
    }
    minted = ci_oidc_upload.mint_oidc_header(out_hdr, "demo-aud", environ=env)
    assert minted == fake_jwt
    assert seen_urls == ["https://issuer.example.test/token?foo=1&audience=demo-aud"]
    assert f"::add-mask::{fake_jwt}" in capsys.readouterr().out
    assert out_hdr.read_text(encoding="utf-8") == f"Authorization: Bearer {fake_jwt}\n"
    if os.name != "nt":
        assert stat.S_IMODE(out_hdr.stat().st_mode) == 0o600

    for code in (301, 302, 303, 307, 308):
        seen_urls.clear()
        mode.update({"kind": "redirect", "code": code})
        with pytest.raises(urllib.error.HTTPError, match=f"HTTP {code} redirect"):
            http_safe.urlopen_no_redirect(urllib.request.Request("https://issuer.example.test/token"))
        assert seen_urls == ["https://issuer.example.test/token"]

    mode["kind"] = "bad_jwt"
    with pytest.raises(RuntimeError, match="valid JWT"):
        ci_oidc_upload.mint_oidc_header(tmp_path / "bad.hdr", "demo-aud", environ=env)

    with pytest.raises(RuntimeError, match="invalid OIDC URL"):
        ci_oidc_upload.mint_oidc_header(
            tmp_path / "http.hdr",
            "demo-aud",
            environ={
                "ACTIONS_ID_TOKEN_REQUEST_URL": "http://issuer.example.test/token",
                "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "req-tok",
            },
        )

    mode["kind"] = "ok"
    real_target = tmp_path / "real.hdr"
    real_target.write_text("keep", encoding="utf-8")
    sym_out = tmp_path / "sym.hdr"
    try:
        os.symlink(real_target, sym_out)
    except (OSError, NotImplementedError):
        return
    with pytest.raises(RuntimeError, match="symlinked output path"):
        ci_oidc_upload.mint_oidc_header(sym_out, "demo-aud", environ=env)

    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    sym_parent = tmp_path / "sym_parent"
    os.symlink(real_dir, sym_parent)
    with pytest.raises(RuntimeError, match="symlinked parent directory"):
        ci_oidc_upload.mint_oidc_header(sym_parent / "oidc.hdr", "demo-aud", environ=env)
    with pytest.raises(RuntimeError, match="symlinked parent directory"):
        ci_oidc_upload.mint_oidc_header(
            sym_parent / "nested" / "oidc.hdr", "demo-aud", environ=env
        )

    assert len(tmp_path.parts) >= 3
    root_child = Path(tmp_path.anchor) / tmp_path.parts[1]
    real_is_link = ci_oidc_upload.is_link_or_junction

    def fake_root_child_symlink(path: Path | os.PathLike[str]) -> bool:
        return Path(path) == root_child or real_is_link(path)

    monkeypatch.setattr(ci_oidc_upload, "is_link_or_junction", fake_root_child_symlink)
    root_child_out = tmp_path / "allowed_under_root_child_sym.hdr"
    assert ci_oidc_upload.mint_oidc_header(root_child_out, "demo-aud", environ=env) == fake_jwt
    assert root_child_out.is_file()


def test_ci_oidc_workflows_and_pre_commit_invariants() -> None:
    import re

    wf_dir = REPO_ROOT / ".github" / "workflows"
    rw_workflows = sorted(wf_dir.glob("repowise-*.yml"))
    assert len(rw_workflows) >= 2
    for wf in rw_workflows:
        text = wf.read_text(encoding="utf-8")
        assert "urllib.request.urlopen" not in text, f"raw urlopen in {wf.name}"
        assert "tools/guardrails/ci_oidc_upload.py mint-oidc" in text, f"missing shared OIDC helper in {wf.name}"
        timeout_match = re.search(r"upload-(?:evidence|coverage):.*?timeout-minutes:\s*(\d+)", text, re.DOTALL)
        assert timeout_match is not None, f"missing timeout-minutes in {wf.name}"
        timeout_s = int(timeout_match.group(1)) * 60
        sleep_match = re.search(r"sleep\s+(\d+)", text)
        sleep_s = int(sleep_match.group(1)) if sleep_match else 0
        retries_match = re.search(r"MAX_RETRIES=(\d+)", text)
        if retries_match:
            max_retries = int(retries_match.group(1))
        else:
            loop_match = re.search(r"for attempt in ([0-9 ]+);", text)
            max_retries = len(loop_match.group(1).split()) - 1 if loop_match else 0
        assert max_retries * sleep_s < timeout_s, f"retry sleep budget exceeds timeout in {wf.name}"

    pre_commit = (REPO_ROOT / ".githooks" / "pre-commit").read_text(encoding="utf-8")
    rendered = bootstrap_guardrails._render_pre_commit_hook(
        ["tools", "scripts", "skills", ".agents", "formal", "tests"]
    )
    for content in (pre_commit, rendered):
        for token in (
            "formal tests",
            "scripts/check_upstream_purity.py",
            "--fail-on-skip",
            "scripts/verification_manifest.py",
            "--check",
            "Remediation:",
        ):
            assert token in content


