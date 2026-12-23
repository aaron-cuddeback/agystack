from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CLOUD_SCRIPTS = REPO_ROOT / "skills" / "cloud-swarm" / "scripts"
SETUP_SCRIPTS = REPO_ROOT / "skills" / "setup-agystack" / "scripts"
for p in (str(REPO_ROOT), str(CLOUD_SCRIPTS), str(SETUP_SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import action_cache
import cloud_dispatch
import cloud_worker
import session_start_drift_check
import setup_runtime
import spot_runner
from tools.guardrails import inner_loop_rts, spend_ledger, workflow_permissions_check
from tools.guardrails.formal_runner import sync_runners


def test_spend_ledger_v2_lifecycle_and_shadow_rejection(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.json"
    spend_ledger.init_ledger(ledger, cap_usd=10.0)
    s1 = spend_ledger.record_run(
        ledger,
        run_id="run-1",
        category="cloud-run",
        cost_usd=1.25,
        description="smoke 1",
    )
    assert s1["total_spend_usd"] == 1.25
    assert s1["remaining_usd"] == 8.75
    s2 = spend_ledger.record_run(
        ledger,
        run_id="run-2",
        category="spot",
        cost_usd=0.5,
        description="spot smoke",
    )
    assert s2["total_spend_usd"] == 1.75
    assert s2["by_category"] == {"cloud-run": 1.25, "spot": 0.5}

    with pytest.raises(ValueError, match="duplicate run id"):
        spend_ledger.record_run(
            ledger,
            run_id="run-1",
            category="spot",
            cost_usd=0.1,
            description="dup",
        )

    doc = json.loads(ledger.read_text(encoding="utf-8"))
    doc["vertex_baseline_est_usd"] = 7.5
    ok, errs = spend_ledger.validate_ledger(doc)
    assert not ok
    assert any("shadow summary key" in e for e in errs)

    doc.pop("vertex_baseline_est_usd")
    doc["total_spend_usd"] = 999.0
    ok2, errs2 = spend_ledger.validate_ledger(doc)
    assert not ok2
    assert any("shadow summary key" in e for e in errs2)


def test_workflow_permissions_check_detects_missing_issues_read(tmp_path: Path) -> None:
    reusable = REPO_ROOT / ".github" / "workflows" / "reusable-guardrails.yml"
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)

    (wf_dir / "ci.yml").write_text(
        "name: CI\n"
        "permissions:\n"
        "  contents: read\n"
        "jobs:\n"
        "  guardrails:\n"
        "    uses: aaron-cuddeback/agystack/.github/workflows/reusable-guardrails.yml@deadbeef\n",
        encoding="utf-8",
    )
    bad = workflow_permissions_check.check_caller_workflows(tmp_path, reusable_workflow=reusable)
    assert bad["ok"] is False
    viols = bad["violations"]
    assert isinstance(viols, list) and any(v["permission"] == "issues" for v in viols)

    (wf_dir / "ci.yml").write_text(
        "name: CI\n"
        "permissions:\n"
        "  contents: read\n"
        "jobs:\n"
        "  guardrails:\n"
        "    permissions:\n"
        "      contents: read\n"
        "      issues: read\n"
        "      id-token: write\n"
        "    uses: aaron-cuddeback/agystack/.github/workflows/reusable-guardrails.yml@deadbeef\n",
        encoding="utf-8",
    )
    good = workflow_permissions_check.check_caller_workflows(tmp_path, reusable_workflow=reusable)
    assert good["ok"] is True

    # Current repo caller workflow passes cleanly.
    live = workflow_permissions_check.check_caller_workflows(REPO_ROOT, reusable_workflow=reusable)
    assert live["ok"] is True and live["checked_callers"]


def test_canonical_inner_loop_rts_and_sync_runners_include_rts(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / ".quarantine").mkdir()
    (tmp_path / ".quarantine" / "ignored.py").write_text("BAD = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_helper.py").write_text(
        "from src.helper import VALUE\n\nDOC_REF = 'GUIDE.md'\n\ndef test_ok():\n    assert VALUE == 1\n",
        encoding="utf-8",
    )
    (tmp_path / "GUIDE.md").write_text("# guide\n", encoding="utf-8")

    discovered = inner_loop_rts.discover_source_files(tmp_path)
    assert "src/helper.py" in discovered
    assert not any(".quarantine" in p for p in discovered)

    plan_doc = inner_loop_rts.select_tests_for_changes(tmp_path, ["GUIDE.md"], environ={})
    assert plan_doc.fallback_full_suite is False
    assert plan_doc.selected_tests == ("tests/test_helper.py",)

    plan_ci = inner_loop_rts.select_tests_for_changes(tmp_path, ["src/helper.py"], environ={"CI": "true"})
    assert plan_ci.fallback_full_suite is True

    # sync_runners --include-rts reports missing -> syncs -> match -> drifted.
    st_missing = sync_runners.check_or_sync_rts(target_root=tmp_path, sync=False)
    assert st_missing.status == "missing"
    st_synced = sync_runners.check_or_sync_rts(target_root=tmp_path, sync=True)
    assert st_synced.status == "match"
    (tmp_path / "scripts" / "inner_loop_rts.py").write_text("# drifted\n", encoding="utf-8")
    st_drifted = sync_runners.check_or_sync_rts(target_root=tmp_path, sync=False)
    assert st_drifted.status == "drifted"


def test_spot_runner_labels_residue_filter_and_job_startup_script(tmp_path: Path) -> None:
    cfg = spot_runner.SpotBootConfig(
        project_id="test-proj",
        instance_name="wavec-vm",
        image_name="wavec-img",
    )
    script_file = tmp_path / "startup.sh"
    script_file.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    cmd = spot_runner.build_spot_create_command(
        cfg, zone="us-central1-a", startup_script_file=script_file, gcloud_bin="gcloud"
    )
    assert "--labels=managed-by=agystack-spot-runner,spot-only=true,lifecycle=ephemeral" in cmd

    preview_img_cmd = spot_runner.build_image_create_command(
        "test-proj", "wavec-preview-img", "src", "us-central1-a", gcloud_bin="gcloud"
    )
    assert "--labels=managed-by=agystack-spot-runner,lifecycle=ephemeral" in preview_img_cmd

    prod_img_cmd = spot_runner.build_image_create_command(
        "test-proj",
        spot_runner.PRODUCTION_IMAGE_NAME,
        "src",
        "us-central1-a",
        allow_production_overwrite=True,
        gcloud_bin="gcloud",
    )
    assert "--labels=managed-by=agystack-spot-runner,lifecycle=persistent" in prod_img_cmd

    with pytest.raises(ValueError, match="invalid lifecycle"):
        spot_runner.build_image_create_command("test-proj", "img-a", "src", "us-central1-a", lifecycle="forever")

    seen_filters: list[str] = []

    def fake_audit(cmd_args: list[str]) -> subprocess.CompletedProcess[str]:
        flt = next((a for a in cmd_args if a.startswith("--filter=")), "")
        seen_filters.append(flt)
        if "images" in cmd_args and "NOT labels.lifecycle=persistent" not in flt:
            return subprocess.CompletedProcess(cmd_args, 0, json.dumps([{"name": "agystack-spot-c2d16-prod"}]), "")
        return subprocess.CompletedProcess(cmd_args, 0, "[]", "")

    res_default = spot_runner.audit_spot_residue("test-proj", run_cmd_fn=fake_audit, gcloud_bin="gcloud")
    assert res_default["clean"] is True and res_default["images"] == []
    assert any("NOT labels.lifecycle=persistent" in f for f in seen_filters)

    res_all = spot_runner.audit_spot_residue(
        "test-proj", include_persistent=True, run_cmd_fn=fake_audit, gcloud_bin="gcloud"
    )
    assert res_all["clean"] is False and res_all["images"] == ["agystack-spot-c2d16-prod"]

    tricky_cmd = "echo hello\nJOBENTRY\npytest -q"
    job_script = spot_runner.build_spot_job_startup_script(
        job_command=tricky_cmd,
        gcs_log_uri="gs://my-bkt/spot/run1/job.log",
    )
    assert "useradd -m -s /bin/bash" in job_script
    assert "-u 1000" not in job_script
    assert "chown agystack:agystack /run/agystack-last-activity" in job_script
    assert 'chown agystack:agystack "${BOOT_LOG_FILE}"' in job_script
    assert "systemd-run --unit=agystack-spot-job.service" in job_script
    assert "TimeoutStartSec=infinity" in job_script
    assert "KillMode=process" in job_script
    assert "trap flush_boot_logs ERR" in job_script
    assert "tee -a" not in job_script
    entry_part = job_script.split("cat >/usr/local/bin/agystack-spot-job-entry.sh <<'JOBENTRY'\n", 1)[1].split(
        "\nJOBENTRY\n", 1
    )[0]
    assert "JOBENTRY" not in entry_part
    assert "base64 -d" in entry_part
    assert "trap flush_spot_logs EXIT\n" in entry_part
    assert "EXIT ERR" not in entry_part
    assert "exec bash -lc" not in entry_part
    assert 'bash -lc "${DECODED_CMD}"' in entry_part
    assert "gs://my-bkt/spot/run1/job.log" in entry_part

    with pytest.raises(ValueError, match="invalid gcs_log_uri"):
        spot_runner.build_spot_job_startup_script(job_command="echo ok", gcs_log_uri="https://bad")
    with pytest.raises(ValueError, match="invalid mount_dir"):
        spot_runner.build_spot_job_startup_script(job_command="echo ok", mount_dir="\nJOBENTRY\n")
    with pytest.raises(ValueError, match="invalid lower_dir"):
        spot_runner.build_spot_job_startup_script(job_command="echo ok", lower_dir="/mnt/a\r/b")

    # Execute extracted entry script body under bash with temp paths + fake gcloud (POSIX only).
    if os.name == "posix":
        fake_bin = tmp_path / "fake_bin"
        fake_bin.mkdir()
        cp_calls = tmp_path / "cp_calls.log"
        fake_gcloud = fake_bin / "gcloud"
        fake_gcloud.write_text(
            f'#!/usr/bin/env bash\necho "$@" >> "{cp_calls.as_posix()}"\n',
            encoding="utf-8",
        )
        fake_gcloud.chmod(0o755)
        work_dir = tmp_path / "work"
        work_dir.mkdir()
        for label, cmd, expected_rc in (
            ("ok", "echo spot-ok-line", 0),
            ("fail", "echo spot-fail-line; exit 7", 7),
        ):
            act_file = tmp_path / f"act-{label}"
            log_file = tmp_path / f"job-{label}.log"
            act_file.touch()
            log_file.touch()
            cp_calls.write_text("", encoding="utf-8")
            raw_script = spot_runner.build_spot_job_startup_script(
                job_command=cmd,
                gcs_log_uri=f"gs://my-bkt/spot/{label}/job.log",
                mount_dir=str(work_dir),
            )
            extracted = raw_script.split("cat >/usr/local/bin/agystack-spot-job-entry.sh <<'JOBENTRY'\n", 1)[1].split(
                "\nJOBENTRY\n", 1
            )[0]
            sandbox_script = extracted.replace("/var/log/agystack-spot-job.log", str(log_file)).replace(
                "/run/agystack-last-activity", str(act_file)
            )
            sp = tmp_path / f"entry-{label}.sh"
            sp.write_text(sandbox_script + "\n", encoding="utf-8")
            env = dict(os.environ)
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            proc = subprocess.run(["bash", str(sp)], env=env, capture_output=True, text=True, check=False)
            assert proc.returncode == expected_rc, (label, proc.returncode, proc.stderr)
            assert f"spot-{label}-line" in log_file.read_text(encoding="utf-8")
            assert len(cp_calls.read_text(encoding="utf-8").splitlines()) == 1


def test_skills_parity_and_session_drift_detection(tmp_path: Path) -> None:
    src_root = tmp_path / "src_skills"
    dst_root = tmp_path / "installed_skills"
    skill_src = src_root / "aaron-mode"
    skill_dst = dst_root / "aaron-mode"
    skill_src.mkdir(parents=True)
    skill_dst.mkdir(parents=True)

    # Empty file_names: dropped by cloud save_skill must still pass parity.
    (skill_src / "SKILL.md").write_text(
        "---\nname: aaron-mode\nfile_names:\ndescription: test\n---\n\nBody.\n", encoding="utf-8"
    )
    (skill_dst / "SKILL.md").write_text("---\nname: aaron-mode\ndescription: test\n---\n\nBody.\n", encoding="utf-8")

    ok_res = setup_runtime.check_installed_skills_parity(
        skills_dir=dst_root, source_roots=[src_root], managed_skills=("aaron-mode",)
    )
    assert ok_res["ok"] is True

    # Stray bytecode fails parity.
    cache_dir = skill_src / "__pycache__"
    cache_dir.mkdir()
    (cache_dir / "x.cpython-312.pyc").write_bytes(b"pyc")
    pyc_res = setup_runtime.check_installed_skills_parity(
        skills_dir=dst_root, source_roots=[src_root], managed_skills=("aaron-mode",)
    )
    assert pyc_res["ok"] is False and pyc_res["bytecode"]
    (cache_dir / "x.cpython-312.pyc").unlink()
    cache_dir.rmdir()

    # Body drift fails parity and surfaces in evaluate_session_drift.
    (skill_dst / "SKILL.md").write_text("---\nname: aaron-mode\ndescription: test\n---\n\nDRIFTED.\n", encoding="utf-8")
    drift_res = setup_runtime.check_installed_skills_parity(
        skills_dir=dst_root, source_roots=[src_root], managed_skills=("aaron-mode",)
    )
    assert drift_res["ok"] is False and "aaron-mode:SKILL.md" in drift_res["drifted"]

    eval_out = session_start_drift_check.evaluate_session_drift(skills_dir=dst_root, skill_source_roots=[src_root])
    msg = eval_out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "installed skills parity drift" in msg


def test_cloud_dispatch_auto_routing_and_privacy_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    policy_path = tmp_path / ".agystack-cloud-policy.json"
    policy_path.write_text(
        json.dumps({"cloud_swarm_allowed": True, "privacy_tier": "zero-pii", "max_tasks": 16}),
        encoding="utf-8",
    )
    one_task = tmp_path / "one.json"
    one_task.write_text(json.dumps([{"type": "command", "command": "echo hi"}]), encoding="utf-8")
    four_tasks = tmp_path / "four.json"
    four_tasks.write_text(json.dumps([{"type": "command", "command": f"echo {i}"} for i in range(4)]), encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))

    # 1. Default --runtime auto routes 1-task <= 120s to local without invoking gcloud.
    out_local = io.StringIO()
    with (
        patch.object(
            sys,
            "argv",
            [
                "cloud_dispatch.py",
                "--dry-run",
                "--manifest",
                str(one_task),
                "--repo",
                "https://github.com/org/repo.git",
            ],
        ),
        patch("sys.stdout", out_local),
        patch("cloud_dispatch.subprocess.run", side_effect=AssertionError("gcloud must not run for local route")),
    ):
        cloud_dispatch.main()
    p_local = json.loads(out_local.getvalue())
    assert p_local["runtime"] == "local" and p_local["gcloud_command"] is None

    # 2. Default --runtime auto routes >= 4 tasks on zero-pii repo to cloud-run.
    out_cr = io.StringIO()
    with (
        patch.object(
            sys,
            "argv",
            [
                "cloud_dispatch.py",
                "--dry-run",
                "--manifest",
                str(four_tasks),
                "--repo",
                "https://github.com/org/repo.git",
                "--project",
                "proj-1",
                "--action-cache-bucket",
                "cache-bkt",
            ],
        ),
        patch.dict(os.environ, {"CI": "", "GITHUB_ACTIONS": "", "AGYSTACK_STRICT_UNCACHED": ""}, clear=False),
        patch("sys.stdout", out_cr),
    ):
        cloud_dispatch.main()
    p_cr = json.loads(out_cr.getvalue())
    assert p_cr["runtime"] == "cloud-run"
    assert p_cr["env_vars"]["AGYSTACK_ACTION_CACHE_BUCKET"] == "cache-bkt"

    # Under CI=true, AGYSTACK_ACTION_CACHE_BUCKET is NOT forwarded.
    out_ci = io.StringIO()
    with (
        patch.object(
            sys,
            "argv",
            [
                "cloud_dispatch.py",
                "--dry-run",
                "--manifest",
                str(four_tasks),
                "--repo",
                "https://github.com/org/repo.git",
                "--project",
                "proj-1",
                "--action-cache-bucket",
                "cache-bkt",
            ],
        ),
        patch.dict(os.environ, {"CI": "true"}, clear=False),
        patch("sys.stdout", out_ci),
    ):
        cloud_dispatch.main()
    p_ci = json.loads(out_ci.getvalue())
    assert "AGYSTACK_ACTION_CACHE_BUCKET" not in p_ci["env_vars"]

    # 3. Default --runtime auto routes monolithic > 120s on zero-pii to spot calling spot_runner.boot_spot_instance.
    out_spot = io.StringIO()
    fake_boot = spot_runner.SpotBootResult(
        ok=True,
        instance_name="agystack-spot-1",
        zone="us-central1-a",
        attempted_zones=("us-central1-a",),
        on_demand_fallback_attempted=False,
    )
    with (
        patch.object(
            sys,
            "argv",
            [
                "cloud_dispatch.py",
                "--dry-run",
                "--workload-kind",
                "monolithic",
                "--estimated-local-s",
                "300",
                "--manifest",
                str(one_task),
                "--repo",
                "https://github.com/org/repo.git",
                "--project",
                "proj-1",
            ],
        ),
        patch("spot_runner.boot_spot_instance", return_value=fake_boot) as m_boot,
        patch("sys.stdout", out_spot),
    ):
        cloud_dispatch.main()
    assert m_boot.call_count == 1
    assert json.loads(out_spot.getvalue())["runtime"] == "spot"

    # 4. Missing privacy_tier: auto falls back to local; explicit cloud-run fails closed.
    policy_path.write_text(json.dumps({"cloud_swarm_allowed": True}), encoding="utf-8")
    out_fb = io.StringIO()
    with (
        patch.object(
            sys,
            "argv",
            [
                "cloud_dispatch.py",
                "--dry-run",
                "--manifest",
                str(four_tasks),
                "--repo",
                "https://github.com/org/repo.git",
            ],
        ),
        patch("sys.stdout", out_fb),
    ):
        cloud_dispatch.main()
    assert json.loads(out_fb.getvalue())["runtime"] == "local"

    with patch.object(
        sys,
        "argv",
        [
            "cloud_dispatch.py",
            "--dry-run",
            "--runtime",
            "cloud-run",
            "--manifest",
            str(four_tasks),
            "--repo",
            "https://github.com/org/repo.git",
        ],
    ):
        with pytest.raises(SystemExit) as exc:
            cloud_dispatch.main()
        assert exc.value.code == 1

    # 5. cloud_swarm_allowed: false + restricted auto-falls back to local (exit 0); explicit cloud-run/spot fail closed (exit 1).
    policy_path.write_text(
        json.dumps({"cloud_swarm_allowed": False, "privacy_tier": "restricted"}),
        encoding="utf-8",
    )
    out_restr = io.StringIO()
    with (
        patch.object(
            sys,
            "argv",
            [
                "cloud_dispatch.py",
                "--dry-run",
                "--manifest",
                str(four_tasks),
                "--repo",
                "https://github.com/org/repo.git",
            ],
        ),
        patch("sys.stdout", out_restr),
    ):
        cloud_dispatch.main()
    p_restr = json.loads(out_restr.getvalue())
    assert p_restr["runtime"] == "local" and p_restr["route_decision"]["admitted"] is True

    for explicit_rt in ("cloud-run", "spot"):
        with patch.object(
            sys,
            "argv",
            [
                "cloud_dispatch.py",
                "--dry-run",
                "--runtime",
                explicit_rt,
                "--manifest",
                str(four_tasks),
                "--repo",
                "https://github.com/org/repo.git",
            ],
        ):
            with pytest.raises(SystemExit) as exc_r:
                cloud_dispatch.main()
            assert exc_r.value.code == 1


def test_cloud_worker_command_action_cache_hit_miss_ci_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setenv("CI", "")
    monkeypatch.setenv("GITHUB_ACTIONS", "")
    monkeypatch.setenv("AGYSTACK_STRICT_UNCACHED", "")
    monkeypatch.setenv("AGYSTACK_ACTION_CACHE_BUCKET", "test-cache-bkt")

    fake_cache = MagicMock()
    fake_cache.get.return_value = None
    fake_cache.put.return_value = "created"

    # Miss -> runs shell -> puts into cache.
    with (
        patch.object(action_cache, "GCSActionCache", return_value=fake_cache),
        patch.object(cloud_worker, "run_bounded_shell", return_value=(MagicMock(returncode=0), "ok-out\n")) as m_shell,
    ):
        st, out = cloud_worker.execute_task({"type": "command", "command": "echo hi"}, "echo hi", tmp_path, "", "")
    assert st == "PASS" and out == "ok-out\n"
    assert m_shell.call_count == 1
    assert fake_cache.put.call_count == 1

    # Hit -> skips shell completely.
    cached_obj = action_cache.make_result("k", 0, "from-cache\n", "", 0.2)
    fake_cache.get.return_value = cached_obj
    with (
        patch.object(action_cache, "GCSActionCache", return_value=fake_cache),
        patch.object(cloud_worker, "run_bounded_shell", side_effect=AssertionError("should hit cache")),
    ):
        st_hit, out_hit = cloud_worker.execute_task(
            {"type": "command", "command": "echo hi"}, "echo hi", tmp_path, "", ""
        )
    assert st_hit == "PASS" and out_hit == "from-cache\n"

    # Under CI=true -> bypasses cache and runs shell directly.
    monkeypatch.setenv("CI", "true")
    with (
        patch.object(action_cache, "GCSActionCache", side_effect=AssertionError("must bypass cache under CI")),
        patch.object(cloud_worker, "run_bounded_shell", return_value=(MagicMock(returncode=0), "uncached-ci\n")),
    ):
        st_ci, out_ci = cloud_worker.execute_task(
            {"type": "command", "command": "echo hi"}, "echo hi", tmp_path, "", ""
        )
    assert st_ci == "PASS" and out_ci == "uncached-ci\n"

    # Cache network error -> falls back gracefully to uncached execution.
    monkeypatch.setenv("CI", "")
    broken_cache = MagicMock()
    broken_cache.get.side_effect = urllib.error.URLError("down")
    with (
        patch.object(action_cache, "GCSActionCache", return_value=broken_cache),
        patch.object(cloud_worker, "run_bounded_shell", return_value=(MagicMock(returncode=0), "fallback-ok\n")),
    ):
        st_fb, out_fb = cloud_worker.execute_task(
            {"type": "command", "command": "echo hi"}, "echo hi", tmp_path, "", ""
        )
    assert st_fb == "PASS" and out_fb == "fallback-ok\n"


def test_spend_ledger_supersedes_excludes_prior_run_and_validates_target(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger_sup.json"
    spend_ledger.init_ledger(ledger, cap_usd=10.0)
    spend_ledger.record_run(
        ledger,
        run_id="r1",
        category="cloud_build",
        cost_usd=2.5,
        description="initial estimate",
        ts="2026-12-21T20:00:00Z",
    )
    summary = spend_ledger.record_run(
        ledger,
        run_id="r2",
        category="cloud_build",
        cost_usd=1.0,
        description="corrected invoice",
        ts="2026-12-21T20:05:00Z",
        supersedes="r1",
    )
    assert summary["run_count"] == 2
    assert summary["active_run_count"] == 1
    assert summary["total_spend_usd"] == 1.0
    assert summary["remaining_usd"] == 9.0
    assert summary["by_category"] == {"cloud_build": 1.0}

    bad_doc = json.loads(ledger.read_text(encoding="utf-8"))
    bad_doc["runs"].append(
        {
            "id": "r3",
            "ts": "2026-12-21T20:06:00Z",
            "category": "cloud_build",
            "cost_usd": 0.5,
            "description": "dangling supersede",
            "supersedes": "does-not-exist",
        }
    )
    ok, errors = spend_ledger.validate_ledger(bad_doc)
    assert ok is False
    assert any("unknown run id" in e for e in errors)


def test_skills_parity_handles_broken_symlink_and_crlf(tmp_path: Path) -> None:
    src_root = tmp_path / "src_skills"
    dst_root = tmp_path / "dst_skills"
    src = src_root / "aaron-mode"
    dst = dst_root / "aaron-mode"
    src.mkdir(parents=True)
    dst.mkdir(parents=True)
    (src / "SKILL.md").write_text("---\nname: aaron-mode\ndescription: ok\n---\n\nBody.\n", encoding="utf-8")
    (dst / "SKILL.md").write_text("---\nname: aaron-mode\ndescription: ok\n---\n\nBody.\n", encoding="utf-8")
    (src / "helper.py").write_bytes(b"def f():\n    return 1\n")
    (dst / "helper.py").write_bytes(b"def f():\r\n    return 1\r\n")

    crlf_res = setup_runtime.check_installed_skills_parity(
        skills_dir=dst_root, source_roots=[src_root], managed_skills=("aaron-mode",)
    )
    assert crlf_res["ok"] is True

    if os.name == "posix":
        (dst / "broken.py").symlink_to(tmp_path / "missing-target.py")
        broken_res = setup_runtime.check_installed_skills_parity(
            skills_dir=dst_root, source_roots=[src_root], managed_skills=("aaron-mode",)
        )
        assert broken_res["ok"] is False
        assert "aaron-mode/broken.py" in broken_res["symlinks"]


def test_cloud_dispatch_spot_joins_commands_and_rejects_agent_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".agystack-cloud-policy.json").write_text(
        json.dumps({"cloud_swarm_allowed": True, "privacy_tier": "zero-pii"}),
        encoding="utf-8",
    )
    multi = tmp_path / "multi.json"
    multi.write_text(
        json.dumps(
            [
                {"type": "command", "command": "echo first-step"},
                {"type": "command", "command": "echo second-step"},
            ]
        ),
        encoding="utf-8",
    )
    captured: list[dict[str, object]] = []

    def _fake_boot(cfg: spot_runner.SpotBootConfig, **kwargs: object) -> spot_runner.SpotBootResult:
        captured.append({"cfg": cfg, **kwargs})
        return spot_runner.SpotBootResult(
            ok=True,
            instance_name=cfg.instance_name,
            zone="us-central1-a",
            attempted_zones=("us-central1-a",),
            on_demand_fallback_attempted=False,
        )

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CLOUDSDK_AUTH_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDSDK_AUTH_ACCESS_TOKEN_FILE", raising=False)
    monkeypatch.setattr(spot_runner, "boot_spot_instance", _fake_boot)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cloud_dispatch.py",
            "--dry-run",
            "--runtime",
            "spot",
            "--manifest",
            str(multi),
            "--project",
            "test-proj",
            "--gcs-bucket",
            "test-bkt",
        ],
    )
    cloud_dispatch.main()
    assert len(captured) == 1
    assert captured[0]["job_command"] == "echo first-step\necho second-step"

    agent_manifest = tmp_path / "agent.json"
    agent_manifest.write_text(json.dumps([{"type": "agent", "brief": "edit code"}]), encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cloud_dispatch.py",
            "--dry-run",
            "--runtime",
            "spot",
            "--manifest",
            str(agent_manifest),
            "--project",
            "test-proj",
        ],
    )
    with pytest.raises(SystemExit) as exc_info:
        cloud_dispatch.main()
    assert exc_info.value.code == 1
    assert len(captured) == 1


