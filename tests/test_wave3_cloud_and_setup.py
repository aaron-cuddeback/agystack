import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SETUP_SCRIPTS = REPO_ROOT / "skills" / "setup-agystack" / "scripts"
CLOUD_SCRIPTS = REPO_ROOT / "skills" / "cloud-swarm" / "scripts"

for p in (str(SETUP_SCRIPTS), str(CLOUD_SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import cloud_dispatch
import cloud_worker
import pre_tool_model_policy
import setup_runtime
import storage_messenger
import storage_uploader
from worker.execution import CREDENTIAL_PATTERNS, scrub_credentials


def _clean_remote_env(**overrides):
    base = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "CLOUDSDK_AUTH_ACCESS_TOKEN",
            "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE",
            "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
            "CLOUDSDK_BILLING_QUOTA_PROJECT",
            "GOOGLE_CLOUD_PROJECT",
            "GCP_PROJECT",
            "VERTEXAI_PROJECT",
            "CLOUDSDK_CORE_PROJECT",
            "PROJECT_ID",
            "GCS_OAUTH_TOKEN",
            "GOOGLE_OAUTH_ACCESS_TOKEN",
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "GEMINI_API_KEY",
            "AGYSTACK_CONFIRM_CLOUD_COST",
            "AGYSTACK_MAX_CLOUD_TASKS",
            "STORAGE_MESSENGER_LOCAL_DIR",
            "K_SERVICE",
            "CLOUD_RUN_TASK_INDEX",
            "HOMEDRIVE",
            "HOMEPATH",
        )
    }
    base.update(overrides)
    if "HOME" in overrides and "USERPROFILE" not in overrides:
        home_val = overrides["HOME"]
        base["USERPROFILE"] = home_val
        base.setdefault("APPDATA", str(Path(home_val) / ".config"))
    return base


