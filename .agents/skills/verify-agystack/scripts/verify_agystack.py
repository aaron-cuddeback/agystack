#!/usr/bin/env python3
"""Offline behavioral verification harness for agystack."""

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
import zipfile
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
REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.guardrails.win_compat import (  # noqa: E402
    atomic_replace,
    is_link_or_junction,
    rmtree_force,
)

PY_NET_GUARD_CODE = """\
from __future__ import annotations

import os
import socket
import threading
import urllib.request

_GUARD_STATE = threading.local()
_UNIX_FAMILY = getattr(socket, "AF_UNIX", -1)


def _record_and_raise(api_name: str) -> None:
    if getattr(_GUARD_STATE, "blocking", False):
        raise RuntimeError(f"OFFLINE_NETWORK_TRAP: {api_name}")
    _GUARD_STATE.blocking = True
    try:
        log_path = os.environ.get("AGYSTACK_NET_ATTEMPTS_LOG", "").strip()
        if log_path:
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(f"{api_name}\\n")
        raise RuntimeError(f"OFFLINE_NETWORK_TRAP: {api_name}")
    finally:
        _GUARD_STATE.blocking = False


_orig_socket_connect = socket.socket.connect
_orig_socket_connect_ex = socket.socket.connect_ex
_orig_socket_sendto = socket.socket.sendto
_orig_socket_sendmsg = getattr(socket.socket, "sendmsg", None)


def _guarded_connect(self: socket.socket, address: object) -> None:
    if _UNIX_FAMILY < 0 or self.family != _UNIX_FAMILY:
        _record_and_raise(f"socket.connect({address!r})")
    _orig_socket_connect(self, address)


def _guarded_connect_ex(self: socket.socket, address: object) -> int:
    if _UNIX_FAMILY < 0 or self.family != _UNIX_FAMILY:
        _record_and_raise(f"socket.connect_ex({address!r})")
    return _orig_socket_connect_ex(self, address)


def _guarded_sendto(self: socket.socket, data: object, *args: object) -> int:
    if _UNIX_FAMILY < 0 or self.family != _UNIX_FAMILY:
        _record_and_raise("socket.sendto")
    return _orig_socket_sendto(self, data, *args)


def _guarded_sendmsg(self: socket.socket, *args: object, **kwargs: object) -> int:
    if _UNIX_FAMILY < 0 or self.family != _UNIX_FAMILY:
        _record_and_raise("socket.sendmsg")
    assert _orig_socket_sendmsg is not None
    return _orig_socket_sendmsg(self, *args, **kwargs)


def _guarded_create_connection(*_args: object, **_kwargs: object) -> socket.socket:
    _record_and_raise("socket.create_connection")
    raise RuntimeError("OFFLINE_NETWORK_TRAP: socket.create_connection")


def _guarded_getaddrinfo(*_args: object, **_kwargs: object) -> list[object]:
    _record_and_raise("socket.getaddrinfo")
    raise RuntimeError("OFFLINE_NETWORK_TRAP: socket.getaddrinfo")


def _guarded_getnameinfo(*_args: object, **_kwargs: object) -> tuple[str, str]:
    _record_and_raise("socket.getnameinfo")
    raise RuntimeError("OFFLINE_NETWORK_TRAP: socket.getnameinfo")


def _guarded_gethostbyname(*_args: object, **_kwargs: object) -> str:
    _record_and_raise("socket.gethostbyname")
    raise RuntimeError("OFFLINE_NETWORK_TRAP: socket.gethostbyname")


def _guarded_gethostbyname_ex(*_args: object, **_kwargs: object) -> tuple[str, list[str], list[str]]:
    _record_and_raise("socket.gethostbyname_ex")
    raise RuntimeError("OFFLINE_NETWORK_TRAP: socket.gethostbyname_ex")


def _guarded_gethostbyaddr(*_args: object, **_kwargs: object) -> tuple[str, list[str], list[str]]:
    _record_and_raise("socket.gethostbyaddr")
    raise RuntimeError("OFFLINE_NETWORK_TRAP: socket.gethostbyaddr")


def _guarded_getfqdn(*_args: object, **_kwargs: object) -> str:
    _record_and_raise("socket.getfqdn")
    raise RuntimeError("OFFLINE_NETWORK_TRAP: socket.getfqdn")


def _guarded_urlopen(*_args: object, **_kwargs: object) -> object:
    _record_and_raise("urllib.request.urlopen")
    raise RuntimeError("OFFLINE_NETWORK_TRAP: urllib.request.urlopen")


if not getattr(socket, "_agystack_net_guard_installed", False):
    socket.socket.connect = _guarded_connect
    socket.socket.connect_ex = _guarded_connect_ex
    socket.socket.sendto = _guarded_sendto
    if _orig_socket_sendmsg is not None:
        socket.socket.sendmsg = _guarded_sendmsg
    socket.create_connection = _guarded_create_connection
    socket.getaddrinfo = _guarded_getaddrinfo
    socket.getnameinfo = _guarded_getnameinfo
    socket.gethostbyname = _guarded_gethostbyname
    socket.gethostbyname_ex = _guarded_gethostbyname_ex
    socket.gethostbyaddr = _guarded_gethostbyaddr
    socket.getfqdn = _guarded_getfqdn
    urllib.request.urlopen = _guarded_urlopen
    setattr(socket, "_agystack_net_guard_installed", True)
"""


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


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()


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


def _ensure_net_guard(scratch_dir: Path) -> Path:
    guard_dir = scratch_dir / "py-net-guard"
    guard_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(guard_dir / "sitecustomize.py", PY_NET_GUARD_CODE)
    return guard_dir


def _guarded_env(
    guard_dir: Path,
    net_log: Path,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    for tok_key in (
        "CLOUDSDK_AUTH_ACCESS_TOKEN",
        "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE",
        "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
    ):
        env.pop(tok_key, None)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{guard_dir}{os.pathsep}{existing_pp}" if existing_pp else str(guard_dir)
    )
    env["AGYSTACK_NET_ATTEMPTS_LOG"] = str(net_log)
    env["CLOUDSDK_CORE_DISABLE_USAGE_REPORTING"] = "true"
    env["CLOUDSDK_COMPONENT_MANAGER_DISABLE_UPDATE_CHECK"] = "true"
    env["CLOUDSDK_CORE_CHECK_GCE_METADATA"] = "false"
    if extra:
        env.update(extra)
    return env