def _clean_rts_cli_env() -> dict[str, str]:
    env = dict(os.environ)
    for var in ("CI", "GITHUB_ACTIONS", "AGYSTACK_STRICT_UNCACHED"):
        env.pop(var, None)
    return env


def test_inner_loop_rts_corrupt_index_fails_closed_via_cli(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text(
        "from pkg.mod import VALUE\n\ndef test_a():\n    assert VALUE == 1\n",
        encoding="utf-8",
    )
    (tmp_path / inner_loop_rts.DEFAULT_INDEX_REL).write_text("{corrupt", encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "guardrails" / "inner_loop_rts.py"),
            "--root",
            str(tmp_path),
            "select",
            "--changed",
            "pkg/mod.py",
            "--json",
        ],
        env=_clean_rts_cli_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["fallback_full_suite"] is True
    assert "Corrupt or unreadable RTS index" in payload["reason"]
    assert payload["selected_tests"] == ["tests/test_a.py"]


def test_inner_loop_rts_coverage_sqlite_corrupt_and_valid_selection(tmp_path: Path) -> None:
    import sqlite3

    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "mod.py").write_text("VALUE = 42\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text(
        "def test_fn():\n    assert True\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_b.py").write_text(
        "def test_other():\n    assert True\n",
        encoding="utf-8",
    )

    corrupt_db = tmp_path / "corrupt.coverage"
    corrupt_db.write_bytes(b"SQLite format 3\x00corrupt")
    proc_bad = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "guardrails" / "inner_loop_rts.py"),
            "--root",
            str(tmp_path),
            "--coverage-sqlite",
            str(corrupt_db),
            "select",
            "--changed",
            "pkg/mod.py",
            "--json",
        ],
        env=_clean_rts_cli_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode == 0, proc_bad.stdout + proc_bad.stderr
    bad_payload = json.loads(proc_bad.stdout)
    assert bad_payload["fallback_full_suite"] is True
    assert "Corrupt or unreadable coverage SQLite" in bad_payload["reason"]

    valid_db = tmp_path / "valid.coverage"
    conn = sqlite3.connect(str(valid_db))
    try:
        conn.executescript(
            """
            CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT);
            CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT);
            CREATE TABLE line_bits (file_id INTEGER, context_id INTEGER, numbits BLOB);
            """
        )
        conn.execute("INSERT INTO file (id, path) VALUES (1, 'pkg/mod.py')")
        conn.execute("INSERT INTO context (id, context) VALUES (1, 'tests/test_a.py::test_fn|run')")
        conn.execute("INSERT INTO line_bits (file_id, context_id, numbits) VALUES (1, 1, X'01')")
        conn.commit()
    finally:
        conn.close()

    proc_ok = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "guardrails" / "inner_loop_rts.py"),
            "--root",
            str(tmp_path),
            "--coverage-sqlite",
            str(valid_db),
            "select",
            "--changed",
            "pkg/mod.py",
            "--json",
        ],
        env=_clean_rts_cli_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stdout + proc_ok.stderr
    ok_payload = json.loads(proc_ok.stdout)
    assert ok_payload["fallback_full_suite"] is False
    assert ok_payload["selected_tests"] == ["tests/test_a.py"]

    # Context-free SQLite falls back cleanly without forcing strict_full when static map matches.
    empty_ctx_db = tmp_path / "empty_ctx.coverage"
    conn2 = sqlite3.connect(str(empty_ctx_db))
    try:
        conn2.executescript(
            """
            CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT);
            CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT);
            CREATE TABLE line_bits (file_id INTEGER, context_id INTEGER, numbits BLOB);
            INSERT INTO file (id, path) VALUES (1, 'pkg/mod.py');
            INSERT INTO context (id, context) VALUES (1, '');
            INSERT INTO line_bits (file_id, context_id, numbits) VALUES (1, 1, X'01');
            """
        )
        conn2.commit()
    finally:
        conn2.close()
    cov_map_empty, force_strict_empty, reason_empty = inner_loop_rts.load_coverage_sqlite_safe(empty_ctx_db, tmp_path)
    assert cov_map_empty == {}
    assert force_strict_empty is False
    assert reason_empty is None

    # Repo-relative nodeids across nested test directories match all_tests cleanly.
    test_by_module = {
        "backend.tests.test_foo": "backend/tests/test_foo.py",
        "tests.sub.test_foo": "tests/sub/test_foo.py",
        "test_foo": "tests/sub/test_foo.py",
    }
    assert (
        inner_loop_rts._extract_test_rel_from_context("backend/tests/test_foo.py::test_bar|run", test_by_module)
        == "backend/tests/test_foo.py"
    )
    assert (
        inner_loop_rts._extract_test_rel_from_context("tests/sub/test_foo.py::test_bar|run", test_by_module)
        == "tests/sub/test_foo.py"
    )

    # Branch-enabled (.coverage arc table without line_bits) maps dynamic contexts cleanly.
    branch_db = tmp_path / "branch.coverage"
    conn_arc = sqlite3.connect(str(branch_db))
    try:
        conn_arc.executescript(
            """
            CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT);
            CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT);
            CREATE TABLE arc (file_id INTEGER, context_id INTEGER, fromno INTEGER, tono INTEGER);
            INSERT INTO file (id, path) VALUES (1, 'pkg/mod.py');
            INSERT INTO context (id, context) VALUES (1, 'tests/test_a.py::test_fn|run');
            INSERT INTO arc (file_id, context_id, fromno, tono) VALUES (1, 1, -1, 1);
            """
        )
        conn_arc.commit()
    finally:
        conn_arc.close()
    proc_arc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "guardrails" / "inner_loop_rts.py"),
            "--root",
            str(tmp_path),
            "--coverage-sqlite",
            str(branch_db),
            "select",
            "--changed",
            "pkg/mod.py",
            "--json",
        ],
        env=_clean_rts_cli_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_arc.returncode == 0, proc_arc.stdout + proc_arc.stderr
    arc_payload = json.loads(proc_arc.stdout)
    assert arc_payload["fallback_full_suite"] is False
    assert arc_payload["selected_tests"] == ["tests/test_a.py"]

    # Present but malformed coverage_map in .rts-coverage-index.json fails closed to full suite.
    malformed_idx = tmp_path / ".rts-coverage-index.json"
    malformed_idx.write_text(
        json.dumps({"coverage_map": {"pkg/mod.py": "not-a-list"}}),
        encoding="utf-8",
    )
    proc_mal = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "guardrails" / "inner_loop_rts.py"),
            "--root",
            str(tmp_path),
            "select",
            "--changed",
            "pkg/mod.py",
            "--json",
        ],
        env=_clean_rts_cli_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_mal.returncode == 0, proc_mal.stdout + proc_mal.stderr
    mal_payload = json.loads(proc_mal.stdout)
    assert mal_payload["fallback_full_suite"] is True
    assert "malformed coverage_map" in mal_payload["reason"]