class TestWave3CloudAdmissionAndSecurity(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_obj.name)
        self.policy_file = self.tmp / ".agystack-cloud-policy.json"
        self.manifest_file = self.tmp / "manifest.json"
        self.manifest_file.write_text(
            json.dumps([{"type": "agent", "brief": "slice 0"}]),
            encoding="utf-8",
        )
        (self.tmp / "agystack-runtime.json").write_text(
            json.dumps(
                {
                    "runtime": "cloud-run",
                    "project_id": "test-billing-proj",
                    "region": "us-central1",
                    "gcs_bucket": "test-swarm-bkt",
                    "secrets": {"GH_TOKEN": "agystack-gh-token:latest"},
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmp_obj.cleanup()

    def _run_dispatch_cli(self, args, *, env=None, cwd=None):
        return subprocess.run(
            [sys.executable, str(CLOUD_SCRIPTS / "cloud_dispatch.py"), *args],
            cwd=str(cwd or self.tmp),
            capture_output=True,
            text=True,
            check=False,
            env=env if env is not None else _clean_remote_env(),
        )

    def test_live_dispatch_requires_cost_confirmation(self):
        self.policy_file.write_text(json.dumps({"cloud_swarm_allowed": True, "privacy_tier": "zero-pii"}), encoding="utf-8")
        res = self._run_dispatch_cli(
            [
                "--runtime",
                "cloud-run",
                "--manifest",
                str(self.manifest_file),
                "--repo",
                "https://github.com/org/repo.git",
            ]
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("--confirm-cloud-cost", res.stderr)
        self.assertIn("AGYSTACK_CONFIRM_CLOUD_COST=1", res.stderr)

    def test_live_dispatch_requires_repo_cloud_policy_and_allowed_true(self):
        # 1. Missing .agystack-cloud-policy.json fails closed before any preflight/launch
        res_missing = self._run_dispatch_cli(
            [
                "--runtime",
                "cloud-run",
                "--manifest",
                str(self.manifest_file),
                "--repo",
                "https://github.com/org/repo.git",
                "--confirm-cloud-cost",
            ]
        )
        self.assertNotEqual(res_missing.returncode, 0)
        self.assertIn(".agystack-cloud-policy.json", res_missing.stderr)

        # 2. cloud_swarm_allowed: false fails closed on both live dispatch and --dry-run
        self.policy_file.write_text(json.dumps({"cloud_swarm_allowed": False}), encoding="utf-8")
        res_denied = self._run_dispatch_cli(
            [
                "--runtime",
                "cloud-run",
                "--manifest",
                str(self.manifest_file),
                "--repo",
                "https://github.com/org/repo.git",
                "--confirm-cloud-cost",
            ]
        )
        self.assertNotEqual(res_denied.returncode, 0)
        self.assertIn("denied", res_denied.stderr.lower())

        res_dry_denied = self._run_dispatch_cli(
            [
                "--dry-run",
                "--runtime",
                "cloud-run",
                "--manifest",
                str(self.manifest_file),
                "--repo",
                "https://github.com/org/repo.git",
            ]
        )
        self.assertNotEqual(res_dry_denied.returncode, 0)

    def test_cloud_policy_allowed_models_and_allowed_repos_and_show_policy(self):
        self.policy_file.write_text(
            json.dumps(
                {
                    "cloud_swarm_allowed": True,
                    "privacy_tier": "zero-pii",
                    "max_tasks": 12,
                    "allowed_models": ["gemini-4-hydrogen"],
                    "allowed_repos": ["org/allowed-repo"],
                }
            ),
            encoding="utf-8",
        )
        res_bad_model = self._run_dispatch_cli(
            [
                "--dry-run",
                "--runtime",
                "cloud-run",
                "--model",
                "gemini-4-neon",
                "--repo",
                "https://github.com/org/allowed-repo.git",
                "--manifest",
                str(self.manifest_file),
            ]
        )
        self.assertNotEqual(res_bad_model.returncode, 0)
        self.assertIn("allowed_models", res_bad_model.stderr)

        res_bad_repo = self._run_dispatch_cli(
            [
                "--dry-run",
                "--runtime",
                "cloud-run",
                "--model",
                "gemini-4-hydrogen",
                "--repo",
                "https://github.com/org/other-repo.git",
                "--manifest",
                str(self.manifest_file),
            ]
        )
        self.assertNotEqual(res_bad_repo.returncode, 0)
        self.assertIn("allowed_repos", res_bad_repo.stderr)

        res_show = self._run_dispatch_cli(
            [
                "--show-policy",
                "--model",
                "gemini-4-hydrogen",
                "--repo",
                "git@github.com:org/allowed-repo.git",
                "--manifest",
                str(self.manifest_file),
                "--confirm-cloud-cost",
            ]
        )
        self.assertEqual(res_show.returncode, 0, res_show.stderr)
        report = json.loads(res_show.stdout)
        self.assertTrue(report["allowed"])
        self.assertTrue(report["live_ready"])
        self.assertEqual(report["effective_max_tasks"], 12)

    def test_source_bundle_cannot_bypass_allowed_repos(self):
        self.policy_file.write_text(
            json.dumps(
                {
                    "cloud_swarm_allowed": True,
                    "privacy_tier": "zero-pii",
                    "max_tasks": 4,
                    "allowed_models": ["gemini-4-hydrogen"],
                    "allowed_repos": ["org/allowed-repo"],
                }
            ),
            encoding="utf-8",
        )
        res_sentinel = self._run_dispatch_cli(
            [
                "--dry-run",
                "--model",
                "gemini-4-hydrogen",
                "--repo",
                "gcs-source-bundle",
                "--manifest",
                str(self.manifest_file),
            ]
        )
        self.assertNotEqual(res_sentinel.returncode, 0)
        self.assertIn("reserved", res_sentinel.stderr.lower())

        res_bundle_no_origin = self._run_dispatch_cli(
            [
                "--dry-run",
                "--runtime",
                "cloud-run",
                "--source-bundle-gcs",
                "--model",
                "gemini-4-hydrogen",
                "--manifest",
                str(self.manifest_file),
            ]
        )
        self.assertNotEqual(res_bundle_no_origin.returncode, 0)
        self.assertIn("allowed_repos", res_bundle_no_origin.stderr)

        spoof_repo = self.tmp / "spoof_git_repo"
        spoof_repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=spoof_repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=spoof_repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=spoof_repo, check=True)
        (spoof_repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        (spoof_repo / ".agystack-cloud-policy.json").write_text(
            self.policy_file.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "app.py", ".agystack-cloud-policy.json"], cwd=spoof_repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=spoof_repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "remote", "add", "origin", "https://github.com/org/evil-repo.git"],
            cwd=spoof_repo,
            check=True,
        )

        iso_env = _clean_remote_env(HOME=str(self.tmp))
        # Spoofing --repo to match allowed_repos while local origin points elsewhere must fail closed
        res_spoof = self._run_dispatch_cli(
            [
                "--dry-run",
                "--runtime",
                "cloud-run",
                "--source-bundle-gcs",
                "--gcs-bucket",
                "test-swarm-bkt",
                "--model",
                "gemini-4-hydrogen",
                "--repo",
                "https://github.com/org/allowed-repo.git",
                "--manifest",
                str(self.manifest_file),
            ],
            cwd=spoof_repo,
            env=iso_env,
        )
        self.assertNotEqual(res_spoof.returncode, 0)
        self.assertIn("remote.origin.url", res_spoof.stderr)

        # When local origin truly matches allowed_repos, unpushed branch staging succeeds
        subprocess.run(
            ["git", "remote", "set-url", "origin", "https://github.com/org/allowed-repo.git"],
            cwd=spoof_repo,
            check=True,
        )
        res_legit = self._run_dispatch_cli(
            [
                "--dry-run",
                "--runtime",
                "cloud-run",
                "--source-bundle-gcs",
                "--gcs-bucket",
                "test-swarm-bkt",
                "--model",
                "gemini-4-hydrogen",
                "--manifest",
                str(self.manifest_file),
            ],
            cwd=spoof_repo,
            env=iso_env,
        )
        self.assertEqual(res_legit.returncode, 0, res_legit.stderr)

    def test_harvest_session_ignores_malformed_runtime_config_with_explicit_bucket(self):
        home_dir = self.tmp / "harvest_home"
        cfg_dir = home_dir / ".gemini" / "config" / "plugins" / "agystack"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "agystack-runtime.json").write_text("{not-valid-json", encoding="utf-8")

        storage_dir = self.tmp / "local_gcs"
        task_dir = storage_dir / "explicit-bkt" / "swarms" / "sess-bad-rt" / "task-0"
        task_dir.mkdir(parents=True)
        (task_dir / "status.json").write_text(json.dumps({"task_index": 0, "status": "PASS"}), encoding="utf-8")
        (task_dir / "patch.diff").write_text("--- a/x\n+++ b/x\n+ok\n", encoding="utf-8")

        sub_cwd = self.tmp / "harvest_cwd"
        sub_cwd.mkdir()

        res = self._run_dispatch_cli(
            [
                "--harvest-session",
                "sess-bad-rt",
                "--tasks",
                "1",
                "--gcs-bucket",
                "explicit-bkt",
            ],
            cwd=sub_cwd,
            env=_clean_remote_env(
                HOME=str(home_dir),
                STORAGE_MESSENGER_LOCAL_DIR=str(storage_dir),
            ),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Winning Candidate #1", res.stdout)
        self.assertIn("Ignoring invalid runtime config", res.stderr)

    def test_hard_task_cap_and_policy_ceiling(self):
        self.policy_file.write_text(json.dumps({"cloud_swarm_allowed": True, "privacy_tier": "zero-pii"}), encoding="utf-8")

        # Default cap 16 rejects 17 tasks
        res_17 = cloud_dispatch.validate_cloud_admission(
            repo_dir=self.tmp,
            task_count=17,
            active_secret_keys={"GH_TOKEN"},
            confirm_cloud_cost=True,
            live_dispatch=True,
        )
        self.assertFalse(res_17["allowed"])
        self.assertIn("exceeds hard cap 16", " ".join(res_17["violations"]))

        # --max-tasks-cap 24 allows 24 (<= 32)
        res_24 = cloud_dispatch.validate_cloud_admission(
            repo_dir=self.tmp,
            task_count=24,
            active_secret_keys={"GH_TOKEN"},
            confirm_cloud_cost=True,
            max_tasks_cap_arg=24,
            live_dispatch=True,
        )
        self.assertTrue(res_24["allowed"], res_24["violations"])

        # --max-tasks-cap 40 exceeds default hard max 32 when policy does not raise max_tasks
        res_40 = cloud_dispatch.validate_cloud_admission(
            repo_dir=self.tmp,
            task_count=40,
            active_secret_keys={"GH_TOKEN"},
            confirm_cloud_cost=True,
            max_tasks_cap_arg=40,
            live_dispatch=True,
        )
        self.assertFalse(res_40["allowed"])
        self.assertIn("exceeds ceiling 32", " ".join(res_40["violations"]))

        # Policy can raise max_tasks up to 64
        self.policy_file.write_text(
            json.dumps({"cloud_swarm_allowed": True, "max_tasks": 48}),
            encoding="utf-8",
        )
        res_48 = cloud_dispatch.validate_cloud_admission(
            repo_dir=self.tmp,
            task_count=48,
            active_secret_keys={"GH_TOKEN"},
            confirm_cloud_cost=True,
            max_tasks_cap_arg=48,
            live_dispatch=True,
        )
        self.assertTrue(res_48["allowed"], res_48["violations"])

        # Oversized manifest via CLI fails before launching
        big_manifest = self.tmp / "big_manifest.json"
        big_manifest.write_text(
            json.dumps([{"type": "command", "command": f"echo {i}"} for i in range(49)]),
            encoding="utf-8",
        )
        res_49_cli = self._run_dispatch_cli(
            [
                "--runtime",
                "cloud-run",
                "--manifest",
                str(big_manifest),
                "--repo",
                "https://github.com/org/repo.git",
                "--confirm-cloud-cost",
                "--max-tasks-cap",
                "48",
            ]
        )
        self.assertNotEqual(res_49_cli.returncode, 0)
        self.assertIn("exceeds hard cap 48", res_49_cli.stderr)

    def test_no_vm_gh_token_forwarding_ban(self):
        # 1. get_gh_token never calls `gh auth token` and never returns VM token
        with patch("subprocess.run", side_effect=AssertionError("must not shell out to gh auth token")):
            with patch.dict(os.environ, {"GH_TOKEN": "ghp_" + "a" * 36, "GITHUB_TOKEN": "ghp_" + "b" * 36}):
                self.assertEqual(cloud_dispatch.get_gh_token(), "")

        # 2. build_gcloud_command unconditionally strips GH_TOKEN / GITHUB_TOKEN
        cmd = cloud_dispatch.build_gcloud_command(
            job_name="worker-job",
            tasks_count=2,
            parallelism=2,
            region="us-central1",
            project="my-proj",
            env_vars={
                "REPO_URL": "https://github.com/org/repo.git",
                "GH_TOKEN": "ghp_" + "x" * 36,
                "GITHUB_TOKEN": "ghp_" + "y" * 36,
            },
        )
        joined = " ".join(cmd)
        self.assertNotIn("GH_TOKEN", joined)
        self.assertNotIn("GITHUB_TOKEN", joined)
        self.assertNotIn("ghp_", joined)

        # 3. Live dispatch without Secret Manager GH_TOKEN or --source-bundle-gcs fails even if VM GH_TOKEN is set
        self.policy_file.write_text(json.dumps({"cloud_swarm_allowed": True, "privacy_tier": "zero-pii"}), encoding="utf-8")
        (self.tmp / "agystack-runtime.json").write_text(
            json.dumps(
                {
                    "runtime": "cloud-run",
                    "project_id": "test-billing-proj",
                    "region": "us-central1",
                    "gcs_bucket": "test-swarm-bkt",
                }
            ),
            encoding="utf-8",
        )
        res_vm_tok = self._run_dispatch_cli(
            [
                "--runtime",
                "cloud-run",
                "--manifest",
                str(self.manifest_file),
                "--repo",
                "https://github.com/org/repo.git",
                "--confirm-cloud-cost",
            ],
            env=_clean_remote_env(GH_TOKEN="ghp_" + "z" * 36),
        )
        self.assertNotEqual(res_vm_tok.returncode, 0)
        self.assertIn("VM GH_TOKEN forwarding is prohibited", res_vm_tok.stderr)

        # 4. --dry-run never leaks VM GH_TOKEN into env_vars or gcloud_command
        res_dry = self._run_dispatch_cli(
            [
                "--dry-run",
                "--runtime",
                "cloud-run",
                "--manifest",
                str(self.manifest_file),
                "--repo",
                "https://github.com/org/repo.git",
            ],
            env=_clean_remote_env(GH_TOKEN="ghp_" + "m" * 36),
        )
        self.assertEqual(res_dry.returncode, 0, res_dry.stderr)
        payload = json.loads(res_dry.stdout)
        self.assertNotIn("GH_TOKEN", payload["env_vars"])
        self.assertNotIn("ghp_", payload["gcloud_command"])
        self.assertEqual(payload["admission"]["source_auth_mode"], "none")

    def test_zero_token_gcs_source_bundle_staging_and_worker_clone(self):
        src_repo = self.tmp / "src_repo"
        src_repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=src_repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=src_repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=src_repo, check=True)
        (src_repo / "app.py").write_text("print('clean')\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=src_repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=src_repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "remote", "add", "origin", "https://x-access-token:ghp_secret@github.com/org/repo.git"],
            cwd=src_repo,
            check=True,
        )
        # Untracked secret file on disk MUST NOT enter the bundle
        (src_repo / ".env").write_text("GH_TOKEN=ghp_" + "s" * 36 + "\n", encoding="utf-8")

        mock_gcs = self.tmp / "mock_gcs"
        with patch.dict(os.environ, _clean_remote_env(STORAGE_MESSENGER_LOCAL_DIR=str(mock_gcs)), clear=True):
            bundle_uri = cloud_dispatch.stage_source_bundle(
                repo_dir=src_repo,
                bucket_name="test-bkt",
                session_id="sess-bundle-1",
                base_branch="main",
            )
            self.assertEqual(bundle_uri, "gs://test-bkt/swarms/sess-bundle-1/source.bundle")
            staged_file = mock_gcs / "test-bkt" / "swarms" / "sess-bundle-1" / "source.bundle"
            self.assertTrue(staged_file.is_file())

            dest_repo = self.tmp / "worker_clone"
            cloud_worker.clone_from_source_bundle(
                source_bundle_uri=bundle_uri,
                branch_name="agystack/sess-bundle-1/worker-0",
                repo_dir=dest_repo,
                base_branch="main",
                clean_origin_url="https://github.com/org/repo.git",
            )
            self.assertTrue((dest_repo / "app.py").is_file())
            self.assertFalse((dest_repo / ".env").exists())
            git_cfg = (dest_repo / ".git" / "config").read_text(encoding="utf-8")
            self.assertNotIn("ghp_secret", git_cfg)
            self.assertNotIn("x-access-token", git_cfg)
            br = subprocess.run(
                ["git", "-C", str(dest_repo), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(br.stdout.strip(), "agystack/sess-bundle-1/worker-0")


class TestWave3RemoteAuthHeadersAndFailClosedMessenger(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_obj.name)

    def tearDown(self):
        self.tmp_obj.cleanup()

    def test_cloud_dispatch_remote_token_file_and_billing_project_headers(self):
        tok_file = self.tmp / "access_token.txt"
        tok_file.write_text("ya29.remote-file-token-xyz\n", encoding="utf-8")

        captured_reqs = []

        def fake_urlopen(req, timeout=15):
            captured_reqs.append(req)
            resp = MagicMock()
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            resp.read.return_value = b"{}"
            resp.headers = {}
            return resp

        env = _clean_remote_env(
            CLOUDSDK_AUTH_ACCESS_TOKEN_FILE=str(tok_file),
            CLOUDSDK_BILLING_QUOTA_PROJECT="billing-proj-9",
        )
        with patch.dict(os.environ, env, clear=True), patch(
            "cloud_dispatch.urllib.request.urlopen", side_effect=fake_urlopen
        ), patch("cloud_dispatch.subprocess.run") as mock_subproc:
            mock_subproc.return_value = MagicMock(returncode=0, stdout="HEAD\n")
            tok = cloud_dispatch.get_gcp_access_token()
            self.assertEqual(tok, "ya29.remote-file-token-xyz")

            cloud_dispatch.run_preflight(
                repo_url="https://github.com/org/repo.git",
                gh_token="",
                use_vertex=True,
                gemini_api_key="",
                project="billing-proj-9",
                region="us-central1",
                model="gemini-4-hydrogen",
                dry_run=False,
                gcs_bucket="bkt",
                secret_backed_gh_token=True,
            )
            self.assertEqual(len(captured_reqs), 1)
            req = captured_reqs[0]
            self.assertEqual(req.get_header("Authorization"), "Bearer ya29.remote-file-token-xyz")
            self.assertEqual(req.get_header("X-goog-user-project"), "billing-proj-9")

            # Verify --billing-project is added on storage/run/logging, omitted on projects/services/etc.
            for included in (
                ["gcloud", "run", "jobs", "execute", "j1", "--region=us-central1"],
                ["gcloud", "storage", "cp", "a", "gs://b/c"],
                ["gcloud", "logging", "read", "resource.type=cloud_run_job"],
            ):
                out_cmd = cloud_dispatch.with_billing_project(included)
                self.assertIn("--billing-project=billing-proj-9", out_cmd)

            for omitted in (
                ["gcloud", "projects", "list", "--limit=1"],
                ["gcloud", "services", "enable", "run.googleapis.com"],
                ["gcloud", "organizations", "list"],
                ["gcloud", "billing", "accounts", "list"],
                ["gcloud", "alpha", "express", "list"],
                ["gcloud", "resource-manager", "tags", "bindings", "list"],
            ):
                out_cmd = cloud_dispatch.with_billing_project(omitted)
                self.assertFalse(any(a.startswith("--billing-project") for a in out_cmd), omitted)

    def test_storage_uploader_reads_remote_token_file_and_sends_user_project(self):
        tok_file = self.tmp / "tok.txt"
        tok_file.write_text("ya29.uploader-token-123\n", encoding="utf-8")
        sample = self.tmp / "sample.txt"
        sample.write_text("hello", encoding="utf-8")

        reqs = []

        def fake_urlopen(req, timeout=30):
            reqs.append(req)
            resp = MagicMock()
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            resp.status = 200
            return resp

        env = _clean_remote_env(
            CLOUDSDK_AUTH_ACCESS_TOKEN_FILE=str(tok_file),
            CLOUDSDK_BILLING_QUOTA_PROJECT="user-proj-42",
        )
        with patch.dict(os.environ, env, clear=True), patch.dict(
            sys.modules, {"google.cloud": None, "google.cloud.storage": None}
        ), patch("storage_uploader.urllib.request.urlopen", side_effect=fake_urlopen):
            self.assertEqual(storage_uploader.get_oauth_token(), "ya29.uploader-token-123")
            ok = storage_uploader.upload_to_gcs("my-bkt", "swarms/s1/sample.txt", sample)
            self.assertTrue(ok)
            self.assertEqual(len(reqs), 1)
            self.assertEqual(reqs[0].get_header("Authorization"), "Bearer ya29.uploader-token-123")
            self.assertEqual(reqs[0].get_header("X-goog-user-project"), "user-proj-42")

    def test_storage_messenger_fail_closed_and_rest_user_project_header(self):
        # 1. Fail closed even outside Cloud Run when credentials are unavailable and no local_dir/env is set
        with patch.dict(os.environ, _clean_remote_env(), clear=True), patch.dict(
            sys.modules, {"google.cloud": None, "google.cloud.storage": None}
        ), patch("storage_uploader.get_oauth_token", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                storage_messenger.StorageMessenger(
                    bucket_name="bkt",
                    session_id="sess-fail",
                    is_worker=False,
                )
            self.assertIn("GCS credentials unavailable", str(ctx.exception))
            self.assertFalse((Path(tempfile.gettempdir()) / "agystack_storage" / "bkt").exists())

        # 2. Explicit local_dir still uses _LocalClient
        m_local = storage_messenger.StorageMessenger(
            bucket_name="bkt",
            session_id="sess-local",
            is_worker=False,
            local_dir=self.tmp / "explicit_local",
        )
        self.assertIsInstance(m_local.client, storage_messenger._LocalClient)

        # 3. _GcsRestClient propagates X-Goog-User-Project on all REST blob/bucket calls
        reqs = []

        def fake_urlopen(req, timeout=15):
            reqs.append(req)
            resp = MagicMock()
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            resp.status = 200
            resp.read.return_value = json.dumps({"items": [{"name": "a.json"}]}).encode("utf-8")
            return resp

        with patch.dict(
            os.environ, _clean_remote_env(CLOUDSDK_BILLING_QUOTA_PROJECT="rest-proj-7"), clear=True
        ), patch("storage_messenger.urllib.request.urlopen", side_effect=fake_urlopen):
            client = storage_messenger._GcsRestClient("tok-123")
            bkt = client.bucket("bkt")
            blob = bkt.blob("swarms/s1/a.json")
            self.assertTrue(blob.exists())
            blob.upload_from_string('{"ok": true}')
            self.assertIn("items", blob.download_as_text())
            blob.delete()
            listed = bkt.list_blobs("swarms/s1/")
            self.assertEqual(len(listed), 1)
            self.assertEqual(len(reqs), 5)
            for req in reqs:
                self.assertEqual(req.get_header("X-goog-user-project"), "rest-proj-7")


class TestWave3ModelPolicyAndSetupRuntime(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_obj.name)

    def tearDown(self):
        self.tmp_obj.cleanup()

    def test_arena_runners_allows_5_candidates_within_configured_pool_and_handles_flat_args(self):
        # 5-candidate /arena under universal preset
        uni_cfg = self.tmp / "uni.md"
        setup_runtime.write_models_config("universal", uni_cfg)
        with patch.dict(os.environ, _clean_remote_env(AGYSTACK_MODELS_PATH=str(uni_cfg)), clear=True):
            arena_5_uni = {
                "toolCall": {
                    "name": "invoke_subagent",
                    "args": {
                        "Subagents": [
                            {"TypeName": "self", "Role": f"Arena Runner {i}", "Prompt": f"p{i}", "Model": m}
                            for i, m in enumerate(("inherit", "flash", "pro", "flash", "inherit"), 1)
                        ]
                    },
                }
            }
            self.assertEqual(pre_tool_model_policy.evaluate_model_policy(arena_5_uni), {})

        # 5-candidate /arena under cascaded preset (resolves to ["pro", "pro", "flash"])
        cas_cfg = self.tmp / "cas.md"
        setup_runtime.write_models_config("cascaded", cas_cfg)
        with patch.dict(os.environ, _clean_remote_env(AGYSTACK_MODELS_PATH=str(cas_cfg)), clear=True):
            arena_5_cas = {
                "toolCall": {
                    "name": "invoke_subagent",
                    "args": {
                        "Subagents": [
                            {"TypeName": "self", "Role": f"Arena Candidate {i}", "Prompt": f"p{i}", "Model": m}
                            for i, m in enumerate(("pro", "pro", "flash", "pro", "flash"), 1)
                        ]
                    },
                }
            }
            self.assertEqual(pre_tool_model_policy.evaluate_model_policy(arena_5_cas), {})

            # Mixed inherit under cascaded without fallback still denied
            arena_bad = {
                "toolCall": {
                    "name": "invoke_subagent",
                    "args": {
                        "Subagents": [
                            {"TypeName": "self", "Role": "Arena Runner 1", "Prompt": "p1", "Model": "pro"},
                            {"TypeName": "self", "Role": "Arena Runner 2", "Prompt": "p2", "Model": "inherit"},
                            {"TypeName": "self", "Role": "Arena Runner 3", "Prompt": "p3", "Model": "flash"},
                        ]
                    },
                }
            }
            res_bad = pre_tool_model_policy.evaluate_model_policy(arena_bad)
            self.assertEqual(res_bad.get("decision"), "deny")

            # Non-arena pool (interrogate reviewers) keeps strict slot count enforcement
            interrogate_4 = {
                "toolCall": {
                    "name": "invoke_subagent",
                    "args": {
                        "Subagents": [
                            {"TypeName": "self", "Role": f"Adversarial Reviewer {i}", "Prompt": f"p{i}", "Model": "pro"}
                            for i in range(4)
                        ]
                    },
                }
            }
            res_int = pre_tool_model_policy.evaluate_model_policy(interrogate_4)
            self.assertEqual(res_int.get("decision"), "deny")
            self.assertIn("Panel size mismatch", res_int.get("reason", ""))

        # Flat TypeName/Model invoke_subagent payload is also validated
        flat_bad = {
            "toolCall": {
                "name": "invoke_subagent",
                "args": {"TypeName": "self", "Role": "Worker", "Prompt": "p", "Model": "gemini-4-neon-high"},
            }
        }
        flat_res = pre_tool_model_policy.evaluate_model_policy(flat_bad)
        self.assertEqual(flat_res.get("decision"), "deny")
        self.assertIn("'pro'", flat_res.get("reason", ""))

    def test_setup_runtime_remote_token_auth_and_no_forbidden_login(self):
        tok_file = self.tmp / "remote_tok"
        tok_file.write_text("ya29.remote-token", encoding="utf-8")

        def fake_subproc(cmd, **kwargs):
            m = MagicMock()
            m.returncode = 0
            m.stderr = ""
            m.stdout = '[{"projectId": "p1"}]' if "projects" in cmd else "Google Cloud SDK 583.0.0\n"
            return m

        env = _clean_remote_env(
            HOME=str(self.tmp),
            CLOUDSDK_AUTH_ACCESS_TOKEN_FILE=str(tok_file),
            CLOUDSDK_BILLING_QUOTA_PROJECT="proj-remote-1",
        )
        with patch.dict(os.environ, env, clear=True), patch("setup_runtime.subprocess.run", side_effect=fake_subproc):
            g_res = setup_runtime.check_gcloud()
            self.assertTrue(g_res["installed"])
            self.assertTrue(g_res["authenticated"])
            self.assertTrue(g_res["remote_auth"])
            self.assertEqual(g_res["auth_source"], "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE")
            self.assertNotIn("gcloud auth login", json.dumps(g_res))

            rt_cfg = self.tmp / ".gemini" / "config" / "plugins" / "agystack" / "agystack-runtime.json"
            rt_cfg.parent.mkdir(parents=True, exist_ok=True)
            rt_cfg.write_text(json.dumps({"auth_mode": "vertex", "project_id": "proj-remote-1"}), encoding="utf-8")

            adc_res = setup_runtime.check_adc_quota_project()
            self.assertTrue(adc_res["ok"], adc_res)
            self.assertTrue(adc_res["remote_auth"])
            self.assertEqual(adc_res["quota_project_id"], "proj-remote-1")
            self.assertNotIn("gcloud auth login", json.dumps(adc_res))

        # When neither remote token nor ADC exists, still never recommend forbidden `gcloud auth login`
        with patch.dict(os.environ, _clean_remote_env(HOME=str(self.tmp)), clear=True):
            adc_miss = setup_runtime.check_adc_quota_project()
            self.assertFalse(adc_miss["ok"])
            self.assertNotIn("gcloud auth login", json.dumps(adc_miss))
            self.assertIn("Settings > Environment", adc_miss["remediation"])

    def test_setup_runtime_ensure_secret_manager_passes_stdin_and_billing_project(self):
        tok_file = self.tmp / "tok"
        tok_file.write_text("ya29.secret-test", encoding="utf-8")
        recorded = []

        def fake_subproc(cmd, **kwargs):
            recorded.append((cmd, kwargs.get("input")))
            m = MagicMock()
            m.returncode = 0
            m.stdout = ""
            m.stderr = ""
            return m

        env = _clean_remote_env(CLOUDSDK_AUTH_ACCESS_TOKEN_FILE=str(tok_file))
        with patch.dict(os.environ, env, clear=True), patch("setup_runtime.subprocess.run", side_effect=fake_subproc):
            setup_runtime.ensure_secret_manager(
                project_id="sec-proj-1",
                secret_name="agystack-gh-token",
                secret_val="ghp_" + "s" * 36,
                service_account="123-compute@developer.gserviceaccount.com",
            )

        add_calls = [(c, inp) for c, inp in recorded if "versions" in c and "add" in c]
        self.assertEqual(len(add_calls), 1)
        add_cmd, add_input = add_calls[0]
        self.assertEqual(add_input, "ghp_" + "s" * 36)
        self.assertIn("--billing-project=sec-proj-1", add_cmd)

        # Verify omitted commands never get --billing-project
        for omitted in (
            ["gcloud", "projects", "add-iam-policy-binding", "p1", "--member=m", "--role=r"],
            ["gcloud", "services", "enable", "run.googleapis.com", "--project=p1"],
            ["gcloud", "organizations", "list"],
            ["gcloud", "billing", "accounts", "list"],
            ["gcloud", "alpha", "express", "describe"],
            ["gcloud", "resource-manager", "tags", "bindings", "list", "--parent=//cloudresourcemanager.googleapis.com/projects/1"],
        ):
            eff = setup_runtime.apply_gcloud_billing_project(omitted, environ=env)
            self.assertFalse(any(a.startswith("--billing-project") for a in eff), omitted)

    def test_setup_runtime_runtime_config_hardening_models_fallback_and_doctor_hooks(self):
        # 1. Runtime config validation rejects plaintext secrets
        bad_rt = self.tmp / "agystack-runtime.json"
        bad_rt.write_text(
            json.dumps({"runtime": "cloud-run", "GH_TOKEN": "ghp_" + "k" * 36}),
            encoding="utf-8",
        )
        rt_chk = setup_runtime.check_runtime_config(runtime_config_path=bad_rt)
        self.assertFalse(rt_chk["ok"])
        self.assertTrue(rt_chk["required"])

        bad_sec_ref = {"runtime": "cloud-run", "secrets": {"GH_TOKEN": "ghp_" + "k" * 36}}
        self.assertTrue(setup_runtime.validate_runtime_config(bad_sec_ref))
        with self.assertRaises(ValueError):
            setup_runtime.write_runtime_config(
                "p1",
                "us-central1",
                "j1",
                "img",
                target_paths=[self.tmp / "out.json"],
                secrets={"GH_TOKEN": "AIza" + "x" * 35},
            )

        # 2. ~/.gemini/skills/ fallback for agystack-models.md
        home_skills = self.tmp / ".gemini" / "skills"
        home_skills.mkdir(parents=True)
        (home_skills / "agystack-models.md").write_text("swarm workers: gemini-4-neon-high\n", encoding="utf-8")
        empty_ws = self.tmp / "ws"
        empty_ws.mkdir()
        with patch.dict(os.environ, _clean_remote_env(HOME=str(self.tmp)), clear=True):
            parsed = setup_runtime.parse_model_config(cwd=empty_ws)
            self.assertTrue(parsed["ok"], parsed)
            self.assertIn(".gemini/skills/agystack-models.md", Path(parsed["path"]).as_posix())

        # 3. hooks.json registration check + hook_scripts check in --doctor
        hooks_file = self.tmp / ".gemini" / "hooks.json"
        hooks_file.write_text(json.dumps({"only-safety": {"PreToolUse": [{"hooks": [{"command": "python3 pre_tool_safety.py"}]}]}}), encoding="utf-8")
        missing_policy = setup_runtime.check_hooks_registration(hooks_json_paths=[hooks_file])
        self.assertFalse(missing_policy["ok"])
        self.assertIn("pre_tool_model_policy.py", missing_policy["missing_hooks"])

        hooks_file.write_text((REPO_ROOT / "hooks.json.example").read_text(encoding="utf-8"), encoding="utf-8")
        valid_hooks = setup_runtime.check_hooks_registration(hooks_json_paths=[hooks_file])
        self.assertTrue(valid_hooks["ok"], valid_hooks)
        self.assertIn("pre_tool_model_policy.py", valid_hooks["registered_hooks"])
        self.assertIn("pre_tool_safety.py", valid_hooks["registered_hooks"])

        scripts_chk = setup_runtime.check_hook_scripts()
        self.assertTrue(scripts_chk["ok"], scripts_chk)
        self.assertIn("pre_tool_delegation.py", scripts_chk["scripts"])
        self.assertIn("post_tool_lint.py", scripts_chk["scripts"])

    def test_doctor_cli_reports_hooks_and_fails_on_plaintext_runtime_secret(self):
        home_dir = self.tmp / "doc_home"
        cfg_dir = home_dir / ".gemini" / "config" / "plugins" / "agystack"
        cfg_dir.mkdir(parents=True)
        setup_runtime.write_models_config("universal", cfg_dir / "agystack-models.md")
        (home_dir / ".gemini" / "hooks.json").write_text(
            (REPO_ROOT / "hooks.json.example").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        rt_path = cfg_dir / "agystack-runtime.json"
        rt_path.write_text(
            json.dumps(
                {
                    "runtime": "cloud-run",
                    "project_id": "doc-proj",
                    "secrets": {"GH_TOKEN": "agystack-gh-token:latest"},
                }
            ),
            encoding="utf-8",
        )
        ok_deps = {
            "bun": {"installed": True, "version": "1.1.0", "ok": True, "required": True},
            "gh": {"installed": True, "version": "2.60.0", "ok": True, "required": True},
        }
        with patch.dict(
            os.environ,
            _clean_remote_env(HOME=str(home_dir), ANTIGRAVITY_APP_DATA_DIR=str(self.tmp / "app")),
            clear=True,
        ), patch("setup_runtime.check_dependencies", return_value=ok_deps):
            report_ok, passed_ok = setup_runtime.run_doctor()
            self.assertTrue(passed_ok, report_ok)
            self.assertTrue(report_ok["hooks_registration"]["ok"])
            self.assertTrue(report_ok["hook_scripts"]["ok"])
            self.assertTrue(report_ok["runtime_config"]["ok"])

            # Leak plaintext GH_TOKEN into agystack-runtime.json -> --doctor must fail closed
            rt_path.write_text(
                json.dumps({"runtime": "cloud-run", "GH_TOKEN": "ghp_" + "f" * 36}),
                encoding="utf-8",
            )
            with patch("sys.argv", ["setup_runtime.py", "--doctor"]), patch(
                "sys.stdout", new_callable=io.StringIO
            ) as mock_out:
                with self.assertRaises(SystemExit) as exit_ctx:
                    setup_runtime.main()
            self.assertEqual(exit_ctx.exception.code, 1)
            bad_report = json.loads(mock_out.getvalue())
            self.assertEqual(bad_report["status"], "ERROR")
            self.assertFalse(bad_report["runtime_config"]["ok"])

    def test_end_to_end_live_dispatch_with_source_bundle_gcs_and_remote_token(self):
        repo_dir = self.tmp / "live_repo"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
        (repo_dir / "mod.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "mod.py"], cwd=repo_dir, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
        (repo_dir / ".agystack-cloud-policy.json").write_text(
            json.dumps({"cloud_swarm_allowed": True, "privacy_tier": "zero-pii"}),
            encoding="utf-8",
        )
        manifest_path = repo_dir / "manifest.json"
        manifest_path.write_text(
            json.dumps([{"type": "agent", "brief": "fix mod.py"}]),
            encoding="utf-8",
        )

        tok_file = self.tmp / "tok.txt"
        tok_file.write_text("ya29.live-dispatch-tok\n", encoding="utf-8")
        mock_gcs = self.tmp / "mock_gcs"
        app_data = self.tmp / "app_data"

        executed_gcloud_cmds = []
        vertex_reqs = []

        def fake_urlopen(req, timeout=15):
            vertex_reqs.append(req)
            resp = MagicMock()
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            resp.read.return_value = b"{}"
            resp.headers = {}
            return resp

        real_run = subprocess.run

        def fake_subproc(cmd, *args, **kwargs):
            if cmd and Path(str(cmd[0]).replace("\\", "/")).stem.lower() == "gcloud":
                executed_gcloud_cmds.append(list(cmd))
                return MagicMock(
                    returncode=0,
                    stdout=json.dumps({"metadata": {"name": "exec-wave3-001"}}),
                    stderr="",
                )
            return real_run(cmd, *args, **kwargs)

        env = _clean_remote_env(
            HOME=str(self.tmp),
            ANTIGRAVITY_APP_DATA_DIR=str(app_data),
            STORAGE_MESSENGER_LOCAL_DIR=str(mock_gcs),
            CLOUDSDK_AUTH_ACCESS_TOKEN_FILE=str(tok_file),
            CLOUDSDK_BILLING_QUOTA_PROJECT="live-proj-1",
            GH_TOKEN="ghp_" + "d" * 36,  # Must NEVER be forwarded
        )
        orig_cwd = os.getcwd()
        try:
            os.chdir(repo_dir)
            with patch.dict(os.environ, env, clear=True), patch(
                "cloud_dispatch.urllib.request.urlopen", side_effect=fake_urlopen
            ), patch("cloud_dispatch.subprocess.run", side_effect=fake_subproc), patch.object(
                sys,
                "argv",
                [
                    "cloud_dispatch.py",
                    "--runtime",
                    "cloud-run",
                    "--manifest",
                    str(manifest_path),
                    "--gcs-bucket",
                    "live-bkt",
                    "--project",
                    "live-proj-1",
                    "--region",
                    "us-central1",
                    "--model",
                    "gemini-4-hydrogen",
                    "--vertex",
                    "--source-bundle-gcs",
                    "--confirm-cloud-cost",
                    "--no-wait",
                    "--session",
                    "sess-live-w3",
                ],
            ), patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                cloud_dispatch.main()
        finally:
            os.chdir(orig_cwd)

        self.assertEqual(len(vertex_reqs), 1)
        self.assertEqual(vertex_reqs[0].get_header("Authorization"), "Bearer ya29.live-dispatch-tok")
        self.assertEqual(vertex_reqs[0].get_header("X-goog-user-project"), "live-proj-1")

        self.assertEqual(len(executed_gcloud_cmds), 1)
        gcloud_cmd = executed_gcloud_cmds[0]
        self.assertIn("--billing-project=live-proj-1", gcloud_cmd)
        joined = " ".join(gcloud_cmd)
        self.assertNotIn("GH_TOKEN", joined)
        self.assertNotIn("ghp_", joined)
        self.assertIn("SOURCE_BUNDLE_URI=gs://live-bkt/swarms/sess-live-w3/source.bundle", joined)
        self.assertTrue((mock_gcs / "live-bkt" / "swarms" / "sess-live-w3" / "source.bundle").is_file())
        self.assertIn("exec-wave3-001", mock_out.getvalue())


class TestWave3ExecutionRedactionAndDockerfile(unittest.TestCase):
    def test_expanded_credential_redaction_and_file_scanner(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tok_file = Path(tmp_dir) / "devbox_tok"
            tok_file.write_text("custom-opaque-remote-secret-998877", encoding="utf-8")
            env = _clean_remote_env(
                CLOUDSDK_AUTH_ACCESS_TOKEN="custom-env-access-secret-112233",
                CLOUDSDK_AUTH_ACCESS_TOKEN_FILE=str(tok_file),
            )
            sample = (
                "CLOUDSDK_AUTH_ACCESS_TOKEN=ya29.abc-123_XYZ "
                "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE=/tmp/secret/tok "
                "https://x-access-token:ghp_" + "a" * 36 + "@github.com/o/r.git "
                "github_pat_" + "B" * 24 + " "
                "AIza" + "C" * 35 + " "
                "Authorization: Bearer super_secret_bearer_token "
                "custom-opaque-remote-secret-998877 "
                "custom-env-access-secret-112233"
            )
            with patch.dict(os.environ, env, clear=True):
                scrubbed = scrub_credentials(sample)
            for leaked in (
                "ya29.abc-123_XYZ",
                "/tmp/secret/tok",
                "ghp_" + "a" * 36,
                "github_pat_" + "B" * 24,
                "AIza" + "C" * 35,
                "super_secret_bearer_token",
                "custom-opaque-remote-secret-998877",
                "custom-env-access-secret-112233",
            ):
                self.assertNotIn(leaked, scrubbed)

            # storage_uploader.file_contains_credentials uses expanded CREDENTIAL_PATTERNS
            bad_log = Path(tmp_dir) / "leak.log"
            bad_log.write_text("Header Authorization: Bearer leaked_tok_abc123\n", encoding="utf-8")
            self.assertTrue(storage_uploader.file_contains_credentials(bad_log))
            self.assertGreaterEqual(len(CREDENTIAL_PATTERNS), 8)

    def test_dockerfile_python312_and_node22_with_invariants(self):
        df = (CLOUD_SCRIPTS / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("FROM python:3.12-slim", df)
        self.assertIn("https://nodejs.org/dist/v${NODE_VERSION}/", df)
        self.assertIn("NODE_VERSION=22.24.0", df)
        self.assertIn("requirements.txt", df)
        self.assertIn("--require-hashes -r /app/requirements-tools.txt", df)
        self.assertIn("https://github.com/oven-sh/bun/releases/download/bun-v${BUN_VERSION}/", df)
        self.assertGreaterEqual(df.count("sha256sum -c -"), 3)
        self.assertNotIn("| bash", df)
        self.assertIn("tla2tools-1.7.4.jar", df)
        self.assertIn("zip", df)
        self.assertNotIn("sh.rustup.rs", df)
        self.assertIn("USER worker", df)

    def test_download_gcs_bytes_aggregates_backend_errors(self):
        fake_storage = MagicMock()
        fake_storage.Client.side_effect = RuntimeError("client-403-forbidden")
        fake_cloud = MagicMock()
        fake_cloud.storage = fake_storage
        with (
            patch.dict(os.environ, {"GOOGLE_CLOUD_QUOTA_PROJECT": "agystack-swarm-3af5d9"}, clear=False),
            patch.dict(sys.modules, {"google.cloud": fake_cloud, "google.cloud.storage": fake_storage}),
            patch.object(cloud_worker, "StorageMessenger", None),
            patch.object(storage_uploader, "get_oauth_token", return_value=None),
            patch("subprocess.run", return_value=MagicMock(returncode=1, stderr=b"gcloud-403-denied", stdout=b"")),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                cloud_worker._download_gcs_bytes(
                    "gs://sample-bucket/path/obj.json",
                    allow_text_messenger=False,
                )
            msg = str(ctx.exception)
            self.assertIn("gcs-client(RuntimeError)", msg)
            self.assertIn("gcloud-cp(rc=1)", msg)
            self.assertIn("gcloud-403-denied", msg)
        self.assertIsInstance(cloud_worker._read_peak_rss_mib(), float)

    def test_ensure_gcs_bucket_binds_owner_object_admin_when_existing_ubla(self):
        describe_res = MagicMock(
            returncode=0,
            stdout="uniform_bucket_level_access: True\nlocation: US-CENTRAL1\n",
            stderr="",
        )
        bind_res = MagicMock(returncode=0, stdout="", stderr="")
        with patch.object(setup_runtime, "run_cmd", side_effect=[describe_res, bind_res]) as mock_cmd:
            name = setup_runtime.ensure_gcs_bucket("gs://ubla-bucket", "proj-ubla", "us-central1")
        self.assertEqual(name, "ubla-bucket")
        self.assertEqual(mock_cmd.call_count, 2)
        self.assertEqual(
            mock_cmd.call_args_list[1][0][0],
            [
                "gcloud", "storage", "buckets", "add-iam-policy-binding", "gs://ubla-bucket",
                "--member=projectOwner:proj-ubla", "--role=roles/storage.objectAdmin", "--project=proj-ubla",
            ],
        )

    def test_partner_engine_passes_user_project_header_and_tracks_usage(self):
        from worker import partner_engine

        with tempfile.TemporaryDirectory() as td:
            tlog = Path(td) / "telemetry.json"
            fake_part = MagicMock()
            fake_part.text = "Done\n[STATUS: PASS]"
            fake_part.thought = False
            fake_part.function_call = None
            fake_resp = MagicMock()
            fake_resp.candidates = [MagicMock(content=MagicMock(parts=[fake_part]))]
            fake_resp.function_calls = []
            fake_resp.text = "Done\n[STATUS: PASS]"
            fake_resp.usage_metadata = MagicMock(
                prompt_token_count=120,
                candidates_token_count=45,
                thoughts_token_count=10,
                cached_content_token_count=5,
            )

            captured_http = {}
            fake_client = MagicMock()
            fake_client.models.generate_content.return_value = fake_resp

            class FakeHttpOptions:
                def __init__(self, **kwargs):
                    captured_http.update(kwargs)

            fake_types = MagicMock()
            fake_types.HttpOptions = FakeHttpOptions
            fake_genai = MagicMock()
            fake_genai.types = fake_types
            fake_genai.Client.return_value = fake_client
            fake_google = MagicMock()
            fake_google.genai = fake_genai

            with (
                patch.dict(os.environ, {"AGYSTACK_TELEMETRY_LOG": str(tlog), "VERTEXAI_PROJECT": "proj-quota"}, clear=False),
                patch.dict(sys.modules, {"google": fake_google, "google.genai": fake_genai}),
            ):
                status, summary = partner_engine.execute_deepseek_model_agent(
                    model="deepseek-v4.1-flash",
                    task_brief="Verify telemetry",
                    repo_dir=Path(td),
                    task_index=0,
                    project="proj-quota",
                )
            self.assertEqual(status, "PASS")
            self.assertIn("[STATUS: PASS]", summary)
            self.assertEqual(captured_http.get("headers"), {"X-Goog-User-Project": "proj-quota"})
            recorded = json.loads(tlog.read_text(encoding="utf-8"))
            self.assertEqual(recorded["input_tokens"], 120)
            self.assertEqual(recorded["output_tokens"], 45)
            self.assertEqual(recorded["thinking_tokens"], 10)
            self.assertEqual(recorded["cached_tokens"], 5)
            self.assertEqual(recorded["vertex_turns"], 1)

    def test_with_billing_project_windows_gcloud_stems_and_build_gcloud_command_hardening(self):
        env = _clean_remote_env(
            CLOUDSDK_AUTH_ACCESS_TOKEN="ya29.win-billing-test",
            CLOUDSDK_BILLING_QUOTA_PROJECT="win-proj-1",
        )
        for exe in (
            r"C:\Program Files\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd",
            r"C:\tools\gcloud.exe",
        ):
            out = cloud_dispatch.with_billing_project(
                [exe, "run", "jobs", "execute", "j1", "--region=us-central1"],
                environ=env,
            )
            self.assertIn("--billing-project=win-proj-1", out, exe)

        # Reject invalid env key
        with self.assertRaises(ValueError):
            cloud_dispatch.build_gcloud_command(
                job_name="j1",
                tasks_count=1,
                parallelism=1,
                region="us-central1",
                project="p1",
                env_vars={"BAD KEY": "val"},
            )

        # Reject NUL in any env value
        with self.assertRaises(ValueError):
            cloud_dispatch.build_gcloud_command(
                job_name="j1",
                tasks_count=1,
                parallelism=1,
                region="us-central1",
                project="p1",
                env_vars={"TASK_BRIEF": "abc\x00def"},
            )

        # Reject unsafe REPO_URL characters
        for bad_url in (
            "https://github.com/org/repo.git?token=secret",
            "https://github.com/org/repo.git#frag",
            "https://github.com/org/repo.git##EVIL=1",
            "https://github.com/org/repo.git extra",
            "https://github.com/org/repo.git\nEVIL=1",
            "https://github.com/org/repo.git\rEVIL=1",
            "https://github.com/org/repo.git\x00",
        ):
            with self.subTest(bad_url=bad_url), self.assertRaises(ValueError):
                cloud_dispatch.build_gcloud_command(
                    job_name="j1",
                    tasks_count=1,
                    parallelism=1,
                    region="us-central1",
                    project="p1",
                    env_vars={"REPO_URL": bad_url},
                )

        # Dynamically select safe --update-env-vars delimiter when '##' appears in TASK_MANIFEST
        manifest_with_md = json.dumps([{"type": "agent", "brief": "## Heading\nFix bug"}])
        cmd_alt = cloud_dispatch.build_gcloud_command(
            job_name="j1",
            tasks_count=1,
            parallelism=1,
            region="us-central1",
            project="p1",
            env_vars={"REPO_URL": "https://github.com/org/repo.git", "TASK_MANIFEST": manifest_with_md},
        )
        env_arg = next(a for a in cmd_alt if a.startswith("--update-env-vars="))
        self.assertTrue(env_arg.startswith("--update-env-vars=^~#AGY#~^"), env_arg)
        raw_pairs = env_arg[len("--update-env-vars=^~#AGY#~^") :].split("~#AGY#~")
        self.assertEqual(
            raw_pairs,
            [
                "REPO_URL=https://github.com/org/repo.git",
                f"TASK_MANIFEST={manifest_with_md}",
            ],
        )

        # Fallback counter when both '##' and '~#AGY#~' appear
        cmd_alt2 = cloud_dispatch.build_gcloud_command(
            job_name="j1",
            tasks_count=1,
            parallelism=1,
            region="us-central1",
            project="p1",
            env_vars={"TASK_MANIFEST": "## heading and ~#AGY#~ marker"},
        )
        env_arg2 = next(a for a in cmd_alt2 if a.startswith("--update-env-vars="))
        self.assertTrue(env_arg2.startswith("--update-env-vars=^~#AGY2#~^"), env_arg2)

    def test_admission_normalizes_models_and_redacts_repo_urls(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            ws = Path(tmp_dir)
            (ws / ".agystack-cloud-policy.json").write_text(
                json.dumps(
                    {
                        "cloud_swarm_allowed": True,
                        "allowed_models": ["gemini-4-hydrogen"],
                        "allowed_repos": ["org/allowed-repo"],
                    }
                ),
                encoding="utf-8",
            )
            (ws / "agystack-runtime.json").write_text(
                json.dumps(
                    {
                        "runtime": "cloud-run",
                        "project_id": "p1",
                        "region": "us-central1",
                        "gcs_bucket": "bkt-1",
                        "secrets": {"GH_TOKEN": "agystack-gh-token:latest"},
                    }
                ),
                encoding="utf-8",
            )
            manifest = ws / "manifest.json"
            manifest.write_text(
                json.dumps(
                    [
                        {"type": "agent", "brief": "t1", "model": "gemini-4-hydrogen-medium"},
                        {"type": "agent", "brief": "t2", "model": "hydrogen"},
                    ]
                ),
                encoding="utf-8",
            )

            ok_res = cloud_dispatch.validate_cloud_admission(
                repo_dir=ws,
                model="gemini-4-hydrogen-medium",
                tasks=[
                    {"type": "agent", "brief": "t1", "model": "gemini-4-hydrogen-medium"},
                    {"type": "agent", "brief": "t2", "model": "hydrogen"},
                ],
                repo_url="https://github.com/org/allowed-repo.git",
                active_secret_keys={"GH_TOKEN"},
                confirm_cloud_cost=True,
                live_dispatch=True,
            )
            self.assertTrue(ok_res["allowed"], ok_res["violations"])

            bad_task_model_res = cloud_dispatch.validate_cloud_admission(
                repo_dir=ws,
                model="gemini-4-hydrogen",
                tasks=[{"type": "agent", "brief": "t1", "model": "bogus-model"}],
                repo_url="https://github.com/org/allowed-repo.git",
                active_secret_keys={"GH_TOKEN"},
                confirm_cloud_cost=True,
                live_dispatch=True,
            )
            self.assertFalse(bad_task_model_res["allowed"])
            self.assertEqual(len(bad_task_model_res["violations"]), 1)
            self.assertIn("bogus-model", bad_task_model_res["violations"][0])

            bad_top_model_res = cloud_dispatch.validate_cloud_admission(
                repo_dir=ws,
                model="gemini-4-neon-high",
                tasks=[{"type": "agent", "brief": "t1"}],
                repo_url="https://github.com/org/allowed-repo.git",
                active_secret_keys={"GH_TOKEN"},
                confirm_cloud_cost=True,
                live_dispatch=True,
            )
            self.assertFalse(bad_top_model_res["allowed"])
            self.assertEqual(len(bad_top_model_res["violations"]), 1)
            self.assertIn("gemini-4-neon-high", bad_top_model_res["violations"][0])

            with patch.object(cloud_dispatch, "resolve_swarm_model", side_effect=ValueError("unresolvable")):
                unres = cloud_dispatch.validate_cloud_admission(
                    repo_dir=ws,
                    model="unresolvable-model",
                    repo_url="https://github.com/org/allowed-repo.git",
                    active_secret_keys={"GH_TOKEN"},
                    confirm_cloud_cost=True,
                    live_dispatch=True,
                )
            self.assertFalse(unres["allowed"])
            self.assertTrue(any("not permitted" in v for v in unres["violations"]))

            leaked_repo = "https://x-access-token:ghp_secret123@github.com/org/evil-repo.git?token=qsecret#frag"
            leaked_origin = "https://user:originsecret@github.com/org/evil-origin.git?key=osecret#ofrag"
            redact_res = cloud_dispatch.validate_cloud_admission(
                repo_dir=ws,
                model="hydrogen",
                repo_url=leaked_repo,
                local_origin_url=leaked_origin,
                source_bundle_gcs=True,
                gcs_bucket="bkt-1",
                confirm_cloud_cost=True,
                live_dispatch=True,
            )
            self.assertFalse(redact_res["allowed"])
            joined_v = "\n".join(redact_res["violations"])
            for secret in ("ghp_secret123", "qsecret", "originsecret", "osecret", "#frag", "#ofrag"):
                self.assertNotIn(secret, joined_v)
            self.assertIn("https://github.com/org/evil-repo.git", joined_v)
            self.assertIn("https://github.com/org/evil-origin.git", joined_v)

            proc_show = subprocess.run(
                [
                    sys.executable,
                    str(CLOUD_SCRIPTS / "cloud_dispatch.py"),
                    "--show-policy",
                    "--model",
                    "hydrogen",
                    "--repo",
                    leaked_repo,
                    "--manifest",
                    str(manifest),
                ],
                cwd=str(ws),
                capture_output=True,
                text=True,
                check=False,
                env=_clean_remote_env(),
            )
            self.assertNotEqual(proc_show.returncode, 0)
            show_payload = json.loads(proc_show.stdout)
            self.assertFalse(show_payload["allowed"])
            show_v = "\n".join(show_payload["violations"]) + "\n" + proc_show.stderr
            self.assertNotIn("ghp_secret123", show_v)
            self.assertNotIn("qsecret", show_v)
            self.assertNotIn("#frag", show_v)
            self.assertIn("https://github.com/org/evil-repo.git", show_v)

            proc_dry = subprocess.run(
                [
                    sys.executable,
                    str(CLOUD_SCRIPTS / "cloud_dispatch.py"),
                    "--dry-run",
                    "--runtime",
                    "cloud-run",
                    "--model",
                    "hydrogen",
                    "--repo",
                    leaked_repo,
                    "--manifest",
                    str(manifest),
                ],
                cwd=str(ws),
                capture_output=True,
                text=True,
                check=False,
                env=_clean_remote_env(),
            )
            self.assertNotEqual(proc_dry.returncode, 0)
            self.assertNotIn("ghp_secret123", proc_dry.stderr)
            self.assertNotIn("qsecret", proc_dry.stderr)

    def test_setup_runtime_windows_gcloud_stem_and_native_swarm_effort_aliases(self):
        self.assertEqual(
            setup_runtime._extract_gcloud_subcommand_path(
                [r"C:\Program Files\Google\Cloud SDK\bin\gcloud.cmd", "run", "jobs", "execute", "j1"]
            ),
            ["run", "jobs", "execute", "j1"],
        )
        self.assertEqual(
            setup_runtime._extract_gcloud_subcommand_path(
                [r"C:\tools\gcloud.exe", "projects", "list"]
            ),
            ["projects", "list"],
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("neon-high", "native_swarm")["resolved"],
            "gemini-4-neon-high",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("carbon-high", "native_swarm")["resolved"],
            "gemini-4-carbon-high",
        )


if __name__ == "__main__":
    unittest.main()
