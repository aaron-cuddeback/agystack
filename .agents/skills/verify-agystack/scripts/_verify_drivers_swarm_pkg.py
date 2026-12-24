#!/usr/bin/env python3

from __future__ import annotations

import json
import os
import shutil
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCRIPTS_DIR_PATH = Path(__file__).resolve().parent
_SCRIPTS_DIR = str(_SCRIPTS_DIR_PATH)
_REPO_ROOT_STR = str(_SCRIPTS_DIR_PATH.parents[3])
if _SCRIPTS_DIR in sys.path:
    sys.path.remove(_SCRIPTS_DIR)
sys.path.insert(0, _SCRIPTS_DIR)
if _REPO_ROOT_STR in sys.path:
    sys.path.remove(_REPO_ROOT_STR)
sys.path.insert(1, _REPO_ROOT_STR)

from _verify_drivers_core import (
    REPO_ROOT,
    _guarded_env,
    _parse_pytest_counts,
    _resolve_pytest_cmd,
    _run,
)
from tools.guardrails.win_compat import atomic_write_text as _atomic_write_text


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(target, json.dumps(payload, indent=2) + "\n")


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


def _resolve_bash_bin() -> str:
    bash_bin = shutil.which("bash")
    if bash_bin is None:
        raise RuntimeError("bash not found on PATH for package-plugin.sh")
    return bash_bin


def _drive_plugin_packaging(
    scratch_sub: Path,
    guard_dir: Path,
    net_log: Path,
) -> tuple[int, dict[str, Any], dict[str, Any], str]:
    env = _guarded_env(guard_dir, net_log)
    bash_bin = _resolve_bash_bin()
    pkg_script = str(REPO_ROOT / "scripts" / "package-plugin.sh")
    out_dir = scratch_sub / "pkg-out"
    lines: list[str] = []
    passed = 0

    pkg_res = _run([bash_bin, pkg_script, "--output-dir", str(out_dir)], cwd=REPO_ROOT, env=env)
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
    fail_closed_res = _run([bash_bin, pkg_script, "--test"], cwd=REPO_ROOT, env=no_agy_env)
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
            bash_bin,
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
    test_res = _run([bash_bin, pkg_script, "--test"], cwd=REPO_ROOT, env=stub_env)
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