def _count_net_attempts(net_log: Path) -> int:
    if not net_log.is_file():
        return 0
    return sum(1 for line in net_log.read_text(encoding="utf-8").splitlines() if line.strip())


def _run(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )


def _resolve_pytest_cmd() -> list[str]:
    probe = _run([sys.executable, "-c", "import pytest"], cwd=REPO_ROOT)
    if probe.returncode == 0:
        return [sys.executable, "-m", "pytest"]
    for venv_py in (
        REPO_ROOT / ".venv" / "bin" / "python",
        REPO_ROOT / ".venv" / "Scripts" / "python.exe",
    ):
        if venv_py.is_file():
            venv_probe = _run([str(venv_py), "-c", "import pytest"], cwd=REPO_ROOT)
            if venv_probe.returncode == 0:
                return [str(venv_py), "-m", "pytest"]
    pytest_bin = shutil.which("pytest")
    if pytest_bin:
        return [pytest_bin]
    raise RuntimeError("pytest is not installed in active Python environment or on PATH")


_PYTEST_SUMMARY_LINE_RE = re.compile(
    r"^=+\s+(.+?)\s+in\s+[0-9]+(?:\.[0-9]+)?s(?:\s+\([^)]*\))?\s*=+$"
)


def _parse_pytest_counts(stdout_text: str) -> tuple[int, int, int, int, int]:
    summary_body: str | None = None
    for raw_line in reversed(stdout_text.splitlines()):
        match = _PYTEST_SUMMARY_LINE_RE.match(raw_line.strip())
        if match is not None:
            summary_body = match.group(1)
            break
    if summary_body is None:
        return 0, 0, 0, 0, 0

    def _extract(label: str) -> int:
        matches = re.findall(rf"\b(\d+)\s+{label}\b", summary_body)
        return sum(int(m) for m in matches)

    passed = _extract("passed")
    failed = _extract("failed") + _extract("error") + _extract("errors")
    skipped = _extract("skipped")
    xfail = _extract("xfailed")
    xpass = _extract("xpassed")
    return passed, failed, skipped, xfail, xpass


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


