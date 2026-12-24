#!/usr/bin/env python3

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

_SCRIPTS_DIR_PATH = Path(__file__).resolve().parent
_SCRIPTS_DIR = str(_SCRIPTS_DIR_PATH)
REPO_ROOT = _SCRIPTS_DIR_PATH.parents[3]
_REPO_ROOT_STR = str(REPO_ROOT)
if _SCRIPTS_DIR in sys.path:
    sys.path.remove(_SCRIPTS_DIR)
sys.path.insert(0, _SCRIPTS_DIR)
if _REPO_ROOT_STR in sys.path:
    sys.path.remove(_REPO_ROOT_STR)
sys.path.insert(1, _REPO_ROOT_STR)

from tools.guardrails.win_compat import atomic_write_text as _atomic_write_text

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
    boot_appdata = boot_home / "AppData" / "Roaming"
    boot_localappdata = boot_home / "AppData" / "Local"
    boot_appdata.mkdir(parents=True, exist_ok=True)
    boot_localappdata.mkdir(parents=True, exist_ok=True)
    boot_env = dict(
        env,
        HOME=str(boot_home),
        USERPROFILE=str(boot_home),
        APPDATA=str(boot_appdata),
        LOCALAPPDATA=str(boot_localappdata),
    )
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