def test_layer1_and_layer2_vendor_neutrality_and_planted_mutation() -> None:
    import re

    forbidden_vendor_re = re.compile(r"repowise", re.IGNORECASE)
    excluded_dirs = {"node_modules", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache"}

    def scan_texts(items: list[tuple[str, str]]) -> list[str]:
        hits: list[str] = []
        for label, content in items:
            if forbidden_vendor_re.search(content):
                hits.append(label)
        return hits

    targets: list[Path] = [
        REPO_ROOT / "rules" / "AGENTS.md",
        REPO_ROOT / "tools" / "guardrails" / "inner_loop_rts.py",
        *sorted((REPO_ROOT / "skills").glob("principle-*/SKILL.md")),
    ]
    for skill_dir in (REPO_ROOT / "skills" / "poteto-mode", REPO_ROOT / "skills" / "agystack"):
        for dirpath, dirnames, filenames in os.walk(skill_dir):
            dirnames[:] = sorted(d for d in dirnames if d not in excluded_dirs)
            cur = Path(dirpath)
            for fname in sorted(filenames):
                fp = cur / fname
                if fp.is_file():
                    targets.append(fp)

    live_items = [
        (fp.relative_to(REPO_ROOT).as_posix(), fp.read_text(encoding="utf-8", errors="ignore")) for fp in targets
    ]
    assert len(live_items) >= 26
    assert scan_texts(live_items) == []

    # Planted mutation check proves the scanner catches a vendor string in-memory.
    mutated_items = list(live_items)
    mutated_items[0] = (mutated_items[0][0], mutated_items[0][1] + "\n# Repowise leaked\n")
    assert scan_texts(mutated_items) == [mutated_items[0][0]]