def _git_local(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    proc = _run(["git", "-C", str(repo), *args], cwd=repo, env=env)
    assert proc.returncode == 0, f"git {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}"
    return proc.stdout.strip()


def _commit_local(repo: Path, files: dict[str, str], msg: str, *, date: str | None = None) -> str:
    for rel, content in files.items():
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    _git_local(repo, "add", *files.keys())
    commit_env = dict(os.environ)
    if date:
        commit_env["GIT_AUTHOR_DATE"] = date
        commit_env["GIT_COMMITTER_DATE"] = date
    _git_local(repo, "-c", "commit.gpgsign=false", "commit", "-m", msg, env=commit_env)
    return _git_local(repo, "rev-parse", "HEAD")


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _validate_upstream_sync_workflow(wf_text: str) -> None:
    stack: list[tuple[int, str]] = []
    dry_run_default: str | None = None
    dry_run_env: str | None = None

    for raw_line in wf_text.splitlines():
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.lstrip(" ")
        if stripped.startswith("- "):
            continue
        if ":" not in stripped:
            continue
        key, raw_val = stripped.split(":", 1)
        key = key.strip()
        val = raw_val.strip()

        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = tuple(item[1] for item in stack) + (key,)

        if path == ("on", "workflow_dispatch", "inputs", "dry_run", "default"):
            dry_run_default = val.strip("'\"")
        elif len(path) == 4 and path[0] == "jobs" and path[2:] == ("env", "DRY_RUN"):
            dry_run_env = val.strip('"')

        if val == "":
            stack.append((indent, key))

    assert dry_run_default == "true", (
        f"upstream-sync.yml workflow_dispatch.inputs.dry_run.default must be 'true', got {dry_run_default!r}"
    )
    expected_expr = "${{ github.event_name == 'schedule' || inputs.dry_run != false }}"
    assert dry_run_env == expected_expr, (
        f"upstream-sync.yml jobs.*.env.DRY_RUN must be {expected_expr!r}, got {dry_run_env!r}"
    )


def _drive_upstream_sync_dryrun(
    scratch_sub: Path,
    guard_dir: Path,
    net_log: Path,
) -> tuple[int, dict[str, Any], dict[str, Any], str]:
    env = _guarded_env(guard_dir, net_log)
    lines: list[str] = []
    passed = 0

    wf_path = REPO_ROOT / ".github" / "workflows" / "upstream-sync.yml"
    wf_text = wf_path.read_text(encoding="utf-8")
    _validate_upstream_sync_workflow(wf_text)
    lines.append("[workflow] upstream-sync.yml cron DRY_RUN verified")
    passed += 1

    upstream_bare = scratch_sub / "upstream.git"
    upstream_work = scratch_sub / "upstream-work"
    pstack_work = scratch_sub / "pstack-work"
    fork_repo = scratch_sub / "fork"
    for p in (upstream_work, pstack_work):
        p.mkdir(parents=True, exist_ok=True)
        _git_local(p, "init", "-b", "main")
        _git_local(p, "config", "user.name", "Verify Sync")
        _git_local(p, "config", "user.email", "verify-sync@example.test")

    base_sha = _commit_local(
        upstream_work,
        {"README.md": "# agystack\n", "skills/statechart/SKILL.md": "base\n"},
        "chore: base",
    )
    _run(["git", "clone", "--bare", str(upstream_work), str(upstream_bare)], cwd=scratch_sub)
    _run(["git", "clone", "-o", "upstream", str(upstream_bare), str(fork_repo)], cwd=scratch_sub)
    _git_local(fork_repo, "config", "user.name", "Fork Operator")
    _git_local(fork_repo, "config", "user.email", "fork@example.test")

    pstack_base = _commit_local(
        pstack_work,
        {"pstack/skills/statechart/SKILL.md": "pstack base\n"},
        "chore(pstack): base (#100)",
        date="2026-11-01T00:00:00Z",
    )
    pstack_1389 = _commit_local(
        pstack_work,
        {"pstack/skills/statechart/SKILL.md": "pstack 1389\n"},
        "docs(pstack): tighten (#1389)",
        date="2026-11-10T00:00:00Z",
    )
    pstack_1450 = _commit_local(
        pstack_work,
        {"pstack/skills/new-skill/SKILL.md": "new skill\n"},
        "feat(pstack): add new-skill (#1450)",
        date="2026-11-15T00:00:00Z",
    )

    manifest_rel = ".agystack-sync/manifest.json"
    manifest_obj = {
        "schema_version": 1,
        "agystack_upstream": str(upstream_bare),
        "agystack_sha": base_sha,
        "pstack_upstream": str(pstack_work),
        "pstack_subdir": "pstack",
        "pstack_sha": pstack_base,
        "cooldown_days": 0,
        "ported_pstack_commits": [{"sha": pstack_1389, "pr": 1389, "status": "ported"}],
    }
    _commit_local(
        fork_repo,
        {manifest_rel: json.dumps(manifest_obj, indent=2) + "\n"},
        "chore(fork): init manifest",
    )
    _commit_local(
        fork_repo,
        {"skills/statechart/SKILL.md": "fork port 1389\n"},
        f"docs(statechart): port #1389\n\nUpstream-Pstack-Commit: {pstack_1389}\nUpstream-Pstack-PR: #1389\n",
    )
    _commit_local(
        fork_repo,
        {"skills/agystack/SKILL.md": "fork adapter\n"},
        "feat(adapter): local fork adapter edit",
    )

    up_1389 = _commit_local(
        upstream_work,
        {"skills/statechart/SKILL.md": "upstream 1389\n"},
        "docs(statechart): absorb pstack #1389 (#45)",
    )
    _git_local(upstream_work, "push", str(upstream_bare), "main:main")
    _git_local(fork_repo, "fetch", "upstream", "main")

    sync_script = str(REPO_ROOT / "scripts" / "upstream_sync.py")
    drift_res = _run(
        [
            sys.executable,
            sync_script,
            "detect-drift",
            "--manifest",
            manifest_rel,
            "--agystack-ref",
            "upstream/main",
            "--pstack-repo",
            str(pstack_work),
            "--pstack-ref",
            "HEAD",
            "--now",
            "2026-12-01T00:00:00Z",
            "--json",
            "--fail-on-drift",
        ],
        cwd=fork_repo,
        env=env,
    )
    assert drift_res.returncode == 1, drift_res.stdout + drift_res.stderr
    drift_doc = json.loads(drift_res.stdout)
    assert len(drift_doc["new_agystack_commits"]) == 1
    assert [c["sha"] for c in drift_doc["pending_pstack_commits"]] == [pstack_1450]
    lines.append(f"[detect-drift] drift_count={drift_doc['drift_count']}")
    passed += 1

    head_before_dry = _git_local(fork_repo, "rev-parse", "HEAD")
    manifest_before_dry = (fork_repo / manifest_rel).read_text(encoding="utf-8")
    dry_res = _run(
        [
            sys.executable,
            sync_script,
            "reconcile",
            "--manifest",
            manifest_rel,
            "--agystack-ref",
            "upstream/main",
            "--dry-run",
            "--json",
        ],
        cwd=fork_repo,
        env=env,
    )
    assert dry_res.returncode == 0, dry_res.stdout + dry_res.stderr
    dry_doc = json.loads(dry_res.stdout)
    assert dry_doc["changed"] is True and dry_doc["dry_run"] is True
    assert len(dry_doc["dropped_commits"]) == 1
    assert _git_local(fork_repo, "rev-parse", "HEAD") == head_before_dry
    assert (fork_repo / manifest_rel).read_text(encoding="utf-8") == manifest_before_dry
    lines.append("[reconcile --dry-run] non-mutating and flagged absorbed #1389")
    passed += 1

    rec_res = _run(
        [
            sys.executable,
            sync_script,
            "reconcile",
            "--manifest",
            manifest_rel,
            "--agystack-ref",
            "upstream/main",
            "--json",
        ],
        cwd=fork_repo,
        env=env,
    )
    assert rec_res.returncode == 0, rec_res.stdout + rec_res.stderr
    rec_doc = json.loads(rec_res.stdout)
    assert rec_doc["changed"] is True and rec_doc["agystack_sha"] == up_1389
    assert len(rec_doc["dropped_commits"]) == 1
    assert (fork_repo / "skills" / "statechart" / "SKILL.md").read_text(encoding="utf-8") == "upstream 1389\n"

    idem_res = _run(
        [
            sys.executable,
            sync_script,
            "reconcile",
            "--manifest",
            manifest_rel,
            "--agystack-ref",
            "upstream/main",
            "--json",
        ],
        cwd=fork_repo,
        env=env,
    )
    assert idem_res.returncode == 0, idem_res.stdout + idem_res.stderr
    assert json.loads(idem_res.stdout)["changed"] is False
    lines.append("[reconcile] absorbed drop + idempotent second pass OK")
    passed += 1

    hyg_dirty = _run(
        [sys.executable, sync_script, "verify-branch-hygiene", "--upstream-ref", "upstream/main"],
        cwd=fork_repo,
        env=env,
    )
    assert hyg_dirty.returncode == 1
    _git_local(fork_repo, "checkout", "-b", "port/clean", "upstream/main")
    _commit_local(fork_repo, {"skills/new-skill/SKILL.md": "clean port\n"}, "feat(skills): clean port")
    hyg_clean = _run(
        [sys.executable, sync_script, "verify-branch-hygiene", "--upstream-ref", "upstream/main"],
        cwd=fork_repo,
        env=env,
    )
    assert hyg_clean.returncode == 0, hyg_clean.stderr
    lines.append("[verify-branch-hygiene] dirty=1 clean=0 OK")
    passed += 1

    user_visible = {
        "workflow_cron_dry_run_enforced": True,
        "drift_count": drift_doc["drift_count"],
        "dry_run_changed": dry_doc["changed"],
        "reconcile_dropped": len(rec_doc["dropped_commits"]),
        "reconcile_idempotent": True,
    }
    side_effects = {
        "fork_repo": str(fork_repo),
        "updated_agystack_sha": up_1389,
        "kept_commits": len(rec_doc["kept_commits"]),
    }
    return passed, user_visible, side_effects, "\n".join(lines) + "\n"


def _drive_runtime_and_model_policy(
    scratch_sub: Path,
    guard_dir: Path,
    net_log: Path,
) -> tuple[int, dict[str, Any], dict[str, Any], str]:
    env = _guarded_env(guard_dir, net_log)
    setup_script = str(REPO_ROOT / "skills" / "setup-agystack" / "scripts" / "setup_runtime.py")
    hook_script = str(REPO_ROOT / "skills" / "setup-agystack" / "scripts" / "pre_tool_model_policy.py")
    eval_script = str(REPO_ROOT / "scripts" / "overlay_eval_runner.py")
    lines: list[str] = []
    passed = 0

    doc_res = _run([sys.executable, setup_script, "--doctor"], cwd=REPO_ROOT, env=env)
    assert doc_res.returncode == 0, doc_res.stdout + doc_res.stderr
    doc_json = json.loads(doc_res.stdout)
    assert doc_json["status"] == "OK"
    lines.append("[setup_runtime --doctor] status=OK")
    passed += 1

    univ_path = scratch_sub / "universal-models.md"
    casc_path = scratch_sub / "cascaded-models.md"
    for preset, out_path in (("universal", univ_path), ("cascaded", casc_path)):
        p_res = _run(
            [sys.executable, setup_script, "--preset", preset, "--models-output", str(out_path)],
            cwd=REPO_ROOT,
            env=env,
        )
        assert p_res.returncode == 0, p_res.stdout + p_res.stderr
        assert json.loads(p_res.stdout)["ok"] is True

    res_inv = _run(
        [
            sys.executable,
            setup_script,
            "--resolve-models",
            "--surface",
            "invoke_subagent",
            "--role",
            "interrogate reviewers",
            "--models-config",
            str(casc_path),
        ],
        cwd=REPO_ROOT,
        env=env,
    )
    assert res_inv.returncode == 0, res_inv.stdout + res_inv.stderr
    assert json.loads(res_inv.stdout)["resolved"] == ["pro", "pro", "flash"]

    res_cs = _run(
        [
            sys.executable,
            setup_script,
            "--resolve-models",
            "--surface",
            "cloud_swarm",
            "--role",
            "swarm workers",
            "--models-config",
            str(casc_path),
        ],
        cwd=REPO_ROOT,
        env=env,
    )
    assert res_cs.returncode == 0 and json.loads(res_cs.stdout)["resolved"] == ["gemini-helium"]

    res_ns = _run(
        [
            sys.executable,
            setup_script,
            "--resolve-models",
            "--surface",
            "native_swarm",
            "--role",
            "swarm workers",
            "--models-config",
            str(casc_path),
        ],
        cwd=REPO_ROOT,
        env=env,
    )
    assert res_ns.returncode == 0 and json.loads(res_ns.stdout)["resolved"] == ["gemini-helium-medium"]
    lines.append("[setup_runtime] presets + cross-surface model resolution OK")
    passed += 1

    # Verify idempotent --bootstrap-local and SessionStart drift hook in isolated HOME
    boot_home = casc_path.parent / "boot_home"
    boot_home.mkdir(parents=True, exist_ok=True)
    for run_idx in range(2):
        boot_res = _run(
            [
                sys.executable,
                setup_script,
                "--bootstrap-local",
                "--home",
                str(boot_home),
            ],
            cwd=REPO_ROOT,
            env=env,
        )
        assert boot_res.returncode == 0, f"bootstrap run {run_idx + 1} failed: {boot_res.stderr}"
        boot_payload = json.loads(boot_res.stdout)
        assert boot_payload.get("ok") is True
    drift_script = str(REPO_ROOT / "skills/setup-agystack/scripts/session_start_drift_check.py")
    boot_env = dict(env, HOME=str(boot_home))
    drift_ok = _run(
        [sys.executable, drift_script],
        cwd=boot_home,
        env=boot_env,
        stdin_text=json.dumps({"cwd": str(boot_home), "hookEventName": "SessionStart"}),
    )
    assert drift_ok.returncode == 0 and json.loads(drift_ok.stdout) == {}
    lines.append("[setup_runtime] --bootstrap-local idempotent + SessionStart drift hook OK")
    passed += 1

    hook_env = dict(env, AGYSTACK_MODELS_PATH=str(casc_path))
    hook_env.pop("AGYSTACK_ALLOW_INHERIT_FALLBACK", None)

    raw_deny = _run(
        [sys.executable, hook_script],
        cwd=REPO_ROOT,
        env=hook_env,
        stdin_text=json.dumps(
            {
                "toolCall": {
                    "name": "invoke_subagent",
                    "args": {
                        "Subagents": [
                            {
                                "TypeName": "self",
                                "Role": "Worker",
                                "Prompt": "work",
                                "Model": "gemini-4-neon-high",
                            }
                        ]
                    },
                }
            }
        ),
    )
    assert raw_deny.returncode == 0 and json.loads(raw_deny.stdout)["decision"] == "deny"

    drift_panel_payload = json.dumps(
        {
            "toolCall": {
                "name": "invoke_subagent",
                "args": {
                    "Subagents": [
                        {"TypeName": "self", "Role": "Adversarial Reviewer 1", "Prompt": "r1", "Model": "pro"},
                        {"TypeName": "self", "Role": "Adversarial Reviewer 2", "Prompt": "r2", "Model": "inherit"},
                        {"TypeName": "self", "Role": "Adversarial Reviewer 3", "Prompt": "r3", "Model": "flash"},
                    ]
                },
            }
        }
    )
    panel_deny = _run([sys.executable, hook_script], cwd=REPO_ROOT, env=hook_env, stdin_text=drift_panel_payload)
    assert panel_deny.returncode == 0 and json.loads(panel_deny.stdout)["decision"] == "deny"

    panel_allow = _run(
        [sys.executable, hook_script],
        cwd=REPO_ROOT,
        env=hook_env,
        stdin_text=json.dumps(
            {
                "toolCall": {
                    "name": "invoke_subagent",
                    "args": {
                        "Subagents": [
                            {"TypeName": "self", "Role": "Adversarial Reviewer 1", "Prompt": "r1", "Model": "pro"},
                            {"TypeName": "self", "Role": "Adversarial Reviewer 2", "Prompt": "r2", "Model": "pro"},
                            {"TypeName": "self", "Role": "Adversarial Reviewer 3", "Prompt": "r3", "Model": "flash"},
                        ]
                    },
                }
            }
        ),
    )
    assert panel_allow.returncode == 0 and json.loads(panel_allow.stdout) == {}

    fallback_allow = _run(
        [sys.executable, hook_script],
        cwd=REPO_ROOT,
        env=dict(hook_env, AGYSTACK_ALLOW_INHERIT_FALLBACK="1"),
        stdin_text=drift_panel_payload,
    )
    assert fallback_allow.returncode == 0 and json.loads(fallback_allow.stdout) == {}
    lines.append("[pre_tool_model_policy] raw deny, panel drift deny, compliant allow, fallback allow OK")
    passed += 1

    eval_help = _run([sys.executable, eval_script, "--help"], cwd=REPO_ROOT, env=env)
    assert eval_help.returncode == 0 and "extract-trace" in eval_help.stdout
    lines.append("[overlay_eval_runner] --help OK")
    passed += 1

    user_visible = {
        "doctor_status": doc_json["status"],
        "cascaded_interrogate_tiers": ["pro", "pro", "flash"],
        "hook_raw_model_denied": True,
        "hook_drifted_panel_denied": True,
        "hook_compliant_panel_allowed": True,
    }
    side_effects = {
        "universal_config": str(univ_path),
        "cascaded_config": str(casc_path),
    }
    return passed, user_visible, side_effects, "\n".join(lines) + "\n"


def _drive_cloud_swarm_simulation(
    scratch_sub: Path,
    guard_dir: Path,
    net_log: Path,
) -> tuple[int, dict[str, Any], dict[str, Any], str]:
    local_gcs = scratch_sub / "simulated_gcs"
    local_gcs.mkdir(parents=True, exist_ok=True)
    env = _guarded_env(
        guard_dir,
        net_log,
        extra={
            "STORAGE_MESSENGER_LOCAL_DIR": str(local_gcs),
            "GH_TOKEN": "fake-offline-token",
            "GEMINI_API_KEY": "fake-offline-key",
        },
    )
    scripts_dir = REPO_ROOT / "skills" / "cloud-swarm" / "scripts"
    lines: list[str] = []
    passed = 0

    sim_res = _run(
        [
            sys.executable,
            str(scripts_dir / "simulate_cloud_swarm.py"),
            "--skip-live-probe",
            "--tasks",
            "3",
        ],
        cwd=scratch_sub,
        env=env,
    )
    assert sim_res.returncode == 0, sim_res.stdout + sim_res.stderr
    slices_file = scratch_sub / ".slices" / "harvested_scores.json"
    assert slices_file.is_file()
    harvested = json.loads(slices_file.read_text(encoding="utf-8"))
    assert len(harvested) == 3 and all(item.get("status") == "PASS" for item in harvested)
    lines.append(f"[simulate_cloud_swarm] tasks=3 harvested={len(harvested)} PASS")
    passed += 1

    mailbox_probe = _run(
        [
            sys.executable,
            "-c",
            (
                "import json, sys; "
                f"sys.path.insert(0, {str(scripts_dir)!r}); "
                "from storage_messenger import PreconditionFailed, StorageMessenger\n"
                "class Blob:\n"
                "    def __init__(self, b, n): self.b, self.name = b, n\n"
                "    def exists(self): return self.name in self.b.objs\n"
                "    def upload_from_string(self, data, content_type='application/json', if_generation_match=None):\n"
                "        if self.b.inject and self.name.endswith('0001_steer.json'):\n"
                "            self.b.inject = False\n"
                "            self.b.objs[self.name] = '{\"seq\":1,\"status\":\"pending\",\"payload\":{\"instruction\":\"other\"}}'\n"
                "        if if_generation_match == 0 and self.name in self.b.objs:\n"
                "            raise PreconditionFailed('412 exists')\n"
                "        self.b.objs[self.name] = data\n"
                "        self.b.uploads.append((self.name, if_generation_match))\n"
                "    def download_as_text(self): return self.b.objs[self.name]\n"
                "    def delete(self): self.b.objs.pop(self.name, None)\n"
                "class Bucket:\n"
                "    def __init__(self): self.objs = {}; self.uploads = []; self.inject = True\n"
                "    def blob(self, n): return Blob(self, n)\n"
                "    def list_blobs(self, prefix=''): return [Blob(self, k) for k in sorted(self.objs) if k.startswith(prefix)]\n"
                "class Client:\n"
                "    def __init__(self): self.b = Bucket()\n"
                "    def bucket(self, _): return self.b\n"
                "c = Client()\n"
                "w = StorageMessenger('b', 's-1', task_index=0, is_worker=True, storage_client=c)\n"
                "o = StorageMessenger('b', 's-1', task_index=0, is_worker=False, storage_client=c)\n"
                "q = w.send_question('q1')\n"
                "assert len(o.list_pending_questions()) == 1\n"
                "o.send_reply(0, q.seq, 'r1')\n"
                "assert w.wait_for_reply(q.seq, timeout_seconds=1.0, poll_interval=0.01) == 'r1'\n"
                "s = o.send_steer(0, 'steer-after-race')\n"
                "assert s.seq == 2\n"
                "assert any(name.endswith('0002_steer.json') and igm == 0 for name, igm in c.b.uploads)\n"
                "steers = w.check_steer_instructions()\n"
                "assert [x.seq for x in steers] == [1, 2]\n"
                "w_restarted = StorageMessenger('b', 's-1', task_index=0, is_worker=True, storage_client=c)\n"
                "assert [x.seq for x in w_restarted.check_steer_instructions()] == [1, 2]\n"
                "for x in steers:\n"
                "    assert w_restarted.ack_steer_instruction(x.seq) is True\n"
                "w_after_ack = StorageMessenger('b', 's-1', task_index=0, is_worker=True, storage_client=c)\n"
                "assert w_after_ack.check_steer_instructions() == []\n"
                "print(json.dumps({'q_seq': q.seq, 'steer_seq': s.seq}))\n"
            ),
        ],
        cwd=scratch_sub,
        env=env,
    )
    assert mailbox_probe.returncode == 0, mailbox_probe.stdout + mailbox_probe.stderr
    lines.append(f"[storage_messenger] roundtrip+CAS retry OK: {mailbox_probe.stdout.strip()}")
    passed += 1

    manifest_file = scratch_sub / "manifest.json"
    gen_res = _run(
        [
            sys.executable,
            str(scripts_dir / "manifest_generator.py"),
            "slices",
            "--total-items",
            "6",
            "--num-slices",
            "2",
        ],
        cwd=scratch_sub,
        env=env,
    )
    assert gen_res.returncode == 0, gen_res.stderr
    manifest_file.write_text(gen_res.stdout, encoding="utf-8")

    disp_res = _run(
        [
            sys.executable,
            str(scripts_dir / "cloud_dispatch.py"),
            "--dry-run",
            "--runtime",
            "cloud-run",
            "--manifest",
            str(manifest_file),
            "--repo",
            "https://github.com/example/agystack.git",
            "--project",
            "example-proj",
            "--gcs-bucket",
            "example-bucket",
            "--session",
            "offline-sim",
        ],
        cwd=scratch_sub,
        env=env,
    )
    assert disp_res.returncode == 0, disp_res.stdout + disp_res.stderr
    disp_payload = json.loads(disp_res.stdout)
    assert disp_payload["tasks_count"] == 2
    assert disp_payload["runtime"] == "cloud-run"
    lines.append("[cloud_dispatch --dry-run --runtime cloud-run] tasks_count=2 OK")
    passed += 1

    # Also verify default --runtime auto routes 1-task <= 120s to local without gcloud
    auto_manifest = scratch_sub / "single_manifest.json"
    auto_manifest.write_text(json.dumps([{"type": "command", "command": "echo ok"}]), encoding="utf-8")
    auto_res = _run(
        [
            sys.executable,
            str(scripts_dir / "cloud_dispatch.py"),
            "--dry-run",
            "--manifest",
            str(auto_manifest),
            "--repo",
            "https://github.com/example/agystack.git",
            "--project",
            "example-proj",
            "--gcs-bucket",
            "example-bucket",
            "--session",
            "offline-auto",
        ],
        cwd=scratch_sub,
        env=env,
    )
    assert auto_res.returncode == 0, auto_res.stdout + auto_res.stderr
    auto_payload = json.loads(auto_res.stdout)
    assert auto_payload["runtime"] == "local"
    assert auto_payload["gcloud_command"] is None
    lines.append("[cloud_dispatch --dry-run auto] 1-task -> local OK")
    passed += 1

    # AST caller-path reachability gate: confirm production entrypoints import AND call wired modules
    import ast as _ast

    def _imports_and_calls(py_path: Path, module_name: str, attr_names: tuple[str, ...]) -> None:
        tree = _ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        imported = False
        called = False
        for node in _ast.walk(tree):
            if isinstance(node, _ast.Import) and any(a.name == module_name for a in node.names):
                imported = True
            elif isinstance(node, _ast.ImportFrom) and node.module == module_name:
                imported = True
            elif isinstance(node, _ast.Call):
                func = node.func
                if (
                    isinstance(func, _ast.Attribute)
                    and isinstance(func.value, _ast.Name)
                    and func.value.id == module_name
                    and func.attr in attr_names
                ):
                    called = True
        assert imported and called, f"{py_path.name} missing import/call for {module_name}.{attr_names}"

    _imports_and_calls(scripts_dir / "cloud_dispatch.py", "exec_router", ("route_workload",))
    _imports_and_calls(scripts_dir / "cloud_dispatch.py", "spot_runner", ("boot_spot_instance",))
    _imports_and_calls(
        scripts_dir / "cloud_worker.py",
        "action_cache",
        ("enforce_inner_loop_only", "build_action_key", "GCSActionCache"),
    )
    lines.append("[reachability AST] dispatch->{exec_router,spot_runner}, worker->{action_cache} OK")
    passed += 1

    router_res = _run(
        [
            sys.executable,
            str(scripts_dir / "exec_router.py"),
            "--workload-type",
            "monolithic",
            "--estimated-s",
            "400",
            "--repo-privacy",
            "zero-pii",
            "--json",
        ],
        cwd=scratch_sub,
        env=env,
    )
    assert router_res.returncode == 0, router_res.stdout + router_res.stderr
    router_payload = json.loads(router_res.stdout)
    assert router_payload["target"] == "spot" and router_payload["spot_only"] is True
    lines.append("[exec_router] monolithic 400s zero-pii -> spot OK")
    passed += 1

    spot_res = _run(
        [
            sys.executable,
            str(scripts_dir / "spot_runner.py"),
            "boot",
            "--project",
            "example-proj",
            "--instance",
            "offline-spot-dryrun",
            "--image",
            "agystack-spot-preview",
            "--dry-run",
        ],
        cwd=scratch_sub,
        env=env,
    )
    assert spot_res.returncode == 0, spot_res.stdout + spot_res.stderr
    spot_payload = json.loads(spot_res.stdout)
    assert spot_payload["ok"] is True and spot_payload["on_demand_fallback_attempted"] is False
    lines.append("[spot_runner --dry-run] spot-only failover config OK")
    passed += 1

    cas_dir = scratch_sub / "cas-sample"
    cas_dir.mkdir(parents=True, exist_ok=True)
    (cas_dir / "sample.py").write_text("x = 1\n", encoding="utf-8")
    cas_res = _run(
        [
            sys.executable,
            str(scripts_dir / "action_cache.py"),
            "--root",
            str(cas_dir),
            "key",
            "--",
            "pytest",
            "-q",
        ],
        cwd=scratch_sub,
        env=env,
    )
    assert cas_res.returncode == 0, cas_res.stdout + cas_res.stderr
    cas_payload = json.loads(cas_res.stdout)
    assert len(cas_payload["key"]) == 64
    lines.append(f"[action_cache key] sha256={cas_payload['key'][:12]} OK")
    passed += 1

    user_visible = {
        "simulated_tasks_passed": len(harvested),
        "mailbox_cas_retry_seq": json.loads(mailbox_probe.stdout)["steer_seq"],
        "dry_run_dispatch_tasks": disp_payload["tasks_count"],
        "router_monolithic_target": router_payload["target"],
        "spot_dry_run_ok": spot_payload["ok"],
        "action_cache_key_len": len(cas_payload["key"]),
    }
    side_effects = {
        "harvested_scores_path": str(slices_file),
        "local_gcs_dir": str(local_gcs),
    }
    return passed, user_visible, side_effects, "\n".join(lines) + "\n"


def _drive_plugin_packaging(
    scratch_sub: Path,
    guard_dir: Path,
    net_log: Path,
) -> tuple[int, dict[str, Any], dict[str, Any], str]:
    env = _guarded_env(guard_dir, net_log)
    pkg_script = str(REPO_ROOT / "scripts" / "package-plugin.sh")
    out_dir = scratch_sub / "pkg-out"
    lines: list[str] = []
    passed = 0

    pkg_res = _run(["bash", pkg_script, "--output-dir", str(out_dir)], cwd=REPO_ROOT, env=env)
    assert pkg_res.returncode == 0, pkg_res.stdout + pkg_res.stderr
    zips = sorted(out_dir.glob("*.zip"))
    assert len(zips) == 1, f"expected 1 archive in {out_dir}, got {zips}"
    archive = zips[0]
    lines.append(f"[package-plugin.sh] built {archive.name}")
    passed += 1

    with zipfile.ZipFile(archive) as zf:
        assert zf.testzip() is None, "corrupt entry in zip archive"
        names = set(zf.namelist())

    required = {
        "plugin.json",
        "README.md",
        "LICENSE",
        "agystack-models.md",
        "agystack-runtime.json.example",
        "hooks.json.example",
        "skills/poteto-mode/SKILL.md",
        "skills/setup-agystack/scripts/setup_runtime.py",
        "skills/cloud-swarm/scripts/storage_messenger.py",
        "skills/statechart/scripts/statechart",
        "skills/statechart/scripts/statechart.ts",
        "skills/statechart/scripts/pipeline.ts",
    }
    missing = sorted(required - names)
    assert not missing, f"archive missing required files: {missing}"
    passed += 1

    forbidden = [
        name
        for name in sorted(names)
        if name.startswith(".agents/")
        or name == ".agents"
        or name.startswith("formal/")
        or name == "formal"
        or name.startswith("tools/")
        or name == "tools"
        or name.startswith("policy/")
        or name == "policy"
        or name.startswith(".githooks/")
        or name == ".githooks"
        or name == ".agystack-cloud-policy.json"
        or name.endswith("/.agystack-cloud-policy.json")
        or name.endswith(".test.ts")
        or name.endswith(".test-helper.ts")
        or "__pycache__" in Path(name).parts
        or "node_modules" in Path(name).parts
        or any(
            Path(name).parts[idx : idx + 2] == ("scripts", "test")
            for idx in range(len(Path(name).parts) - 1)
        )
    ]
    assert not forbidden, f"archive contains forbidden entries: {forbidden[:10]}"
    lines.append(f"[zip-inspect] entries={len(names)} forbidden=0")
    passed += 1

    no_agy_path = os.pathsep.join(
        p for p in env.get("PATH", "").split(os.pathsep) if p and not (Path(p) / "agy").exists()
    )
    no_agy_env = dict(env)
    no_agy_env["PATH"] = no_agy_path
    fail_closed_res = _run(["bash", pkg_script, "--test"], cwd=REPO_ROOT, env=no_agy_env)
    assert fail_closed_res.returncode != 0, (
        "package-plugin.sh --test unexpectedly passed without agy or waiver"
    )
    lines.append(f"[package-plugin.sh --test without agy] fail-closed rc={fail_closed_res.returncode}")
    passed += 1

    now_utc = datetime.now(timezone.utc)
    temp_exc = scratch_sub / "temp-exceptions.json"
    _atomic_write_json(
        temp_exc,
        {
            "schema_version": 1,
            "max_concurrent_open": 2,
            "exceptions": [
                {
                    "id": "TEMP-AGY-001",
                    "scope": "scripts/package-plugin.sh",
                    "check": "package-plugin-agy-cli",
                    "reason": "Offline verification waiver test without agy CLI.",
                    "owner_notified": True,
                    "created_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "expires_at": datetime.fromtimestamp(
                        now_utc.timestamp() + 7 * 86400, tz=timezone.utc
                    ).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "rectification_plan": "Test with stub agy CLI.",
                    "tracking_issue": "https://github.com/aaron-cuddeback/agystack/issues/19",
                    "status": "open",
                }
            ],
        },
    )
    waiver_res = _run(
        [
            "bash",
            pkg_script,
            "--test",
            "--allow-missing-agy",
            "--exception-id",
            "TEMP-AGY-001",
            "--exceptions-file",
            str(temp_exc),
        ],
        cwd=REPO_ROOT,
        env=no_agy_env,
    )
    assert waiver_res.returncode == 0, waiver_res.stdout + waiver_res.stderr
    lines.append("[package-plugin.sh --test --allow-missing-agy] rc=0")
    passed += 1

    fake_bin = scratch_sub / "fake-bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    fake_agy = fake_bin / "agy"
    _atomic_write_text(fake_agy, "#!/bin/sh\nexit 0\n")
    if os.name != "nt":
        os.chmod(fake_agy, 0o755)
    stub_env = dict(env)
    stub_env["PATH"] = f"{fake_bin}{os.pathsep}{no_agy_path}"
    test_res = _run(["bash", pkg_script, "--test"], cwd=REPO_ROOT, env=stub_env)
    assert test_res.returncode == 0, test_res.stdout + test_res.stderr
    lines.append("[package-plugin.sh --test with agy] rc=0")
    passed += 1

    user_visible = {
        "archive_name": archive.name,
        "archive_entry_count": len(names),
        "forbidden_entries": 0,
        "fail_closed_missing_agy_rc": fail_closed_res.returncode,
        "waiver_test_rc": waiver_res.returncode,
        "package_test_rc": test_res.returncode,
    }
    side_effects = {
        "archive_path": str(archive),
        "archive_bytes": archive.stat().st_size,
    }
    return passed, user_visible, side_effects, "\n".join(lines) + "\n"


def _drive_guardrails_core(
    scratch_sub: Path,
    guard_dir: Path,
    net_log: Path,
) -> tuple[int, dict[str, Any], dict[str, Any], str]:
    env = _guarded_env(guard_dir, net_log)
    lines: list[str] = []
    passed = 0

    ast_res = _run(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "guardrails" / "windows_portability_ast.py"),
            "--repo-root",
            str(REPO_ROOT),
            "--roots",
            "tools/guardrails",
            ".agents/skills/verify-agystack/scripts",
            "--json",
        ],
        cwd=REPO_ROOT,
        env=env,
    )
    assert ast_res.returncode == 0, ast_res.stdout + ast_res.stderr
    ast_payload = json.loads(ast_res.stdout)
    assert ast_payload["ok"] is True and ast_payload["elapsed_ms"] < 2000.0
    lines.append(
        f"[windows_portability_ast] files={ast_payload['files_scanned']} ms={ast_payload['elapsed_ms']}"
    )
    passed += 1

    exc_res = _run(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "guardrails" / "policy_exceptions.py"),
            "--file",
            str(REPO_ROOT / "policy" / "exceptions.json"),
            "--now",
            "2026-12-20T00:00:00Z",
            "--json",
        ],
        cwd=REPO_ROOT,
        env=env,
    )
    assert exc_res.returncode == 0, exc_res.stdout + exc_res.stderr
    lines.append("[policy_exceptions] ok=True")
    passed += 1

    sync_res = _run(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "guardrails" / "formal_runner" / "sync_runners.py"),
            "--target-root",
            str(REPO_ROOT),
            "--check",
            "--json",
        ],
        cwd=REPO_ROOT,
        env=env,
    )
    assert sync_res.returncode == 0, sync_res.stdout + sync_res.stderr
    lines.append("[sync_runners --check] ok=True")
    passed += 1

    tsv_path = scratch_sub / "decisions.tsv"
    _atomic_write_text(
        tsv_path,
        "ts\tphase\tdecision\twhy\tevidence\tresult\n"
        "2026-12-17T00:00:00Z\tguard\tEnforce trail\tAuditability\treceipts/run.json\tpass\n",
    )
    trail_res = _run(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "guardrails" / "trail_validator.py"),
            "--tsv",
            str(tsv_path),
            "--check-receipts",
            "--json",
        ],
        cwd=REPO_ROOT,
        env=env,
    )
    assert trail_res.returncode == 0, trail_res.stdout + trail_res.stderr
    lines.append("[trail_validator] ok=True")
    passed += 1

    boot_repo = scratch_sub / "boot-repo"
    boot_repo.mkdir(parents=True, exist_ok=True)
    for idx in range(2):
        boot_res = _run(
            [
                sys.executable,
                str(REPO_ROOT / "tools" / "guardrails" / "bootstrap_guardrails.py"),
                "--repo-root",
                str(boot_repo),
                "--no-git-config",
                "--json",
            ],
            cwd=REPO_ROOT,
            env=env,
        )
        assert boot_res.returncode == 0, boot_res.stdout + boot_res.stderr
        boot_data = json.loads(boot_res.stdout)
        if idx == 1:
            assert boot_data["created"] == [] and boot_data["updated"] == []
    lines.append("[bootstrap_guardrails] idempotent=True")
    passed += 1

    wf_res = _run(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "guardrails" / "workflow_permissions_check.py"),
            "--repo-root",
            str(REPO_ROOT),
            "--reusable-workflow",
            str(REPO_ROOT / ".github" / "workflows" / "reusable-guardrails.yml"),
            "--json",
        ],
        cwd=REPO_ROOT,
        env=env,
    )
    assert wf_res.returncode == 0, wf_res.stdout + wf_res.stderr
    lines.append("[workflow_permissions_check] ok=True")
    passed += 1

    ledger_path = scratch_sub / "spend_ledger.json"
    l_init = _run(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "guardrails" / "spend_ledger.py"),
            "init",
            "--file",
            str(ledger_path),
            "--cap-usd",
            "10.0",
        ],
        cwd=REPO_ROOT,
        env=env,
    )
    assert l_init.returncode == 0, l_init.stdout + l_init.stderr
    l_rec = _run(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "guardrails" / "spend_ledger.py"),
            "record",
            "--file",
            str(ledger_path),
            "--id",
            "r1",
            "--category",
            "cloud-run",
            "--cost-usd",
            "0.25",
            "--description",
            "offline smoke",
        ],
        cwd=REPO_ROOT,
        env=env,
    )
    assert l_rec.returncode == 0, l_rec.stdout + l_rec.stderr
    l_sum = json.loads(l_rec.stdout)
    assert l_sum["total_spend_usd"] == 0.25 and l_sum["remaining_usd"] == 9.75
    lines.append("[spend_ledger] v2 record+summary OK")
    passed += 1

    rts_res = _run(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "guardrails" / "inner_loop_rts.py"),
            "--root",
            str(REPO_ROOT),
            "select",
            "--changed",
            "tools/guardrails/spend_ledger.py",
            "--json",
        ],
        cwd=REPO_ROOT,
        env=env,
    )
    assert rts_res.returncode == 0, rts_res.stdout + rts_res.stderr
    rts_data = json.loads(rts_res.stdout)
    assert isinstance(rts_data["selected_tests"], list) and rts_data["selected_tests"]
    lines.append("[inner_loop_rts] select OK")
    passed += 1

    pytest_cmd = _resolve_pytest_cmd()
    pytest_res = _run(
        [
            *pytest_cmd,
            "-v",
            str(REPO_ROOT / "tests" / "test_guardrails_tools.py"),
            str(REPO_ROOT / "tests" / "test_verify_agystack_env.py"),
            str(REPO_ROOT / "tests" / "test_hooks.py"),
        ],
        cwd=REPO_ROOT,
        env=env,
    )
    assert pytest_res.returncode == 0, pytest_res.stdout + pytest_res.stderr
    p_passed, p_failed, p_skipped, p_xfail, p_xpass = _parse_pytest_counts(pytest_res.stdout)
    assert p_passed > 0 and p_failed == 0 and p_skipped == 0 and p_xfail == 0 and p_xpass == 0, (
        pytest_res.stdout
    )
    lines.append(f"[pytest guardrails+hooks] passed={p_passed}")
    passed += p_passed

    bun_bin = shutil.which("bun")
    assert bun_bin is not None, "bun executable missing"
    watch_dir = REPO_ROOT / "skills" / "poteto-mode" / "scripts"
    tc_res = _run([bun_bin, "run", "typecheck"], cwd=watch_dir, env=env)
    assert tc_res.returncode == 0, tc_res.stdout + tc_res.stderr
    bt_res = _run([bun_bin, "test", "watch-pr/"], cwd=watch_dir, env=env)
    assert bt_res.returncode == 0, bt_res.stdout + bt_res.stderr
    lines.append("[watch-pr bun typecheck+test] rc=0")
    passed += 1

    user_visible = {
        "portability_files_scanned": ast_payload["files_scanned"],
        "portability_elapsed_ms": ast_payload["elapsed_ms"],
        "guardrail_pytest_passed": p_passed,
        "watch_pr_test_rc": bt_res.returncode,
    }
    side_effects = {
        "scratch_dir": str(scratch_sub),
        "bootstrap_repo": str(boot_repo),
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
