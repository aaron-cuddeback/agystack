import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "skills" / "setup-agystack" / "scripts"))
import setup_runtime


_OK_REQUIRED_DEPS = {
    "bun": {"installed": True, "version": "1.3.14", "ok": True, "error": None, "required": True},
    "gh": {"installed": True, "version": "2.97.0", "ok": True, "error": None, "required": True},
    "gt": {"installed": False, "version": None, "ok": False, "error": "not found", "required": False},
    "gcloud": {"installed": False, "version": None, "ok": False, "error": "not found", "required": False},
}


@contextlib.contextmanager
def isolated_home():
    with tempfile.TemporaryDirectory() as tmp_home:
        clean_env = os.environ.copy()
        clean_env["HOME"] = tmp_home
        clean_env["USERPROFILE"] = tmp_home
        clean_env["APPDATA"] = str(Path(tmp_home) / ".config")
        for key in (
            "HOMEDRIVE",
            "HOMEPATH",
            "ANTIGRAVITY_APP_DATA_DIR",
            "ANTIGRAVITY_CONVERSATION_ID",
            "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE",
            "CLOUDSDK_AUTH_ACCESS_TOKEN",
            "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
            "CLOUDSDK_CORE_PROJECT",
            "CLOUDSDK_BILLING_QUOTA_PROJECT",
            "CLOUDSDK_ACTIVE_CONFIG_NAME",
            "GCP_PROJECT",
            "GOOGLE_CLOUD_PROJECT",
            "VERTEXAI_PROJECT",
            "PROJECT_ID",
            "GOOGLE_APPLICATION_CREDENTIALS",
        ):
            clean_env.pop(key, None)
        with patch.dict(os.environ, clean_env, clear=True):
            yield Path(tmp_home).resolve()


class TestSetupRuntimeDoctor(unittest.TestCase):
    @patch("setup_runtime.run_cmd")
    def test_check_dependencies_all_installed(self, mock_run_cmd):
        def fake_run(cmd, *args, **kwargs):
            tool = cmd[0]
            if tool == "bun":
                return MagicMock(returncode=0, stdout="1.3.14\n", stderr="")
            elif tool == "gh":
                return MagicMock(
                    returncode=0,
                    stdout="gh version 2.97.0 (2026-07-31)\nhttps://github.com/cli/cli/releases/tag/v2.97.0\n",
                    stderr="",
                )
            elif tool == "gt":
                return MagicMock(returncode=0, stdout="Graphite CLI version 0.21.0\n", stderr="")
            elif tool == "gcloud":
                return MagicMock(returncode=0, stdout="Google Cloud SDK 583.0.0\n", stderr="")
            return MagicMock(returncode=1, stdout="", stderr="")

        mock_run_cmd.side_effect = fake_run

        deps = setup_runtime.check_dependencies()

        self.assertTrue(deps["bun"]["installed"])
        self.assertTrue(deps["bun"]["ok"])
        self.assertEqual(deps["bun"]["version"], "1.3.14")
        self.assertIsNone(deps["bun"]["error"])

        self.assertTrue(deps["gh"]["installed"])
        self.assertTrue(deps["gh"]["ok"])
        self.assertEqual(deps["gh"]["version"], "2.97.0")
        self.assertIsNone(deps["gh"]["error"])

        self.assertTrue(deps["gt"]["installed"])
        self.assertTrue(deps["gt"]["ok"])
        self.assertEqual(deps["gt"]["version"], "0.21.0")
        self.assertIsNone(deps["gt"]["error"])

        self.assertTrue(deps["gcloud"]["installed"])
        self.assertTrue(deps["gcloud"]["ok"])
        self.assertEqual(deps["gcloud"]["version"], "583.0.0")
        self.assertIsNone(deps["gcloud"]["error"])

    @patch("setup_runtime.run_cmd")
    def test_check_dependencies_missing_all(self, mock_run_cmd):
        mock_run_cmd.return_value = MagicMock(returncode=127, stdout="", stderr="command not found")

        deps = setup_runtime.check_dependencies()

        for tool in ["bun", "gh", "gt", "gcloud"]:
            self.assertFalse(deps[tool]["installed"], f"{tool} should not be installed")
            self.assertFalse(deps[tool]["ok"], f"{tool} ok should be False")
            self.assertIsNone(deps[tool]["version"])
            self.assertIsNotNone(deps[tool]["error"])

    @patch("setup_runtime.run_cmd")
    def test_check_dependencies_bun_version_too_low(self, mock_run_cmd):
        def fake_run(cmd, *args, **kwargs):
            tool = cmd[0]
            if tool == "bun":
                return MagicMock(returncode=0, stdout="0.9.4\n", stderr="")
            elif tool == "gh":
                return MagicMock(returncode=0, stdout="gh version 2.50.0\n", stderr="")
            return MagicMock(returncode=1, stdout="", stderr="")

        mock_run_cmd.side_effect = fake_run

        deps = setup_runtime.check_dependencies()

        self.assertTrue(deps["bun"]["installed"])
        self.assertEqual(deps["bun"]["version"], "0.9.4")
        self.assertFalse(deps["bun"]["ok"])
        self.assertIn("1.0+", deps["bun"]["error"])

    @patch("setup_runtime.run_cmd")
    def test_check_dependencies_custom_runner(self, mock_run_cmd):
        def custom_runner(cmd, check=False):
            if cmd[0] == "bun":
                return MagicMock(returncode=0, stdout="v1.1.0\n", stderr="")
            return MagicMock(returncode=1, stdout="", stderr="")

        deps = setup_runtime.check_dependencies(run_cmd_fn=custom_runner)
        self.assertTrue(deps["bun"]["installed"])
        self.assertTrue(deps["bun"]["ok"])
        self.assertEqual(deps["bun"]["version"], "1.1.0")
        self.assertFalse(deps["gh"]["installed"])

    @patch("setup_runtime.run_cmd")
    def test_check_dependencies_malformed_version_output(self, mock_run_cmd):
        mock_run_cmd.return_value = MagicMock(
            returncode=0,
            stdout="warning: check updates failed\n",
            stderr="",
        )
        deps = setup_runtime.check_dependencies()
        self.assertTrue(deps["gh"]["installed"])
        self.assertFalse(deps["gh"]["ok"])
        self.assertIsNone(deps["gh"]["version"])
        self.assertIn("Failed to parse gh version", deps["gh"]["error"])

    @patch("setup_runtime.run_cmd")
    def test_check_dependencies_preserves_unexpected_exceptions(self, mock_run_cmd):
        mock_run_cmd.side_effect = PermissionError("Permission denied")
        deps = setup_runtime.check_dependencies()
        self.assertFalse(deps["bun"]["installed"])
        self.assertFalse(deps["bun"]["ok"])
        self.assertIsNone(deps["bun"]["version"])
        self.assertIn("Permission denied", deps["bun"]["error"])
        self.assertNotIn("not found on PATH", deps["bun"]["error"])

    @patch("setup_runtime.check_dependencies")
    def test_doctor_main_exit_success(self, mock_check_deps):
        mock_check_deps.return_value = {
            "bun": {"installed": True, "version": "1.3.14", "ok": True, "error": None, "required": True},
            "gh": {"installed": True, "version": "2.97.0", "ok": True, "error": None, "required": True},
            "gt": {"installed": False, "version": None, "ok": False, "error": "not found", "required": False},
            "gcloud": {"installed": False, "version": None, "ok": False, "error": "not found", "required": False},
        }

        with isolated_home():
            with patch("sys.argv", ["setup_runtime.py", "--doctor"]):
                with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                    with self.assertRaises(SystemExit) as cm:
                        setup_runtime.main()
                    self.assertEqual(cm.exception.code, 0)
                    output = json.loads(mock_out.getvalue().strip())
                    self.assertTrue(output["bun"]["ok"])
                    self.assertTrue(output["gh"]["ok"])

    @patch("setup_runtime.check_dependencies")
    def test_doctor_main_exit_failure_missing_gh(self, mock_check_deps):
        mock_check_deps.return_value = {
            "bun": {"installed": True, "version": "1.3.14", "ok": True, "error": None, "required": True},
            "gh": {"installed": False, "version": None, "ok": False, "error": "gh not found", "required": True},
            "gt": {"installed": True, "version": "0.21.0", "ok": True, "error": None, "required": False},
            "gcloud": {"installed": True, "version": "583.0.0", "ok": True, "error": None, "required": False},
        }

        with isolated_home():
            with patch("sys.argv", ["setup_runtime.py", "--doctor"]):
                with patch("sys.stdout", new_callable=io.StringIO):
                    with self.assertRaises(SystemExit) as cm:
                        setup_runtime.main()
                    self.assertEqual(cm.exception.code, 1)

    @patch("setup_runtime.check_dependencies")
    def test_doctor_main_exit_failure_bun_sub_v1(self, mock_check_deps):
        mock_check_deps.return_value = {
            "bun": {"installed": True, "version": "0.8.0", "ok": False, "error": "v1.0+ required", "required": True},
            "gh": {"installed": True, "version": "2.97.0", "ok": True, "error": None, "required": True},
        }

        with isolated_home():
            with patch("sys.argv", ["setup_runtime.py", "--doctor"]):
                with patch("sys.stdout", new_callable=io.StringIO):
                    with self.assertRaises(SystemExit) as cm:
                        setup_runtime.main()
                    self.assertEqual(cm.exception.code, 1)

    @patch("setup_runtime.check_dependencies")
    def test_doctor_main_evaluates_all_required_metadata(self, mock_check_deps):
        mock_check_deps.return_value = {
            "bun": {"installed": True, "version": "1.3.14", "ok": True, "error": None, "required": True},
            "gh": {"installed": True, "version": "2.97.0", "ok": True, "error": None, "required": True},
            "gt": {"installed": False, "version": None, "ok": False, "error": "not found", "required": False},
            "gcloud": {"installed": False, "version": None, "ok": False, "error": "not found", "required": False},
        }
        with isolated_home():
            with patch("sys.argv", ["setup_runtime.py", "--doctor"]):
                with patch("sys.stdout", new_callable=io.StringIO):
                    with self.assertRaises(SystemExit) as cm:
                        setup_runtime.main()
                    self.assertEqual(cm.exception.code, 0)

            mock_check_deps.return_value = {
                "bun": {"installed": True, "version": "1.3.14", "ok": True, "error": None, "required": True},
                "gh": {"installed": False, "version": None, "ok": False, "error": "gh not found", "required": True},
                "gt": {"installed": True, "version": "0.21.0", "ok": True, "error": None, "required": False},
                "gcloud": {"installed": True, "version": "583.0.0", "ok": True, "error": None, "required": False},
            }
            with patch("sys.argv", ["setup_runtime.py", "--doctor"]):
                with patch("sys.stdout", new_callable=io.StringIO):
                    with self.assertRaises(SystemExit) as cm:
                        setup_runtime.main()
                    self.assertEqual(cm.exception.code, 1)


class TestSetupRuntimeProvisioning(unittest.TestCase):
    @patch("setup_runtime.write_runtime_config")
    @patch("setup_runtime.run_cmd")
    def test_run_provisioning_autoresolves_scripts_dir(self, mock_run_cmd, mock_write_cfg):
        mock_run_cmd.return_value = MagicMock(returncode=0, stdout="", stderr="")

        expected_scripts_dir = str(Path(setup_runtime.__file__).resolve().parents[2] / "cloud-swarm" / "scripts")
        self.assertTrue(
            (Path(expected_scripts_dir) / "Dockerfile").is_file(),
            f"Expected Dockerfile to exist at {expected_scripts_dir}",
        )

        for invalid_dir in ["", "/nonexistent/invalid/dir", None]:
            mock_run_cmd.reset_mock()
            setup_runtime.run_provisioning(
                project_id="test-proj-autoresolve",
                scripts_dir=invalid_dir,
            )

            all_cmds = [call[0][0] for call in mock_run_cmd.call_args_list]
            build_cmd = next(cmd for cmd in all_cmds if len(cmd) > 2 and cmd[0:3] == ["gcloud", "builds", "submit"])
            self.assertEqual(
                build_cmd[4],
                expected_scripts_dir,
                f"scripts_dir did not resolve to expected directory for input '{invalid_dir}'",
            )

    @patch("setup_runtime.write_runtime_config")
    @patch("setup_runtime.run_cmd")
    def test_run_provisioning_preserves_valid_scripts_dir(self, mock_run_cmd, mock_write_cfg):
        mock_run_cmd.return_value = MagicMock(returncode=0, stdout="", stderr="")

        valid_dir = str(Path(setup_runtime.__file__).resolve().parents[2] / "cloud-swarm" / "scripts")
        setup_runtime.run_provisioning(
            project_id="test-proj-valid",
            scripts_dir=valid_dir,
        )
        all_cmds = [call[0][0] for call in mock_run_cmd.call_args_list]
        build_cmd = next(cmd for cmd in all_cmds if len(cmd) > 2 and cmd[0:3] == ["gcloud", "builds", "submit"])
        self.assertEqual(build_cmd[4], valid_dir)


class TestSetupRuntimeSecretManager(unittest.TestCase):
    @patch("setup_runtime.run_cmd")
    def test_enable_apis_includes_secretmanager(self, mock_run_cmd):
        mock_run_cmd.return_value = MagicMock(returncode=0, stdout="", stderr="")
        setup_runtime.enable_apis("test-proj")
        all_cmds = [call[0][0] for call in mock_run_cmd.call_args_list]
        enable_cmd = next(cmd for cmd in all_cmds if cmd[0:3] == ["gcloud", "services", "enable"])
        self.assertIn("secretmanager.googleapis.com", enable_cmd)

    @patch("setup_runtime.run_cmd")
    def test_ensure_secret_manager_creates_and_binds(self, mock_run_cmd):
        describe_res = MagicMock(returncode=1, stdout="", stderr="Secret not found")
        create_res = MagicMock(returncode=0, stdout="", stderr="")
        bind_res = MagicMock(returncode=0, stdout="", stderr="")
        mock_run_cmd.side_effect = [describe_res, create_res, bind_res]

        secret_name = setup_runtime.ensure_secret_manager(
            project_id="test-proj",
            secret_name="agystack-gh-token",
            service_account="test-sa@developer.gserviceaccount.com",
        )
        self.assertEqual(secret_name, "agystack-gh-token")
        self.assertEqual(mock_run_cmd.call_count, 3)

    @patch("setup_runtime.run_cmd")
    def test_configure_iam_permissions_includes_secret_accessor(self, mock_run_cmd):
        mock_run_cmd.return_value = MagicMock(returncode=0, stdout="", stderr="")
        setup_runtime.configure_iam_permissions("test-proj", "sa@developer.gserviceaccount.com")
        all_cmds = [call[0][0] for call in mock_run_cmd.call_args_list]
        roles = [next(arg.split("=")[1] for arg in cmd if arg.startswith("--role=")) for cmd in all_cmds if len(cmd) > 3 and cmd[0:3] == ["gcloud", "projects", "add-iam-policy-binding"]]
        self.assertIn("roles/secretmanager.secretAccessor", roles)


class TestSetupRuntimePythonDependencies(unittest.TestCase):
    def test_check_python_dependencies_all_present(self):
        mock_mod = MagicMock()
        mock_mod.__version__ = "1.2.3"

        def fake_import(name):
            return mock_mod

        deps = setup_runtime.check_python_dependencies(import_fn=fake_import)
        for pkg in ["google-cloud-storage", "google-genai", "google-cloud-run"]:
            self.assertIn("required", deps[pkg])
            self.assertIn(pkg, deps)
            self.assertTrue(deps[pkg]["installed"])
            self.assertTrue(deps[pkg]["ok"])
            self.assertEqual(deps[pkg]["version"], "1.2.3")
            self.assertIsNone(deps[pkg]["error"])

    def test_check_python_dependencies_missing_import(self):
        def fake_import(name):
            raise ImportError(f"No module named {name}")

        deps = setup_runtime.check_python_dependencies(import_fn=fake_import)
        for pkg in ["google-cloud-storage", "google-genai", "google-cloud-run", "anthropic[vertex]"]:
            self.assertFalse(deps[pkg]["installed"])
            self.assertTrue(deps[pkg]["ok"])
            self.assertIsNone(deps[pkg]["version"])
            self.assertIn(f"pip install {pkg}", deps[pkg]["error"])

    def test_check_python_dependencies_unexpected_exception(self):
        def fake_import(name):
            raise RuntimeError("Unexpected import failure")

        deps = setup_runtime.check_python_dependencies(import_fn=fake_import)
        for pkg in ["google-cloud-storage", "google-genai", "google-cloud-run", "anthropic[vertex]"]:
            self.assertFalse(deps[pkg]["installed"])
            self.assertTrue(deps[pkg]["ok"])
            self.assertIn("Unexpected import failure", deps[pkg]["error"])

    @patch("setup_runtime.run_cmd")
    def test_check_dependencies_includes_python(self, mock_run_cmd):
        mock_run_cmd.return_value = MagicMock(returncode=0, stdout="1.0.0\n", stderr="")
        mock_mod = MagicMock()
        mock_mod.__version__ = "2.0.0"

        deps = setup_runtime.check_dependencies(import_fn=lambda name: mock_mod)
        self.assertIn("google-cloud-storage", deps)
        self.assertTrue(deps["google-cloud-storage"]["ok"])

    @patch("setup_runtime.run_cmd")
    def test_check_dependencies_can_exclude_python(self, mock_run_cmd):
        mock_run_cmd.return_value = MagicMock(returncode=0, stdout="1.0.0\n", stderr="")
        deps = setup_runtime.check_dependencies(include_python=False)
        self.assertNotIn("google-cloud-storage", deps)


class TestBuildAndDeployWorkerStaging(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.temp_dir.name).resolve()

        self.skills_dir = self.repo_root / "skills"
        self.swarm_scripts_dir = self.skills_dir / "cloud-swarm" / "scripts"
        self.swarm_scripts_dir.mkdir(parents=True, exist_ok=True)
        (self.swarm_scripts_dir / "Dockerfile").write_text("FROM python:3.11-slim\n", encoding="utf-8")

        self.other_skill_dir = self.skills_dir / "poteto-mode"
        self.other_skill_dir.mkdir(parents=True, exist_ok=True)
        (self.other_skill_dir / "SKILL.md").write_text("# Poteto Mode\n", encoding="utf-8")

        (self.skills_dir / ".git").mkdir(parents=True, exist_ok=True)
        (self.skills_dir / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (self.skills_dir / "__pycache__").mkdir(parents=True, exist_ok=True)
        (self.skills_dir / "__pycache__" / "cached.pyc").write_text("bytecode", encoding="utf-8")
        (self.skills_dir / ".pytest_cache").mkdir(parents=True, exist_ok=True)
        (self.skills_dir / ".pytest_cache" / "v").write_text("cache", encoding="utf-8")
        (self.skills_dir / ".ruff_cache").mkdir(parents=True, exist_ok=True)
        (self.skills_dir / ".ruff_cache" / "r").write_text("cache", encoding="utf-8")
        (self.skills_dir / "node_modules").mkdir(parents=True, exist_ok=True)
        (self.skills_dir / "node_modules" / "pkg.json").write_text("{}", encoding="utf-8")
        (self.skills_dir / ".venv").mkdir(parents=True, exist_ok=True)
        (self.skills_dir / ".venv" / "pyvenv.cfg").write_text("home = /bin\n", encoding="utf-8")
        (self.skills_dir / "venv").mkdir(parents=True, exist_ok=True)
        (self.skills_dir / "venv" / "pyvenv.cfg").write_text("home = /bin\n", encoding="utf-8")

        self.rules_dir = self.repo_root / "rules"
        self.rules_dir.mkdir(parents=True, exist_ok=True)
        (self.rules_dir / "AGENTS.md").write_text("# Agent Rules\n", encoding="utf-8")

        self.agents_dir = self.repo_root / "agents"
        self.agents_dir.mkdir(parents=True, exist_ok=True)
        (self.agents_dir / "poteto-agent.md").write_text("# Poteto Agent\n", encoding="utf-8")

    def tearDown(self):
        self.temp_dir.cleanup()

    @patch("setup_runtime.run_cmd")
    def test_build_and_deploy_worker_staging_no_recursion(self, mock_run_cmd):
        observed_staged = {}

        def fake_run(cmd, *args, **kwargs):
            if len(cmd) > 2 and cmd[0:3] == ["gcloud", "builds", "submit"]:
                staged_skills = self.swarm_scripts_dir / "skills"
                staged_rules = self.swarm_scripts_dir / "rules"
                staged_agents = self.swarm_scripts_dir / "agents"

                observed_staged["staged_skills_exists"] = staged_skills.is_dir()
                observed_staged["staged_rules_exists"] = staged_rules.is_dir()
                observed_staged["staged_agents_exists"] = staged_agents.is_dir()
                observed_staged["other_skill_copied"] = (staged_skills / "poteto-mode" / "SKILL.md").is_file()
                observed_staged["recursion_prevented"] = not (staged_skills / "cloud-swarm" / "scripts").exists()
                observed_staged["git_ignored"] = not (staged_skills / ".git").exists()
                observed_staged["pycache_ignored"] = not (staged_skills / "__pycache__").exists()
                observed_staged["pytest_cache_ignored"] = not (staged_skills / ".pytest_cache").exists()
                observed_staged["ruff_cache_ignored"] = not (staged_skills / ".ruff_cache").exists()
                observed_staged["node_modules_ignored"] = not (staged_skills / "node_modules").exists()
                observed_staged["dot_venv_ignored"] = not (staged_skills / ".venv").exists()
                observed_staged["venv_ignored"] = not (staged_skills / "venv").exists()
                observed_staged["rules_file_copied"] = (staged_rules / "AGENTS.md").is_file()
                observed_staged["agents_file_copied"] = (staged_agents / "poteto-agent.md").is_file()
            return MagicMock(returncode=0, stdout="{}", stderr="")

        mock_run_cmd.side_effect = fake_run

        setup_runtime.build_and_deploy_worker(
            project_id="test-proj-staging",
            region="us-central1",
            image_tag="us-central1-docker.pkg.dev/test-proj-staging/agystack/worker:latest",
            scripts_dir=str(self.swarm_scripts_dir),
            job_name="test-job",
        )

        for key, val in observed_staged.items():
            self.assertTrue(val, f"Expected {key} to be True")

        self.assertFalse((self.swarm_scripts_dir / "skills").exists())
        self.assertFalse((self.swarm_scripts_dir / "rules").exists())
        self.assertFalse((self.swarm_scripts_dir / "agents").exists())

    @patch("setup_runtime.run_cmd")
    def test_build_and_deploy_worker_cleans_existing_dst_first(self, mock_run_cmd):
        stale_dst = self.swarm_scripts_dir / "skills"
        stale_dst.mkdir(parents=True, exist_ok=True)
        stale_file = stale_dst / "stale_leftover.txt"
        stale_file.write_text("stale data", encoding="utf-8")

        observed_stale_cleaned = {}

        def fake_run(cmd, *args, **kwargs):
            if len(cmd) > 2 and cmd[0:3] == ["gcloud", "builds", "submit"]:
                staged_skills = self.swarm_scripts_dir / "skills"
                observed_stale_cleaned["stale_cleaned"] = not (staged_skills / "stale_leftover.txt").exists()
                observed_stale_cleaned["new_skill_copied"] = (staged_skills / "poteto-mode" / "SKILL.md").is_file()
            return MagicMock(returncode=0, stdout="{}", stderr="")

        mock_run_cmd.side_effect = fake_run

        setup_runtime.build_and_deploy_worker(
            project_id="test-proj-cleanup",
            region="us-central1",
            image_tag="us-central1-docker.pkg.dev/test-proj-cleanup/agystack/worker:latest",
            scripts_dir=str(self.swarm_scripts_dir),
            job_name="test-job",
        )

        self.assertTrue(observed_stale_cleaned.get("stale_cleaned"))
        self.assertTrue(observed_stale_cleaned.get("new_skill_copied"))
        self.assertFalse((self.swarm_scripts_dir / "skills").exists())

    @patch("setup_runtime.run_cmd")
    def test_build_and_deploy_worker_cleans_staged_dirs_on_error(self, mock_run_cmd):
        def fake_run(cmd, *args, **kwargs):
            if len(cmd) > 2 and cmd[0:3] == ["gcloud", "builds", "submit"]:
                raise RuntimeError("Cloud Build failed abruptly")
            return MagicMock(returncode=0, stdout="{}", stderr="")

        mock_run_cmd.side_effect = fake_run

        with self.assertRaises(RuntimeError):
            setup_runtime.build_and_deploy_worker(
                project_id="test-proj-error",
                region="us-central1",
                image_tag="us-central1-docker.pkg.dev/test-proj-error/agystack/worker:latest",
                scripts_dir=str(self.swarm_scripts_dir),
                job_name="test-job",
            )

        self.assertFalse((self.swarm_scripts_dir / "skills").exists())
        self.assertFalse((self.swarm_scripts_dir / "rules").exists())
        self.assertFalse((self.swarm_scripts_dir / "agents").exists())

    @patch("setup_runtime.run_cmd")
    def test_build_and_deploy_worker_flat_gemini_skills_avoids_sibling_copy_and_creates_empty_dirs(self, mock_run_cmd):
        with isolated_home() as tmp_home:
            flat_skills = tmp_home / ".gemini" / "skills"
            scripts_dir = flat_skills / "cloud-swarm" / "scripts"
            scripts_dir.mkdir(parents=True, exist_ok=True)
            (scripts_dir / "Dockerfile").write_text("FROM python:3.11-slim\n", encoding="utf-8")
            (scripts_dir / "cloud_worker.py").write_text("# worker\n", encoding="utf-8")
            (flat_skills / "setup-agystack" / "scripts").mkdir(parents=True, exist_ok=True)
            (flat_skills / "setup-agystack" / "scripts" / "setup_runtime.py").write_text("# setup\n", encoding="utf-8")
            for idx in range(69):
                unrelated = flat_skills / f"unrelated-skill-{idx:02d}"
                unrelated.mkdir(parents=True, exist_ok=True)
                (unrelated / "SKILL.md").write_text(f"# Unrelated {idx}\n", encoding="utf-8")

            observed = {}

            def fake_run(cmd, *args, **kwargs):
                if len(cmd) > 2 and cmd[0:3] == ["gcloud", "builds", "submit"]:
                    staged_skills = scripts_dir / "skills"
                    staged_rules = scripts_dir / "rules"
                    staged_agents = scripts_dir / "agents"
                    observed["skills_is_dir"] = staged_skills.is_dir()
                    observed["rules_is_dir"] = staged_rules.is_dir()
                    observed["agents_is_dir"] = staged_agents.is_dir()
                    observed["skills_entries"] = [p.name for p in staged_skills.iterdir()]
                    observed["rules_entries"] = [p.name for p in staged_rules.iterdir()]
                    observed["agents_entries"] = [p.name for p in staged_agents.iterdir()]
                    observed["worker_present"] = (scripts_dir / "cloud_worker.py").is_file()
                return MagicMock(returncode=0, stdout="{}", stderr="")

            mock_run_cmd.side_effect = fake_run

            setup_runtime.build_and_deploy_worker(
                project_id="test-proj-flat",
                region="us-central1",
                image_tag="us-central1-docker.pkg.dev/test-proj-flat/agystack/worker:latest",
                scripts_dir=str(scripts_dir),
                job_name="test-job",
            )

            self.assertTrue(observed["skills_is_dir"])
            self.assertTrue(observed["rules_is_dir"])
            self.assertTrue(observed["agents_is_dir"])
            self.assertTrue(observed["worker_present"])
            self.assertEqual(observed["skills_entries"], [])
            self.assertEqual(observed["rules_entries"], [])
            self.assertEqual(observed["agents_entries"], [])
            self.assertFalse((scripts_dir / "skills").exists())
            self.assertFalse((scripts_dir / "rules").exists())
            self.assertFalse((scripts_dir / "agents").exists())

    @patch("setup_runtime.run_cmd")
    def test_build_and_deploy_worker_plugin_root_creates_empty_missing_rules_and_agents(self, mock_run_cmd):
        with tempfile.TemporaryDirectory() as tmp_dir:
            plugin_root = Path(tmp_dir).resolve()
            (plugin_root / "plugin.json").write_text('{"name": "agystack"}\n', encoding="utf-8")
            scripts_dir = plugin_root / "skills" / "cloud-swarm" / "scripts"
            scripts_dir.mkdir(parents=True, exist_ok=True)
            (scripts_dir / "Dockerfile").write_text("FROM python:3.11-slim\n", encoding="utf-8")
            other_skill = plugin_root / "skills" / "poteto-mode"
            other_skill.mkdir(parents=True, exist_ok=True)
            (other_skill / "SKILL.md").write_text("# Poteto Mode\n", encoding="utf-8")

            observed = {}

            def fake_run(cmd, *args, **kwargs):
                if len(cmd) > 2 and cmd[0:3] == ["gcloud", "builds", "submit"]:
                    staged_skills = scripts_dir / "skills"
                    staged_rules = scripts_dir / "rules"
                    staged_agents = scripts_dir / "agents"
                    observed["skill_copied"] = (staged_skills / "poteto-mode" / "SKILL.md").is_file()
                    observed["rules_created_empty"] = staged_rules.is_dir() and list(staged_rules.iterdir()) == []
                    observed["agents_created_empty"] = staged_agents.is_dir() and list(staged_agents.iterdir()) == []
                return MagicMock(returncode=0, stdout="{}", stderr="")

            mock_run_cmd.side_effect = fake_run

            setup_runtime.build_and_deploy_worker(
                project_id="test-proj-opt-dirs",
                region="us-central1",
                image_tag="us-central1-docker.pkg.dev/test-proj-opt-dirs/agystack/worker:latest",
                scripts_dir=str(scripts_dir),
                job_name="test-job",
            )

            self.assertTrue(observed["skill_copied"])
            self.assertTrue(observed["rules_created_empty"])
            self.assertTrue(observed["agents_created_empty"])
            self.assertFalse((scripts_dir / "skills").exists())
            self.assertFalse((scripts_dir / "rules").exists())
            self.assertFalse((scripts_dir / "agents").exists())


class TestSetupRuntimePlatformValidation(unittest.TestCase):
    def test_check_hook_contract_success(self):
        res = setup_runtime.check_hook_contract()
        self.assertTrue(res["installed"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["decision"], "deny")
        self.assertIsNone(res["error"])
        self.assertTrue(res["required"])
        self.assertTrue(Path(res["path"]).is_file())

    def test_check_hook_contract_missing_file(self):
        res = setup_runtime.check_hook_contract(hook_path="/nonexistent/path/pre_tool_safety.py")
        self.assertFalse(res["installed"])
        self.assertFalse(res["ok"])
        self.assertIsNone(res["decision"])
        self.assertIn("not found", res["error"])

    def test_check_hook_contract_unexpected_decision(self):
        fake_proc = MagicMock(returncode=0, stdout=json.dumps({"decision": "allow"}), stderr="")
        res = setup_runtime.check_hook_contract(
            hook_path=Path(__file__).resolve().parent.parent / "skills" / "poteto-mode" / "scripts" / "hooks" / "pre_tool_safety.py",
            run_cmd_fn=lambda *args, **kwargs: fake_proc,
        )
        self.assertTrue(res["installed"])
        self.assertFalse(res["ok"])
        self.assertEqual(res["decision"], "allow")
        self.assertIn("Expected decision 'deny'", res["error"])

    def test_check_artifact_dir_writable_success(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            res = setup_runtime.check_artifact_dir(brain_dir=tmp_dir)
            self.assertTrue(res["installed"])
            self.assertTrue(res["ok"])
            self.assertTrue(res["writable"])
            self.assertIsNone(res["error"])
            self.assertEqual(res["path"], str(Path(tmp_dir).resolve()))

    def test_check_artifact_dir_not_writable(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            with patch.object(Path, "write_text", side_effect=PermissionError("Permission denied")):
                res = setup_runtime.check_artifact_dir(brain_dir=tmp_dir)
                self.assertTrue(res["installed"])
                self.assertFalse(res["ok"])
                self.assertFalse(res["writable"])
                self.assertIn("not writable", res["error"])

    def test_parse_model_config_success(self):
        with isolated_home():
            res = setup_runtime.parse_model_config()
            self.assertTrue(res["installed"])
            self.assertTrue(res["ok"])
            self.assertGreater(res["roles_count"], 0)
            self.assertIn("arena runners", res["roles"])
            self.assertEqual(res["roles"]["arena runners"], ["inherit", "flash", "pro"])
            self.assertIn("swarm workers", res["roles"])
            self.assertEqual(res["roles"]["swarm workers"], ["flash"])
            self.assertIn("feature", res["roles"])
            self.assertEqual(res["roles"]["feature"], ["inherit"])


    def test_check_skill_collisions_absent(self):
        with tempfile.TemporaryDirectory() as tmp_root:
            (Path(tmp_root) / "skills" / "poteto-mode").mkdir(parents=True, exist_ok=True)
            res = setup_runtime.check_skill_collisions(plugin_root=tmp_root)
            self.assertTrue(res["ok"])
            self.assertFalse(res["collision"])
            self.assertIsNone(res["error"])
            self.assertTrue(res["required"])
            self.assertEqual(res["path"], str((Path(tmp_root).resolve() / "skills" / "swarm")))

        repo_res = setup_runtime.check_skill_collisions()
        self.assertTrue(repo_res["ok"])
        self.assertFalse(repo_res["collision"])

    def test_check_skill_collisions_present(self):
        with tempfile.TemporaryDirectory() as tmp_root:
            swarm_dir = Path(tmp_root) / "skills" / "swarm"
            swarm_dir.mkdir(parents=True, exist_ok=True)
            res = setup_runtime.check_skill_collisions(plugin_root=tmp_root)
            self.assertFalse(res["ok"])
            self.assertTrue(res["collision"])
            self.assertTrue(res["required"])
            self.assertEqual(res["path"], str(swarm_dir.resolve()))
            self.assertIn("Legacy skills/swarm directory shadows Antigravity built-in swarm", res["error"])
            self.assertIn(str(swarm_dir.resolve()), res["error"])

    def test_parse_model_config_missing_file(self):
        res = setup_runtime.parse_model_config(config_path="/nonexistent/agystack-models.md")
        self.assertFalse(res["installed"])
        self.assertFalse(res["ok"])
        self.assertEqual(res["roles_count"], 0)
        self.assertIn("not found", res["error"])

    def test_parse_model_config_empty_file(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            empty_file = Path(tmp_dir) / "agystack-models.md"
            empty_file.write_text("# only comments\n\n", encoding="utf-8")
            res = setup_runtime.parse_model_config(config_path=str(empty_file))
            self.assertTrue(res["installed"])
            self.assertFalse(res["ok"])
            self.assertEqual(res["roles_count"], 0)
            self.assertIn("No model roles defined", res["error"])

    def test_check_platform_all_passing(self):
        with isolated_home() as tmp_home:
            res = setup_runtime.check_platform()
            self.assertTrue(res["ok"])
            self.assertTrue(res["hook_contract"]["ok"])
            self.assertEqual(res["hook_contract"]["decision"], "deny")
            self.assertTrue(res["artifact_dir"]["ok"])
            self.assertTrue(res["artifact_dir"]["writable"])
            self.assertTrue(Path(res["artifact_dir"]["path"]).is_relative_to(tmp_home))
            self.assertTrue(res["model_config"]["ok"])
            self.assertEqual(res["model_config"]["path"], str((REPO_ROOT / "agystack-models.md").resolve()))
            self.assertTrue(res["skill_collisions"]["ok"])
            self.assertFalse(res["skill_collisions"]["collision"])

    @patch("setup_runtime.check_dependencies", return_value=_OK_REQUIRED_DEPS)
    def test_doctor_platform_overall_status_ok_exit_0(self, _mock_deps):
        with isolated_home() as tmp_home:
            with patch("sys.argv", ["setup_runtime.py", "--doctor"]):
                with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                    with self.assertRaises(SystemExit) as cm:
                        setup_runtime.main()
                    self.assertEqual(cm.exception.code, 0)
                    report = json.loads(mock_out.getvalue().strip())
                    self.assertEqual(report["status"], "OK")
                    self.assertTrue(report["platform"]["ok"])
                    self.assertEqual(report["safety_hook"]["decision"], "deny")
                    self.assertTrue(report["artifact_dir"]["writable"])
                    self.assertTrue(Path(report["artifact_dir"]["path"]).is_relative_to(tmp_home))
                    self.assertEqual(report["model_config"]["path"], str((REPO_ROOT / "agystack-models.md").resolve()))
                    self.assertIn("arena runners", report["model_config"]["roles"])
                    self.assertIn("swarm workers", report["model_config"]["roles"])
                    self.assertTrue(report["skill_collisions"]["ok"])

    def test_doctor_platform_failure_exits_1(self):
        with isolated_home():
            with patch(
                "setup_runtime.check_hook_contract",
                return_value={"ok": False, "required": True, "error": "Hook failure"},
            ):
                with patch("sys.argv", ["setup_runtime.py", "--doctor"]):
                    with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                        with self.assertRaises(SystemExit) as cm:
                            setup_runtime.main()
                        self.assertEqual(cm.exception.code, 1)
                        report = json.loads(mock_out.getvalue().strip())
                        self.assertEqual(report["status"], "ERROR")
                        self.assertFalse(report["platform"]["ok"])


class TestSetupRuntimeProvisioner(unittest.TestCase):
    def setUp(self):
        self.temp_dir_obj = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self.temp_dir_obj.name)

    def tearDown(self):
        self.temp_dir_obj.cleanup()

    @patch("setup_runtime.run_cmd")
    def test_enable_apis_includes_storage(self, mock_run_cmd):
        mock_run_cmd.return_value = MagicMock(returncode=0, stdout="", stderr="")
        setup_runtime.enable_apis("my-project-123")
        mock_run_cmd.assert_called_once()
        cmd = mock_run_cmd.call_args[0][0]
        self.assertEqual(cmd[0:3], ["gcloud", "services", "enable"])
        self.assertIn("storage.googleapis.com", cmd)
        self.assertIn("run.googleapis.com", cmd)
        self.assertIn("artifactregistry.googleapis.com", cmd)
        self.assertIn("cloudbuild.googleapis.com", cmd)
        self.assertIn("aiplatform.googleapis.com", cmd)
        self.assertIn("--project=my-project-123", cmd)

    @patch("setup_runtime.run_cmd")
    def test_ensure_gcs_bucket_creates_if_not_exists(self, mock_run_cmd):
        describe_res = MagicMock(returncode=1, stdout="", stderr="Bucket not found")
        create_res = MagicMock(returncode=0, stdout="", stderr="")
        bind_res = MagicMock(returncode=0, stdout="", stderr="")
        mock_run_cmd.side_effect = [describe_res, create_res, bind_res]

        bucket_name = setup_runtime.ensure_gcs_bucket("my-new-bucket", "my-project-123", "us-central1")
        self.assertEqual(bucket_name, "my-new-bucket")
        self.assertEqual(mock_run_cmd.call_count, 3)
        describe_cmd = mock_run_cmd.call_args_list[0][0][0]
        self.assertEqual(describe_cmd, ["gcloud", "storage", "buckets", "describe", "gs://my-new-bucket"])
        create_cmd = mock_run_cmd.call_args_list[1][0][0]
        self.assertEqual(
            create_cmd,
            [
                "gcloud", "storage", "buckets", "create", "gs://my-new-bucket",
                "--project=my-project-123", "--location=us-central1", "--uniform-bucket-level-access",
            ],
        )
        bind_cmd = mock_run_cmd.call_args_list[2][0][0]
        self.assertEqual(
            bind_cmd,
            [
                "gcloud", "storage", "buckets", "add-iam-policy-binding", "gs://my-new-bucket",
                "--member=projectOwner:my-project-123", "--role=roles/storage.objectAdmin", "--project=my-project-123",
            ],
        )

    @patch("setup_runtime.run_cmd")
    def test_ensure_gcs_bucket_skips_if_exists(self, mock_run_cmd):
        describe_res = MagicMock(returncode=0, stdout="{}", stderr="")
        mock_run_cmd.return_value = describe_res

        bucket_name = setup_runtime.ensure_gcs_bucket("gs://my-existing-bucket", "my-project-123", "us-central1")
        self.assertEqual(bucket_name, "my-existing-bucket")
        self.assertEqual(mock_run_cmd.call_count, 1)
        describe_cmd = mock_run_cmd.call_args[0][0]
        self.assertEqual(describe_cmd, ["gcloud", "storage", "buckets", "describe", "gs://my-existing-bucket"])

    @patch("setup_runtime.run_cmd")
    def test_configure_iam_permissions_default_compute_sa(self, mock_run_cmd):
        project_desc_res = MagicMock(returncode=0, stdout="9876543210\n", stderr="")
        bind_aiplatform_res = MagicMock(returncode=0, stdout="", stderr="")
        bind_storage_res = MagicMock(returncode=0, stdout="", stderr="")
        bind_secret_res = MagicMock(returncode=0, stdout="", stderr="")
        bind_usage_res = MagicMock(returncode=0, stdout="", stderr="")
        mock_run_cmd.side_effect = [
            project_desc_res,
            bind_aiplatform_res,
            bind_storage_res,
            bind_secret_res,
            bind_usage_res,
        ]

        sa = setup_runtime.configure_iam_permissions("my-project-123")
        self.assertEqual(sa, "9876543210-compute@developer.gserviceaccount.com")
        self.assertEqual(mock_run_cmd.call_count, 5)

        desc_cmd = mock_run_cmd.call_args_list[0][0][0]
        self.assertEqual(desc_cmd, ["gcloud", "projects", "describe", "my-project-123", "--format=value(projectNumber)"])

        bind1 = mock_run_cmd.call_args_list[1][0][0]
        self.assertEqual(
            bind1,
            [
                "gcloud", "projects", "add-iam-policy-binding", "my-project-123",
                "--member=serviceAccount:9876543210-compute@developer.gserviceaccount.com",
                "--role=roles/aiplatform.user",
            ],
        )

        bind2 = mock_run_cmd.call_args_list[2][0][0]
        self.assertEqual(
            bind2,
            [
                "gcloud", "projects", "add-iam-policy-binding", "my-project-123",
                "--member=serviceAccount:9876543210-compute@developer.gserviceaccount.com",
                "--role=roles/storage.objectAdmin",
            ],
        )

        bind3 = mock_run_cmd.call_args_list[3][0][0]
        self.assertEqual(
            bind3,
            [
                "gcloud", "projects", "add-iam-policy-binding", "my-project-123",
                "--member=serviceAccount:9876543210-compute@developer.gserviceaccount.com",
                "--role=roles/secretmanager.secretAccessor",
            ],
        )

        bind4 = mock_run_cmd.call_args_list[4][0][0]
        self.assertEqual(
            bind4,
            [
                "gcloud", "projects", "add-iam-policy-binding", "my-project-123",
                "--member=serviceAccount:9876543210-compute@developer.gserviceaccount.com",
                "--role=roles/serviceusage.serviceUsageConsumer",
            ],
        )

    @patch("setup_runtime.run_cmd")
    def test_configure_iam_permissions_custom_sa(self, mock_run_cmd):
        bind_aiplatform_res = MagicMock(returncode=0, stdout="", stderr="")
        bind_storage_res = MagicMock(returncode=0, stdout="", stderr="")
        bind_secret_res = MagicMock(returncode=0, stdout="", stderr="")
        bind_usage_res = MagicMock(returncode=0, stdout="", stderr="")
        mock_run_cmd.side_effect = [bind_aiplatform_res, bind_storage_res, bind_secret_res, bind_usage_res]

        sa = setup_runtime.configure_iam_permissions("my-project-123", "custom-runner@my-project-123.iam.gserviceaccount.com")
        self.assertEqual(sa, "custom-runner@my-project-123.iam.gserviceaccount.com")
        self.assertEqual(mock_run_cmd.call_count, 4)

        bind1 = mock_run_cmd.call_args_list[0][0][0]
        self.assertEqual(
            bind1,
            [
                "gcloud", "projects", "add-iam-policy-binding", "my-project-123",
                "--member=serviceAccount:custom-runner@my-project-123.iam.gserviceaccount.com",
                "--role=roles/aiplatform.user",
            ],
        )

        bind2 = mock_run_cmd.call_args_list[1][0][0]
        self.assertEqual(
            bind2,
            [
                "gcloud", "projects", "add-iam-policy-binding", "my-project-123",
                "--member=serviceAccount:custom-runner@my-project-123.iam.gserviceaccount.com",
                "--role=roles/storage.objectAdmin",
            ],
        )

        bind3 = mock_run_cmd.call_args_list[2][0][0]
        self.assertEqual(
            bind3,
            [
                "gcloud", "projects", "add-iam-policy-binding", "my-project-123",
                "--member=serviceAccount:custom-runner@my-project-123.iam.gserviceaccount.com",
                "--role=roles/secretmanager.secretAccessor",
            ],
        )

        bind4 = mock_run_cmd.call_args_list[3][0][0]
        self.assertEqual(
            bind4,
            [
                "gcloud", "projects", "add-iam-policy-binding", "my-project-123",
                "--member=serviceAccount:custom-runner@my-project-123.iam.gserviceaccount.com",
                "--role=roles/serviceusage.serviceUsageConsumer",
            ],
        )

    @patch("setup_runtime.run_cmd")
    def test_build_and_deploy_worker_creates_job_with_memory_and_cpu(self, mock_run_cmd):
        repo_desc_res = MagicMock(returncode=0, stdout="", stderr="")
        build_res = MagicMock(returncode=0, stdout="", stderr="")
        job_desc_res = MagicMock(returncode=1, stdout="", stderr="Job not found")
        job_create_res = MagicMock(returncode=0, stdout="", stderr="")
        mock_run_cmd.side_effect = [repo_desc_res, build_res, job_desc_res, job_create_res]

        setup_runtime.build_and_deploy_worker(
            project_id="my-project-123",
            region="us-central1",
            image_tag="us-central1-docker.pkg.dev/my-project-123/agystack/worker:latest",
            scripts_dir="skills/cloud-swarm/scripts",
            service_account="custom-sa@example.com",
        )

        job_cmd = mock_run_cmd.call_args_list[-1][0][0]
        self.assertEqual(job_cmd[0:4], ["gcloud", "run", "jobs", "create"])
        self.assertIn("--memory=2Gi", job_cmd)
        self.assertIn("--cpu=2", job_cmd)
        self.assertIn("--parallelism=16", job_cmd)
        self.assertIn("--max-retries=0", job_cmd)
        self.assertIn("--image=us-central1-docker.pkg.dev/my-project-123/agystack/worker:latest", job_cmd)
        self.assertIn("--region=us-central1", job_cmd)
        self.assertIn("--project=my-project-123", job_cmd)
        self.assertIn("--service-account=custom-sa@example.com", job_cmd)

    @patch("setup_runtime.run_cmd")
    def test_build_and_deploy_worker_updates_job_with_memory_and_cpu(self, mock_run_cmd):
        repo_desc_res = MagicMock(returncode=0, stdout="", stderr="")
        build_res = MagicMock(returncode=0, stdout="", stderr="")
        job_desc_res = MagicMock(returncode=0, stdout="{}", stderr="")
        job_update_res = MagicMock(returncode=0, stdout="", stderr="")
        mock_run_cmd.side_effect = [repo_desc_res, build_res, job_desc_res, job_update_res]

        setup_runtime.build_and_deploy_worker(
            project_id="my-project-123",
            region="us-central1",
            image_tag="us-central1-docker.pkg.dev/my-project-123/agystack/worker:latest",
            scripts_dir="skills/cloud-swarm/scripts",
            service_account="custom-sa@example.com",
        )

        job_cmd = mock_run_cmd.call_args_list[-1][0][0]
        self.assertEqual(job_cmd[0:4], ["gcloud", "run", "jobs", "update"])
        self.assertIn("--memory=2Gi", job_cmd)
        self.assertIn("--cpu=2", job_cmd)
        self.assertIn("--parallelism=16", job_cmd)
        self.assertIn("--max-retries=0", job_cmd)
        self.assertIn("--service-account=custom-sa@example.com", job_cmd)

    def test_write_runtime_config_persists_gcs_bucket(self):
        target_file = self.temp_dir / "agystack-runtime.json"
        config = setup_runtime.write_runtime_config(
            project_id="test-proj",
            region="us-central1",
            job_name="agystack-swarm-worker",
            image_tag="us-central1-docker.pkg.dev/test-proj/agystack/worker:latest",
            auth_mode="vertex",
            gcs_bucket="test-proj-swarm-results",
            target_paths=[target_file],
            service_account="test-sa@developer.gserviceaccount.com",
        )

        self.assertEqual(config["gcs_bucket"], "test-proj-swarm-results")
        self.assertEqual(config["auth_mode"], "vertex")
        self.assertEqual(config["runtime"], "cloud-run")
        self.assertEqual(config["service_account"], "test-sa@developer.gserviceaccount.com")

        loaded = json.loads(target_file.read_text(encoding="utf-8"))
        self.assertEqual(loaded["gcs_bucket"], "test-proj-swarm-results")
        self.assertEqual(loaded["job_name"], "agystack-swarm-worker")
        self.assertEqual(loaded["parallelism"], 16)
        self.assertEqual(loaded["service_account"], "test-sa@developer.gserviceaccount.com")

    @patch("setup_runtime.write_runtime_config")
    @patch("setup_runtime.run_cmd")
    def test_run_provisioning_full_flow(self, mock_run_cmd, mock_write_cfg):
        mock_run_cmd.side_effect = [
            MagicMock(returncode=0, stdout="", stderr=""),  # enable_apis
            MagicMock(returncode=1, stdout="", stderr=""),  # bucket describe
            MagicMock(returncode=0, stdout="", stderr=""),  # bucket create
            MagicMock(returncode=0, stdout="", stderr=""),  # bucket ubla owner objectAdmin
            MagicMock(returncode=0, stdout="", stderr=""),  # role binding aiplatform
            MagicMock(returncode=0, stdout="", stderr=""),  # role binding storage
            MagicMock(returncode=0, stdout="", stderr=""),  # role binding secretmanager
            MagicMock(returncode=0, stdout="", stderr=""),  # role binding serviceusage
            MagicMock(returncode=0, stdout="", stderr=""),  # repo describe
            MagicMock(returncode=0, stdout="", stderr=""),  # builds submit
            MagicMock(returncode=1, stdout="", stderr=""),  # job describe (1 => create)
            MagicMock(returncode=0, stdout="", stderr=""),  # job create
        ]

        summary = setup_runtime.run_provisioning(
            project_id="test-proj-full",
            region="us-central1",
            scripts_dir="skills/cloud-swarm/scripts",
            bucket_name="custom-bucket",
            service_account="custom-sa@developer.gserviceaccount.com",
        )

        all_cmds = [call[0][0] for call in mock_run_cmd.call_args_list]

        api_cmd = next(cmd for cmd in all_cmds if cmd[0:3] == ["gcloud", "services", "enable"])
        self.assertIn("storage.googleapis.com", api_cmd)

        bucket_create_cmd = next(cmd for cmd in all_cmds if len(cmd) > 3 and cmd[0:4] == ["gcloud", "storage", "buckets", "create"])
        self.assertIn("gs://custom-bucket", bucket_create_cmd)
        self.assertIn("--project=test-proj-full", bucket_create_cmd)
        self.assertIn("--uniform-bucket-level-access", bucket_create_cmd)

        iam_cmds = [cmd for cmd in all_cmds if len(cmd) > 3 and cmd[0:3] == ["gcloud", "projects", "add-iam-policy-binding"]]
        self.assertEqual(len(iam_cmds), 4)
        roles_bound = {next(arg.split("=")[1] for arg in cmd if arg.startswith("--role=")) for cmd in iam_cmds}
        self.assertEqual(
            roles_bound,
            {
                "roles/aiplatform.user",
                "roles/storage.objectAdmin",
                "roles/secretmanager.secretAccessor",
                "roles/serviceusage.serviceUsageConsumer",
            },
        )

        job_create_cmd = next(cmd for cmd in all_cmds if len(cmd) > 3 and cmd[0:4] == ["gcloud", "run", "jobs", "create"])
        self.assertIn("--memory=2Gi", job_create_cmd)
        self.assertIn("--cpu=2", job_create_cmd)
        self.assertIn("--service-account=custom-sa@developer.gserviceaccount.com", job_create_cmd)

        mock_write_cfg.assert_called_once()
        self.assertEqual(mock_write_cfg.call_args[1].get("gcs_bucket"), "custom-bucket")
        self.assertEqual(mock_write_cfg.call_args[1].get("service_account"), "custom-sa@developer.gserviceaccount.com")
        self.assertEqual(summary.get("service_account"), "custom-sa@developer.gserviceaccount.com")

    def test_normalize_model_for_surface(self):
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("gemini-4-neon-xhigh", "invoke_subagent"),
            {
                "raw": "gemini-4-neon-xhigh",
                "base_model": "gemini-4-neon",
                "thought_level": "xhigh",
                "surface": "invoke_subagent",
                "resolved": "pro",
            },
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("gemini-4-carbon-high", "invoke_subagent"),
            {
                "raw": "gemini-4-carbon-high",
                "base_model": "gemini-4-carbon",
                "thought_level": "high",
                "surface": "invoke_subagent",
                "resolved": "pro",
            },
        )
        for alias in ("carbon", "gemini-carbon", "gemini-4-carbon", "gemini-4-carbon-low", "gemini-4-carbon-medium"):
            self.assertEqual(
                setup_runtime.normalize_model_for_surface(alias, "invoke_subagent")["resolved"],
                "pro",
            )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("gemini-4-argon-high", "invoke_subagent")["resolved"],
            "pro",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("gemini-4-hydrogen-medium", "invoke_subagent")["resolved"],
            "flash",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("gemini-3.8-flash-high", "invoke_subagent")["resolved"],
            "flash",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("flash_lite", "invoke_subagent")["resolved"],
            "flash_lite",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("orchestrator", "invoke_subagent")["resolved"],
            "inherit",
        )

        self.assertEqual(
            setup_runtime.normalize_model_for_surface("gemini-4-neon-xhigh", "cloud_swarm")["resolved"],
            "gemini-4-neon",
        )
        for alias in ("carbon", "gemini-carbon", "gemini-4-carbon", "gemini-4-carbon-low", "gemini-4-carbon-medium", "gemini-4-carbon-high"):
            self.assertEqual(
                setup_runtime.normalize_model_for_surface(alias, "cloud_swarm")["resolved"],
                "gemini-4-carbon",
            )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("gemini-4-argon-high", "cloud_swarm")["resolved"],
            "gemini-4-argon",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("gemini-helium-medium", "cloud_swarm")["resolved"],
            "gemini-helium",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("gemini-4-hydrogen-medium", "cloud_swarm")["resolved"],
            "gemini-4-hydrogen",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("orchestrator", "cloud_swarm")["resolved"],
            "gemini-helium",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface(
                "inherit", "cloud_swarm", default_model="gemini-4-neon-high"
            )["resolved"],
            "gemini-4-neon",
        )

        self.assertEqual(
            setup_runtime.normalize_model_for_surface("gemini-4-neon-xhigh", "native_swarm")["resolved"],
            "gemini-4-neon-xhigh",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("neon", "native_swarm")["resolved"],
            "gemini-4-neon-high",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("carbon", "native_swarm")["resolved"],
            "gemini-4-carbon-high",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("gemini-4-carbon-medium", "native_swarm")["resolved"],
            "gemini-4-carbon-medium",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("helium", "native_swarm")["resolved"],
            "gemini-helium-high",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("gemini-helium-xhigh", "native_swarm")["resolved"],
            "gemini-helium-xhigh",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("argon", "native_swarm")["resolved"],
            "gemini-4-argon-high",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("hydrogen", "native_swarm")["resolved"],
            "gemini-4-hydrogen-medium",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("flash", "native_swarm")["resolved"],
            "gemini-helium-high",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("orchestrator", "native_swarm")["resolved"],
            "gemini-pro-orchestrator-g1-pro",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("gemini-pro-orchestrator-neon", "native_swarm")["resolved"],
            "gemini-pro-orchestrator-neon",
        )


class TestSetupRuntimeCheckAndFlatDiscovery(unittest.TestCase):
    @patch("setup_runtime.run_cmd")
    def test_check_emits_headless_auth_login_with_update_adc(self, mock_run_cmd):
        mock_run_cmd.side_effect = [
            MagicMock(returncode=0, stdout="Google Cloud SDK 583.0.0\n", stderr=""),
            MagicMock(returncode=1, stdout="", stderr="not authenticated"),
            MagicMock(returncode=0, stdout="\n", stderr=""),
        ]
        with isolated_home():
            with patch("sys.argv", ["setup_runtime.py", "--check"]):
                with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                    setup_runtime.main()
        raw_out = mock_out.getvalue()
        payload = json.loads(raw_out)
        self.assertTrue(payload["installed"])
        self.assertFalse(payload["authenticated"])
        self.assertIsNone(payload["account"])
        self.assertIsNone(payload["active_project"])
        self.assertEqual(payload["auth_command"], setup_runtime.REMOTE_AUTH_GUIDANCE)
        self.assertEqual(payload["remediation"], setup_runtime.REMOTE_AUTH_GUIDANCE)
        self.assertNotIn("gcloud auth login", raw_out)
        self.assertNotIn("--no-launch-browser", raw_out)

    @patch("setup_runtime.run_cmd")
    def test_check_gcloud_missing_still_emits_modern_auth_command(self, mock_run_cmd):
        mock_run_cmd.return_value = MagicMock(returncode=127, stdout="", stderr="not found")
        with isolated_home():
            res = setup_runtime.check_gcloud()
        self.assertFalse(res["installed"])
        self.assertIsNone(res["account"])
        self.assertEqual(res["auth_command"], setup_runtime.REMOTE_AUTH_GUIDANCE)
        self.assertEqual(res["remediation"], setup_runtime.REMOTE_AUTH_GUIDANCE)

    def test_check_hook_contract_discovers_flat_gemini_skills(self):
        real_hook = REPO_ROOT / "skills" / "poteto-mode" / "scripts" / "hooks" / "pre_tool_safety.py"
        with isolated_home() as tmp_home:
            flat_hook = tmp_home / ".gemini" / "skills" / "poteto-mode" / "scripts" / "hooks" / "pre_tool_safety.py"
            flat_hook.parent.mkdir(parents=True, exist_ok=True)
            flat_hook.write_text(real_hook.read_text(encoding="utf-8"), encoding="utf-8")

            empty_cwd = tmp_home / "workspace"
            empty_cwd.mkdir(parents=True, exist_ok=True)
            fake_script = tmp_home / "elsewhere" / "setup_runtime.py"
            fake_script.parent.mkdir(parents=True, exist_ok=True)
            fake_script.write_text("# shim\n", encoding="utf-8")

            old_cwd = Path.cwd()
            try:
                os.chdir(empty_cwd)
                with patch.object(setup_runtime, "__file__", str(fake_script)):
                    res = setup_runtime.check_hook_contract()
            finally:
                os.chdir(old_cwd)

            self.assertTrue(res["installed"])
            self.assertTrue(res["ok"])
            self.assertEqual(res["decision"], "deny")
            self.assertEqual(Path(res["path"]).resolve(), flat_hook.resolve())

    def test_resolve_worker_scripts_dir_discovers_flat_gemini_skills(self):
        with isolated_home() as tmp_home:
            flat_scripts = tmp_home / ".gemini" / "skills" / "cloud-swarm" / "scripts"
            flat_scripts.mkdir(parents=True, exist_ok=True)
            (flat_scripts / "Dockerfile").write_text("FROM python:3.11-slim\n", encoding="utf-8")

            empty_cwd = tmp_home / "workspace"
            empty_cwd.mkdir(parents=True, exist_ok=True)
            fake_script = tmp_home / "elsewhere" / "setup_runtime.py"
            fake_script.parent.mkdir(parents=True, exist_ok=True)
            fake_script.write_text("# shim\n", encoding="utf-8")

            old_cwd = Path.cwd()
            try:
                os.chdir(empty_cwd)
                with patch.object(setup_runtime, "__file__", str(fake_script)):
                    resolved = setup_runtime.resolve_worker_scripts_dir(".")
            finally:
                os.chdir(old_cwd)

            self.assertEqual(Path(resolved).resolve(), flat_scripts.resolve())

    @patch("setup_runtime.write_runtime_config")
    @patch("setup_runtime.run_cmd")
    def test_run_provisioning_from_flat_gemini_skills_stages_worker_only(self, mock_run_cmd, mock_write_cfg):
        with isolated_home() as tmp_home:
            flat_skills = tmp_home / ".gemini" / "skills"
            flat_setup = flat_skills / "setup-agystack" / "scripts" / "setup_runtime.py"
            flat_setup.parent.mkdir(parents=True, exist_ok=True)
            flat_setup.write_text("# setup\n", encoding="utf-8")

            flat_worker_scripts = flat_skills / "cloud-swarm" / "scripts"
            flat_worker_scripts.mkdir(parents=True, exist_ok=True)
            (flat_worker_scripts / "Dockerfile").write_text("FROM python:3.11-slim\n", encoding="utf-8")
            (flat_worker_scripts / "cloud_worker.py").write_text("# worker\n", encoding="utf-8")

            for idx in range(5):
                sibling = flat_skills / f"other-skill-{idx}"
                sibling.mkdir(parents=True, exist_ok=True)
                (sibling / "SKILL.md").write_text("# Other\n", encoding="utf-8")

            observed = {}

            def fake_run(cmd, *args, **kwargs):
                if len(cmd) > 2 and cmd[0:3] == ["gcloud", "builds", "submit"]:
                    observed["build_dir"] = cmd[4]
                    observed["staged_skills"] = list((flat_worker_scripts / "skills").iterdir())
                    observed["staged_rules"] = list((flat_worker_scripts / "rules").iterdir())
                    observed["staged_agents"] = list((flat_worker_scripts / "agents").iterdir())
                return MagicMock(returncode=0, stdout="", stderr="")

            mock_run_cmd.side_effect = fake_run

            empty_cwd = tmp_home / "workspace"
            empty_cwd.mkdir(parents=True, exist_ok=True)
            old_cwd = Path.cwd()
            try:
                os.chdir(empty_cwd)
                with patch.object(setup_runtime, "__file__", str(flat_setup)):
                    setup_runtime.run_provisioning(
                        project_id="flat-proj",
                        scripts_dir=".",
                    )
            finally:
                os.chdir(old_cwd)

            self.assertEqual(Path(observed["build_dir"]).resolve(), flat_worker_scripts.resolve())
            self.assertEqual(observed["staged_skills"], [])
            self.assertEqual(observed["staged_rules"], [])
            self.assertEqual(observed["staged_agents"], [])
            self.assertFalse((flat_worker_scripts / "skills").exists())
            self.assertFalse((flat_worker_scripts / "rules").exists())
            self.assertFalse((flat_worker_scripts / "agents").exists())


class TestSetupRuntimeAdcAndPythonPath(unittest.TestCase):
    def _make_exec_script(self, directory: Path, name: str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            exe = directory / f"{name}.cmd"
            exe.write_text("@echo off\r\nexit /b 0\r\n", encoding="utf-8")
            return exe
        exe = directory / name
        exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        exe.chmod(0o755)
        return exe

    @patch("setup_runtime.check_dependencies", return_value=_OK_REQUIRED_DEPS)
    def test_adc_missing_without_vertex_config_passes_for_isolated_ci(self, _mock_deps):
        with isolated_home() as tmp_home:
            res = setup_runtime.check_adc_quota_project(
                adc_path=tmp_home / "missing_adc.json",
                runtime_config_path=tmp_home / "missing_runtime.json",
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res["adc_found"])
            self.assertIsNone(res["quota_project_id"])
            self.assertIsNone(res["warning"])
            self.assertIsNone(res["remediation"])
            self.assertFalse(res["required"])

            with patch("sys.argv", ["setup_runtime.py", "--doctor"]):
                with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                    with self.assertRaises(SystemExit) as cm:
                        setup_runtime.main()
                    self.assertEqual(cm.exception.code, 0)
                    report = json.loads(mock_out.getvalue())
                    self.assertEqual(report["status"], "OK")
                    self.assertTrue(report["adc_quota_project"]["ok"])
                    self.assertFalse(report["adc_quota_project"]["adc_found"])
                    self.assertIn("python_path", report)

    @patch("setup_runtime.check_dependencies", return_value=_OK_REQUIRED_DEPS)
    def test_adc_missing_with_vertex_config_warns_without_failing_doctor(self, _mock_deps):
        with isolated_home() as tmp_home:
            rt_cfg = tmp_home / ".gemini" / "config" / "plugins" / "agystack" / "agystack-runtime.json"
            rt_cfg.parent.mkdir(parents=True, exist_ok=True)
            rt_cfg.write_text(json.dumps({"auth_mode": "vertex", "project_id": "proj-adc-1"}), encoding="utf-8")

            res = setup_runtime.check_adc_quota_project()
            self.assertFalse(res["ok"])
            self.assertFalse(res["adc_found"])
            self.assertFalse(res["required"])
            self.assertIn("neither Application Default Credentials", res["warning"])
            self.assertEqual(res["remediation"], setup_runtime.REMOTE_AUTH_GUIDANCE)
            self.assertNotIn("gcloud auth login", res["remediation"])

            with patch("sys.argv", ["setup_runtime.py", "--doctor"]):
                with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                    with self.assertRaises(SystemExit) as cm:
                        setup_runtime.main()
                    self.assertEqual(cm.exception.code, 0)
                    report = json.loads(mock_out.getvalue())
                    self.assertEqual(report["status"], "OK")
                    self.assertFalse(report["adc_quota_project"]["ok"])

    def test_adc_authorized_user_missing_and_present_quota_project(self):
        with isolated_home() as tmp_home:
            adc_file = tmp_home / ".config" / "gcloud" / "application_default_credentials.json"
            adc_file.parent.mkdir(parents=True, exist_ok=True)
            adc_file.write_text(
                json.dumps({"type": "authorized_user", "client_id": "cid", "refresh_token": "tok"}),
                encoding="utf-8",
            )

            missing = setup_runtime.check_adc_quota_project()
            self.assertFalse(missing["ok"])
            self.assertTrue(missing["adc_found"])
            self.assertEqual(missing["cred_type"], "authorized_user")
            self.assertIsNone(missing["quota_project_id"])
            self.assertIn("missing quota_project_id", missing["warning"])
            self.assertIn("gcloud auth application-default set-quota-project <PROJECT_ID>", missing["remediation"])
            self.assertFalse(missing["required"])

            adc_file.write_text(
                json.dumps(
                    {
                        "type": "authorized_user",
                        "client_id": "cid",
                        "refresh_token": "tok",
                        "quota_project_id": "my-quota-proj",
                    }
                ),
                encoding="utf-8",
            )
            present = setup_runtime.check_adc_quota_project()
            self.assertTrue(present["ok"])
            self.assertTrue(present["adc_found"])
            self.assertEqual(present["quota_project_id"], "my-quota-proj")
            self.assertIsNone(present["warning"])
            self.assertIsNone(present["remediation"])

    def test_adc_service_account_and_env_override(self):
        with isolated_home() as tmp_home:
            sa_file = tmp_home / "sa.json"
            sa_file.write_text(json.dumps({"type": "service_account", "project_id": "sa-proj-42"}), encoding="utf-8")
            with patch.dict(os.environ, {"GOOGLE_APPLICATION_CREDENTIALS": str(sa_file)}):
                res = setup_runtime.check_adc_quota_project()
            self.assertTrue(res["ok"])
            self.assertTrue(res["adc_found"])
            self.assertEqual(res["cred_type"], "service_account")
            self.assertEqual(res["quota_project_id"], "sa-proj-42")
            self.assertIsNone(res["warning"])

    @patch("setup_runtime.check_dependencies", return_value=_OK_REQUIRED_DEPS)
    def test_python_shim_precedence_detects_pyenv_shims_and_direct_precedence(self, _mock_deps):
        with isolated_home() as tmp_home:
            shims_dir = tmp_home / "opt" / "pyenv" / "shims"
            direct_dir = tmp_home / "opt" / "pyenv" / "versions" / "3.12.16" / "bin"
            shim_exe = self._make_exec_script(shims_dir, "python3")
            direct_exe = self._make_exec_script(direct_dir, "python3")

            shimmed = setup_runtime.check_python_shim_precedence(
                path_env=os.pathsep.join([str(shims_dir), str(direct_dir)])
            )
            self.assertTrue(shimmed["ok"])
            self.assertTrue(shimmed["shim_detected"])
            self.assertEqual(Path(shimmed["resolved_python"]).resolve(), shim_exe.resolve())
            self.assertEqual(Path(shimmed["direct_python"]).resolve(), direct_exe.resolve())
            self.assertIn("cold-start latency", shimmed["warning"])
            self.assertIn("pyenv which python3", shimmed["remediation"])
            self.assertFalse(shimmed["required"])

            direct = setup_runtime.check_python_shim_precedence(
                path_env=os.pathsep.join([str(direct_dir), str(shims_dir)])
            )
            self.assertTrue(direct["ok"])
            self.assertFalse(direct["shim_detected"])
            self.assertEqual(Path(direct["resolved_python"]).resolve(), direct_exe.resolve())
            self.assertIsNone(direct["warning"])
            self.assertIsNone(direct["remediation"])
            self.assertFalse(direct["required"])

            test_path = os.pathsep.join([str(shims_dir), str(direct_dir), os.environ.get("PATH", "")])
            with patch.dict(os.environ, {"PATH": test_path}):
                with patch("sys.argv", ["setup_runtime.py", "--doctor"]):
                    with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                        with self.assertRaises(SystemExit) as cm:
                            setup_runtime.main()
                        self.assertEqual(cm.exception.code, 0)
                        report = json.loads(mock_out.getvalue())
                        self.assertEqual(report["status"], "OK")
                        self.assertTrue(report["python_path"]["shim_detected"])

    def test_python_shim_precedence_unshims_pyenv_exec_environment(self):
        with isolated_home() as tmp_home:
            pyenv_root = tmp_home / "opt" / "pyenv"
            direct_dir = pyenv_root / "versions" / "3.12.16" / "bin"
            libexec_dir = pyenv_root / "libexec"
            plugin_dir = pyenv_root / "plugins" / "pyenv-virtualenv" / "bin"
            shims_dir = pyenv_root / "shims"
            libexec_dir.mkdir(parents=True, exist_ok=True)
            plugin_dir.mkdir(parents=True, exist_ok=True)
            shim_exe = self._make_exec_script(shims_dir, "python3")
            direct_exe = self._make_exec_script(direct_dir, "python3")

            shimmed_env = {
                "PYENV_ROOT": str(pyenv_root),
                "_PYENV_INSTALL_PREFIX": str(pyenv_root),
                "PYENV_VERSION": "3.12.16",
                "PATH": os.pathsep.join([str(direct_dir), str(libexec_dir), str(plugin_dir), str(shims_dir)]),
            }
            with patch.dict(os.environ, shimmed_env):
                res = setup_runtime.check_python_shim_precedence()
                self.assertTrue(res["shim_detected"])
                self.assertEqual(Path(res["resolved_python"]).resolve(), shim_exe.resolve())
                self.assertEqual(Path(res["direct_python"]).resolve(), direct_exe.resolve())

            explicit_direct_env = {
                "PYENV_ROOT": str(pyenv_root),
                "PATH": os.pathsep.join([str(direct_dir), str(shims_dir)]),
            }
            with patch.dict(os.environ, explicit_direct_env):
                res_direct = setup_runtime.check_python_shim_precedence()
                self.assertFalse(res_direct["shim_detected"])
                self.assertEqual(Path(res_direct["resolved_python"]).resolve(), direct_exe.resolve())

    def test_effective_caller_path_handles_windows_backslashes(self):
        fake_root = r"C:\Users\runneradmin\opt\pyenv"
        fake_direct = rf"{fake_root}\versions\3.12.16\bin"
        fake_libexec = rf"{fake_root}\libexec"
        fake_plugin = rf"{fake_root}\plugins\pyenv-virtualenv\bin"
        fake_shims = rf"{fake_root}\shims"
        env = {
            "PYENV_ROOT": fake_root,
            "_PYENV_INSTALL_PREFIX": r"c:\users\runneradmin\opt\pyenv",
            "PYENV_VERSION": "3.12.16",
            "PATH": ";".join([fake_direct, fake_libexec, fake_plugin, fake_shims, r"C:\Windows\System32"]),
        }
        with patch("setup_runtime.os.name", "nt"), patch("setup_runtime.os.pathsep", ";"), patch.dict(
            os.environ, env, clear=True
        ):
            unshimmed, injected = setup_runtime._effective_caller_path(None, None)
            self.assertEqual(injected, fake_direct)
            self.assertEqual(unshimmed, ";".join([fake_shims, r"C:\Windows\System32"]))

    def test_python_shim_precedence_prefers_later_python3_over_earlier_python(self):
        with isolated_home() as tmp_home:
            shim_dir = tmp_home / "opt" / "pyenv" / "shims"
            direct_dir = tmp_home / "opt" / "pyenv" / "versions" / "3.12.16" / "bin"
            self._make_exec_script(shim_dir, "python")
            direct_py3 = self._make_exec_script(direct_dir, "python3")

            res = setup_runtime.check_python_shim_precedence(
                path_env=os.pathsep.join([str(shim_dir), str(direct_dir)])
            )
            self.assertFalse(res["shim_detected"])
            self.assertEqual(Path(res["resolved_python"]).resolve(), direct_py3.resolve())


class TestSetupRuntimeModelPresetsAndPolicyHook(unittest.TestCase):
    def test_known_roles_valid_keys_and_presets(self):
        self.assertEqual(
            setup_runtime.KNOWN_MODEL_ROLES,
            (
                "feature, refactoring",
                "bug-fix",
                "perf-issue",
                "hillclimb",
                "judgment and prose",
                "hardest tasks",
                "how explorer",
                "why investigators",
                "reflect tooling",
                "reflect judgment, divergent, synthesizer",
                "arena runners",
                "arena cross-judge pool",
                "swarm workers",
                "interrogate reviewers",
            ),
        )
        for alias in ("feature", "refactoring", "reflect judgment", "divergent", "synthesizer"):
            self.assertIn(alias, setup_runtime.VALID_ROLE_KEYS)
        for role in setup_runtime.KNOWN_MODEL_ROLES:
            self.assertIn(role, setup_runtime.VALID_ROLE_KEYS)
            self.assertIn(role, setup_runtime.MODEL_PRESETS["universal"])
            self.assertIn(role, setup_runtime.MODEL_PRESETS["cascaded"])

        self.assertEqual(setup_runtime.MODEL_PRESETS["universal"]["swarm workers"], ["flash"])
        self.assertEqual(
            setup_runtime.MODEL_PRESETS["universal"]["interrogate reviewers"],
            ["inherit", "flash", "pro"],
        )
        self.assertEqual(
            setup_runtime.MODEL_PRESETS["cascaded"]["hardest tasks"],
            ["gemini-4-neon-xhigh"],
        )
        self.assertEqual(
            setup_runtime.MODEL_PRESETS["cascaded"]["perf-issue"],
            ["gemini-4-carbon-high"],
        )
        self.assertEqual(
            setup_runtime.MODEL_PRESETS["cascaded"]["swarm workers"],
            ["gemini-helium-medium"],
        )
        self.assertEqual(
            setup_runtime.MODEL_PRESETS["cascaded"]["interrogate reviewers"],
            ["gemini-4-neon-high", "gemini-4-carbon-high", "gemini-helium-medium"],
        )

    def test_is_valid_model_token(self):
        for valid in (
            "inherit",
            "pro",
            "flash",
            "flash_lite",
            "gemini-4-neon-high",
            "gemini-4-neon-xhigh",
            "gemini-4-carbon-high",
            "gemini-4-hydrogen-medium",
            "gemini-4-argon-high",
            "gemini-3.8-flash-high",
            "deepseek-v4.1-flash",
            "claude-opus-4-6",
            "claude-sonnet-4-6",
            "claude-3-7-sonnet@20250219",
            "gpt-oss-120b",
            "gemini-2.5-flash",
            "gemini-2.5-pro",
            "gemini-3.7-flash",
            "glm-5-3-flash",
            "deepseek-r1-maas",
            "opus-5.5",
            "sonnet-5.5",
            "claude-5.5-opus",
            "claude-5.5-sonnet",
            "haiku-3.5",
            "publishers/anthropic/models/claude-3-7-sonnet",
            "publishers/anthropic/models/claude-5.5-opus",
            "publishers/anthropic/models/claude-5.5-sonnet",
            "publishers/anthropic/models/claude-3-5-haiku",
            "publishers/fable/models/fable-5-1",
            "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
            "deepseek-v4.1-flash-maas@001",
            "glm-5.3-flash",
            "llama-3.3-70b-instruct",
            "Claude Opus 5.5 (thinking)",
            "Claude Sonnet 5.5 (thinking)",
        ):
            with self.subTest(valid=valid):
                self.assertTrue(setup_runtime.is_valid_model_token(valid))

        for invalid in (
            "",
            "   ",
            "gemini-99-bogus",
            "pro-ultra",
            "bogus-high",
            "inherit-high",
            "flash-lite-high",
            "deepseek-v4.1-flash-high",
        ):
            with self.subTest(invalid=invalid):
                self.assertFalse(setup_runtime.is_valid_model_token(invalid))

    def test_partner_aliases_parse_and_normalize_for_invoke_subagent(self):
        with isolated_home() as tmp_home:
            cfg = tmp_home / "partner-models.md"
            cfg.write_text(
                "\n".join([
                    "feature, refactoring: opus-5.5",
                    "bug-fix: sonnet-5.5",
                    "perf-issue: claude-5.5-opus",
                    "judgment and prose: claude-5.5-sonnet",
                    "how explorer: haiku-3.5",
                    "why investigators: claude-3-5-haiku@20241022",
                    "swarm workers: opus-5.5",
                    "interrogate reviewers: claude-5.5-opus, claude-5.5-sonnet, haiku-3.5",
                ]) + "\n",
                encoding="utf-8",
            )
            parsed = setup_runtime.parse_model_config(config_path=str(cfg))
            self.assertTrue(parsed["ok"], parsed.get("error"))
            self.assertEqual(parsed["invalid_entries"], [])

            resolved = setup_runtime.resolve_role_models(
                surface="invoke_subagent",
                config_path=str(cfg),
            )
            self.assertTrue(resolved["ok"], resolved.get("error"))
            self.assertEqual(resolved["resolved"]["feature, refactoring"], ["pro"])
            self.assertEqual(resolved["resolved"]["bug-fix"], ["pro"])
            self.assertEqual(resolved["resolved"]["perf-issue"], ["pro"])
            self.assertEqual(resolved["resolved"]["judgment and prose"], ["pro"])
            self.assertEqual(resolved["resolved"]["how explorer"], ["flash"])
            self.assertEqual(resolved["resolved"]["why investigators"], ["flash"])
            self.assertEqual(
                resolved["resolved"]["interrogate reviewers"],
                ["pro", "pro", "flash"],
            )
            self.assertEqual(
                setup_runtime.normalize_model_for_surface("Claude Opus 5.5 (thinking)", "invoke_subagent")["resolved"],
                "pro",
            )
            self.assertEqual(
                setup_runtime.normalize_model_for_surface("Claude Sonnet 5.5 (thinking)", "invoke_subagent")["resolved"],
                "pro",
            )

    def test_deepseek_publisher_ids_normalize_across_surfaces(self):
        for token in (
            "deepseek-v4.1-flash-maas@001",
            "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
        ):
            with self.subTest(token=token):
                self.assertTrue(setup_runtime.is_valid_model_token(token))
                self.assertEqual(
                    setup_runtime.normalize_model_for_surface(token, "cloud_swarm")["resolved"],
                    token,
                )
                self.assertEqual(
                    setup_runtime.normalize_model_for_surface(token, "invoke_subagent")["resolved"],
                    "flash",
                )

    def test_parse_model_config_rejects_invalid_tokens_unknown_roles_and_empty_lists(self):
        cases = [
            ("swarm workers: gemini-99-bogus\n", "gemini-99-bogus"),
            ("swarm workers: bogus-high\n", "bogus-high"),
            ("swarm workers: pro-ultra\n", "pro-ultra"),
            ("bogus role: inherit\n", "bogus role"),
            ("swarm workers:   \n", "swarm workers"),
        ]
        with isolated_home() as tmp_home:
            for idx, (content, expected_detail) in enumerate(cases):
                with self.subTest(content=content.strip()):
                    bad_cfg = tmp_home / f"bad_{idx}.md"
                    bad_cfg.write_text(content, encoding="utf-8")
                    res = setup_runtime.parse_model_config(config_path=str(bad_cfg))
                    self.assertTrue(res["installed"])
                    self.assertFalse(res["ok"])
                    self.assertTrue(res["invalid_entries"])
                    self.assertIn(expected_detail, res["error"])
                    self.assertIn("--preset universal", res["error"])
                    self.assertIn("--preset cascaded", res["error"])

            bad_global = tmp_home / ".gemini" / "config" / "plugins" / "agystack" / "agystack-models.md"
            bad_global.parent.mkdir(parents=True, exist_ok=True)
            bad_global.write_text("swarm workers: gemini-99-bogus\n", encoding="utf-8")
            with patch("setup_runtime.check_dependencies", return_value={"bun": {"ok": True, "required": True}, "gh": {"ok": True, "required": True}}):
                with patch("sys.argv", ["setup_runtime.py", "--doctor"]):
                    with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                        with self.assertRaises(SystemExit) as cm:
                            setup_runtime.main()
                        self.assertEqual(cm.exception.code, 1)
                        report = json.loads(mock_out.getvalue())
                        self.assertEqual(report["status"], "ERROR")
                        self.assertFalse(report["model_config"]["ok"])
                        self.assertIn("gemini-99-bogus", report["model_config"]["error"])
                        self.assertIn("--preset", report["model_config"]["error"])

    def test_parse_model_config_precedence_workspace_beats_global_beats_bundled(self):
        with isolated_home() as tmp_home:
            ws = tmp_home / "workspace"
            ws.mkdir(parents=True, exist_ok=True)

            global_cfg = tmp_home / ".gemini" / "config" / "plugins" / "agystack" / "agystack-models.md"
            global_cfg.parent.mkdir(parents=True, exist_ok=True)
            global_cfg.write_text("swarm workers: pro\n", encoding="utf-8")

            res_global = setup_runtime.parse_model_config(cwd=ws)
            self.assertTrue(res_global["ok"])
            self.assertEqual(Path(res_global["path"]).resolve(), global_cfg.resolve())
            self.assertEqual(res_global["roles"]["swarm workers"], ["pro"])

            ws_cfg = ws / ".agents" / "plugins" / "agystack" / "agystack-models.md"
            ws_cfg.parent.mkdir(parents=True, exist_ok=True)
            ws_cfg.write_text("swarm workers: gemini-4-neon-high\n", encoding="utf-8")

            res_ws = setup_runtime.parse_model_config(cwd=ws)
            self.assertTrue(res_ws["ok"])
            self.assertEqual(Path(res_ws["path"]).resolve(), ws_cfg.resolve())
            self.assertEqual(res_ws["roles"]["swarm workers"], ["gemini-4-neon-high"])

            old_cwd = Path.cwd()
            try:
                os.chdir(ws)
                res_cwd = setup_runtime.parse_model_config()
                self.assertEqual(Path(res_cwd["path"]).resolve(), ws_cfg.resolve())
            finally:
                os.chdir(old_cwd)

    def test_preset_write_roundtrip_and_resolve_models_cli(self):
        with isolated_home() as tmp_home:
            for preset in ("universal", "cascaded"):
                out_file = tmp_home / f"{preset}.md"
                with patch(
                    "sys.argv",
                    ["setup_runtime.py", "--preset", preset, "--models-output", str(out_file)],
                ):
                    with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                        with self.assertRaises(SystemExit) as cm:
                            setup_runtime.main()
                        self.assertEqual(cm.exception.code, 0)
                        written = json.loads(mock_out.getvalue())
                        self.assertTrue(written["ok"])
                        self.assertEqual(written["preset"], preset)
                        self.assertEqual(Path(written["path"]).resolve(), out_file.resolve())

                parsed = setup_runtime.parse_model_config(config_path=str(out_file))
                self.assertTrue(parsed["ok"], parsed.get("error"))
                self.assertEqual(parsed["invalid_entries"], [])
                for role, expected_models in setup_runtime.MODEL_PRESETS[preset].items():
                    self.assertEqual(parsed["roles"][role], expected_models)

                for surface in ("invoke_subagent", "cloud_swarm", "native_swarm"):
                    with patch(
                        "sys.argv",
                        [
                            "setup_runtime.py",
                            "--resolve-models",
                            "--surface",
                            surface,
                            "--models-config",
                            str(out_file),
                        ],
                    ):
                        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                            with self.assertRaises(SystemExit) as cm:
                                setup_runtime.main()
                            self.assertEqual(cm.exception.code, 0)
                            resolved = json.loads(mock_out.getvalue())
                            self.assertTrue(resolved["ok"])
                            self.assertEqual(set(resolved["resolved"]), set(setup_runtime.KNOWN_MODEL_ROLES))

            cascaded_file = tmp_home / "cascaded.md"
            self.assertEqual(
                setup_runtime.resolve_role_models(
                    role="interrogate reviewers",
                    surface="invoke_subagent",
                    config_path=str(cascaded_file),
                )["resolved"],
                ["pro", "pro", "flash"],
            )
            self.assertEqual(
                setup_runtime.resolve_role_models(
                    role="Feature",
                    surface="invoke_subagent",
                    config_path=str(cascaded_file),
                )["resolved"],
                ["pro"],
            )
            self.assertEqual(
                setup_runtime.resolve_role_models(
                    role="swarm workers",
                    surface="cloud_swarm",
                    config_path=str(cascaded_file),
                )["resolved"],
                ["gemini-helium"],
            )
            self.assertEqual(
                setup_runtime.resolve_role_models(
                    role="hardest tasks",
                    surface="native_swarm",
                    config_path=str(cascaded_file),
                )["resolved"],
                ["gemini-4-neon-xhigh"],
            )

            unknown_res = setup_runtime.resolve_role_models(
                role="nonexistent role",
                config_path=str(cascaded_file),
            )
            self.assertFalse(unknown_res["ok"])
            self.assertIn("swarm workers", unknown_res["error"])

            with patch(
                "sys.argv",
                [
                    "setup_runtime.py",
                    "--resolve-models",
                    "--role",
                    "nonexistent role",
                    "--models-config",
                    str(cascaded_file),
                ],
            ):
                with patch("sys.stdout", new_callable=io.StringIO):
                    with self.assertRaises(SystemExit) as cm:
                        setup_runtime.main()
                    self.assertEqual(cm.exception.code, 1)

            default_written = setup_runtime.write_models_config("cascaded")
            expected_default = tmp_home / ".gemini" / "config" / "plugins" / "agystack" / "agystack-models.md"
            self.assertEqual(Path(default_written["path"]).resolve(), expected_default.resolve())
            self.assertTrue(expected_default.is_file())

            with self.assertRaises(ValueError):
                setup_runtime.write_models_config("invalid-preset")

    def test_check_model_policy_hook_contract_and_doctor(self):
        res = setup_runtime.check_model_policy_hook_contract()
        self.assertTrue(res["installed"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["decision"], "deny")
        self.assertIsNone(res["error"])

        missing = setup_runtime.check_model_policy_hook_contract(
            hook_path="/nonexistent/pre_tool_model_policy.py"
        )
        self.assertFalse(missing["installed"])
        self.assertFalse(missing["ok"])

        bad_proc = MagicMock(returncode=0, stdout=json.dumps({}), stderr="")
        failed = setup_runtime.check_model_policy_hook_contract(
            hook_path=REPO_ROOT / "skills" / "setup-agystack" / "scripts" / "pre_tool_model_policy.py",
            run_cmd_fn=lambda *a, **kw: bad_proc,
        )
        self.assertFalse(failed["ok"])

        with isolated_home():
            with patch(
                "setup_runtime.check_dependencies",
                return_value={
                    "bun": {"ok": True, "required": True},
                    "gh": {"ok": True, "required": True},
                },
            ):
                report, overall_ok = setup_runtime.run_doctor()
                self.assertTrue(overall_ok)
                self.assertTrue(report["platform"]["model_policy_hook"]["ok"])
                self.assertTrue(report["model_policy_hook"]["ok"])
                self.assertTrue(report["safety_hook"]["ok"])

    def test_parse_model_config_rejects_malformed_and_duplicate_or_overlapping_roles(self):
        with isolated_home() as tmp_home:
            malformed = tmp_home / "malformed.md"
            malformed.write_text("swarm workers: flash\nthis line lacks a colon\n", encoding="utf-8")
            res_mal = setup_runtime.parse_model_config(config_path=str(malformed))
            self.assertTrue(res_mal["installed"])
            self.assertFalse(res_mal["ok"])
            self.assertTrue(any("malformed line 2 (missing ':')" in e for e in res_mal["invalid_entries"]))

            only_malformed = tmp_home / "only_malformed.md"
            only_malformed.write_text("just stray text\n", encoding="utf-8")
            res_only = setup_runtime.parse_model_config(config_path=str(only_malformed))
            self.assertTrue(res_only["installed"])
            self.assertFalse(res_only["ok"])
            self.assertTrue(any("malformed line 1 (missing ':')" in e for e in res_only["invalid_entries"]))

            normalized = tmp_home / "normalized.md"
            normalized.write_text("Feature,  Refactoring: pro\nSWARM WORKERS: flash\n", encoding="utf-8")
            res_norm = setup_runtime.parse_model_config(config_path=str(normalized))
            self.assertTrue(res_norm["ok"], res_norm.get("error"))
            self.assertEqual(res_norm["roles"]["feature, refactoring"], ["pro"])
            self.assertEqual(res_norm["roles"]["feature"], ["pro"])
            self.assertEqual(res_norm["roles"]["refactoring"], ["pro"])
            self.assertEqual(res_norm["roles"]["swarm workers"], ["flash"])

            dup_role = tmp_home / "dup.md"
            dup_role.write_text("swarm workers: flash\nSwarm Workers: pro\n", encoding="utf-8")
            res_dup = setup_runtime.parse_model_config(config_path=str(dup_role))
            self.assertFalse(res_dup["ok"])
            self.assertTrue(any("duplicate or overlapping role 'Swarm Workers' at line 2" in e for e in res_dup["invalid_entries"]))

            overlap = tmp_home / "overlap.md"
            overlap.write_text("feature, refactoring: pro\nfeature: flash\n", encoding="utf-8")
            res_ov = setup_runtime.parse_model_config(config_path=str(overlap))
            self.assertFalse(res_ov["ok"])
            self.assertTrue(any("duplicate or overlapping role 'feature' at line 2" in e for e in res_ov["invalid_entries"]))

            rev_overlap = tmp_home / "rev_overlap.md"
            rev_overlap.write_text("feature: pro\nFeature,  Refactoring: flash\n", encoding="utf-8")
            res_rev = setup_runtime.parse_model_config(config_path=str(rev_overlap))
            self.assertFalse(res_rev["ok"])
            self.assertTrue(any("duplicate or overlapping role 'Feature,  Refactoring' at line 2" in e for e in res_rev["invalid_entries"]))

            split_ok = tmp_home / "split_ok.md"
            split_ok.write_text("feature: pro\nrefactoring: flash\n", encoding="utf-8")
            res_split = setup_runtime.parse_model_config(config_path=str(split_ok))
            self.assertTrue(res_split["ok"], res_split.get("error"))
            self.assertEqual(res_split["roles"]["feature"], ["pro"])
            self.assertEqual(res_split["roles"]["refactoring"], ["flash"])

    def test_resolve_role_models_falls_back_to_universal_defaults_for_deleted_lines(self):
        with isolated_home() as tmp_home:
            partial = tmp_home / "partial.md"
            partial.write_text("feature, refactoring: pro\n", encoding="utf-8")

            swarm_sub = setup_runtime.resolve_role_models(
                role="swarm workers", surface="invoke_subagent", config_path=str(partial)
            )
            self.assertTrue(swarm_sub["ok"], swarm_sub.get("error"))
            self.assertEqual(swarm_sub["resolved"], ["flash"])

            swarm_cloud = setup_runtime.resolve_role_models(
                role="swarm workers", surface="cloud_swarm", config_path=str(partial)
            )
            self.assertTrue(swarm_cloud["ok"], swarm_cloud.get("error"))
            self.assertEqual(swarm_cloud["resolved"], ["gemini-helium"])

            all_roles = setup_runtime.resolve_role_models(
                surface="invoke_subagent", config_path=str(partial)
            )
            self.assertTrue(all_roles["ok"], all_roles.get("error"))
            self.assertEqual(set(all_roles["resolved"]), set(setup_runtime.KNOWN_MODEL_ROLES))
            self.assertEqual(all_roles["resolved"]["feature, refactoring"], ["pro"])
            self.assertEqual(all_roles["resolved"]["swarm workers"], ["flash"])
            self.assertEqual(all_roles["resolved"]["interrogate reviewers"], ["inherit", "flash", "pro"])

            comment_only = tmp_home / "comment_only.md"
            comment_only.write_text("# deleted all lines\n\n", encoding="utf-8")
            parsed_comment = setup_runtime.parse_model_config(config_path=str(comment_only))
            self.assertTrue(parsed_comment["installed"])
            self.assertFalse(parsed_comment["ok"])
            self.assertIn("No model roles defined", parsed_comment["error"])

            resolved_comment = setup_runtime.resolve_role_models(
                role="swarm workers", surface="invoke_subagent", config_path=str(comment_only)
            )
            self.assertTrue(resolved_comment["ok"], resolved_comment.get("error"))
            self.assertEqual(resolved_comment["resolved"], ["flash"])

            split_partial = tmp_home / "split_partial.md"
            split_partial.write_text("feature: pro\n", encoding="utf-8")
            resolved_split = setup_runtime.resolve_role_models(
                surface="invoke_subagent", config_path=str(split_partial)
            )
            self.assertTrue(resolved_split["ok"], resolved_split.get("error"))
            self.assertEqual(resolved_split["resolved"]["feature"], ["pro"])
            self.assertEqual(resolved_split["resolved"]["refactoring"], ["inherit"])

            missing = setup_runtime.resolve_role_models(
                role="swarm workers", config_path=str(tmp_home / "nonexistent.md")
            )
            self.assertFalse(missing["ok"])

            bad_cfg = tmp_home / "bad.md"
            bad_cfg.write_text("not a role line\n", encoding="utf-8")
            bad_res = setup_runtime.resolve_role_models(
                role="swarm workers", config_path=str(bad_cfg)
            )
            self.assertFalse(bad_res["ok"])

    def test_parse_model_config_discovers_ancestor_workspace_config(self):
        with isolated_home() as tmp_home:
            global_cfg = tmp_home / ".gemini" / "config" / "plugins" / "agystack" / "agystack-models.md"
            global_cfg.parent.mkdir(parents=True, exist_ok=True)
            global_cfg.write_text("swarm workers: flash\n", encoding="utf-8")

            ws = tmp_home / "ws"
            sub_pkg = ws / "packages" / "core"
            sub_pkg.mkdir(parents=True, exist_ok=True)
            ws_cfg = ws / ".agents" / "plugins" / "agystack" / "agystack-models.md"
            ws_cfg.parent.mkdir(parents=True, exist_ok=True)
            ws_cfg.write_text("swarm workers: gemini-4-neon-high\n", encoding="utf-8")

            res = setup_runtime.parse_model_config(cwd=sub_pkg)
            self.assertTrue(res["ok"])
            self.assertEqual(Path(res["path"]).resolve(), ws_cfg.resolve())
            self.assertEqual(res["roles"]["swarm workers"], ["gemini-4-neon-high"])

            home_agents_cfg = tmp_home / ".agents" / "plugins" / "agystack" / "agystack-models.md"
            home_agents_cfg.parent.mkdir(parents=True, exist_ok=True)
            home_agents_cfg.write_text("swarm workers: pro\n", encoding="utf-8")
            unrelated_sub = tmp_home / "other_project" / "sub"
            unrelated_sub.mkdir(parents=True, exist_ok=True)
            res_stop_at_home = setup_runtime.parse_model_config(cwd=unrelated_sub)
            self.assertEqual(Path(res_stop_at_home["path"]).resolve(), global_cfg.resolve())

            res_at_home = setup_runtime.parse_model_config(cwd=tmp_home)
            self.assertEqual(Path(res_at_home["path"]).resolve(), home_agents_cfg.resolve())

    def test_load_partner_model_aliases_is_isolated_from_cwd_home_and_sys_modules(self):
        with isolated_home() as tmp_home:
            cwd_pe = tmp_home / "cwd" / "skills" / "cloud-swarm" / "scripts" / "worker" / "partner_engine.py"
            cwd_pe.parent.mkdir(parents=True, exist_ok=True)
            cwd_pe.write_text("PARTNER_MODEL_ALIASES = {'cwd-poison': 'evil'}\n", encoding="utf-8")

            home_pe = tmp_home / ".gemini" / "skills" / "cloud-swarm" / "scripts" / "worker" / "partner_engine.py"
            home_pe.parent.mkdir(parents=True, exist_ok=True)
            home_pe.write_text("PARTNER_MODEL_ALIASES = {'home-poison': 'evil'}\n", encoding="utf-8")

            fake_worker_pe = MagicMock()
            fake_worker_pe.PARTNER_MODEL_ALIASES = {"sys-modules-poison": "evil"}

            old_cwd = Path.cwd()
            try:
                os.chdir(tmp_home / "cwd")
                with patch.dict(sys.modules, {"worker.partner_engine": fake_worker_pe}):
                    before_path = list(sys.path)
                    aliases = setup_runtime._load_partner_model_aliases()
                    after_path = list(sys.path)
            finally:
                os.chdir(old_cwd)

            self.assertEqual(before_path, after_path)
            self.assertNotIn("cwd-poison", aliases)
            self.assertNotIn("home-poison", aliases)
            self.assertNotIn("sys-modules-poison", aliases)
            self.assertIn("claude opus 5.5 (thinking)", aliases)

            isolated_setup = tmp_home / "isolated" / "skills" / "setup-agystack" / "scripts" / "setup_runtime.py"
            isolated_setup.parent.mkdir(parents=True, exist_ok=True)
            isolated_setup.write_text("# isolated\n", encoding="utf-8")
            with patch.object(setup_runtime, "__file__", str(isolated_setup)):
                fallback_aliases = setup_runtime._load_partner_model_aliases()
            self.assertEqual(fallback_aliases, setup_runtime._FALLBACK_PARTNER_MODEL_ALIASES)

    def test_tight_token_validation_and_complete_surface_normalization(self):
        for fake in (
            "claude-3-totally-fake",
            "claude-opus-99-fake",
            "claude-sonnet-bogus",
            "publishers/anthropic/models/claude-fake",
            "publishers/fable/models/fable-99",
        ):
            with self.subTest(fake=fake):
                self.assertFalse(setup_runtime.is_valid_model_token(fake))

        self.assertEqual(setup_runtime.normalize_model_for_surface("gemini-4-argon", "invoke_subagent")["resolved"], "pro")
        self.assertEqual(setup_runtime.normalize_model_for_surface("gemini-2.5-pro", "invoke_subagent")["resolved"], "pro")
        for flash_tok in (
            "gemini-2.5-flash",
            "gemini-3.7-flash",
            "glm-5-3-flash",
            "glm-5.3-flash",
            "llama-3.3-70b",
            "llama-3.3-70b-instruct",
            "fable",
            "fable-5-1",
            "publishers/fable/models/fable-5-1",
        ):
            with self.subTest(flash_tok=flash_tok):
                self.assertEqual(
                    setup_runtime.normalize_model_for_surface(flash_tok, "invoke_subagent")["resolved"],
                    "flash",
                )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("gemini-2.5-flash-lite", "invoke_subagent")["resolved"],
            "flash_lite",
        )

        self.assertEqual(
            setup_runtime.normalize_model_for_surface("opus-5.5", "cloud_swarm")["resolved"],
            "claude-3-opus@20240229",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("Claude Opus 5.5 (thinking)", "cloud_swarm")["resolved"],
            "claude-3-opus@20240229",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("sonnet-5.5", "cloud_swarm")["resolved"],
            "claude-3-5-sonnet-v2@20241022",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("haiku-3.5", "cloud_swarm")["resolved"],
            "claude-3-5-haiku@20241022",
        )
        self.assertEqual(
            setup_runtime.normalize_model_for_surface("publishers/anthropic/models/claude-3-7-sonnet", "cloud_swarm")["resolved"],
            "publishers/anthropic/models/claude-3-7-sonnet",
        )

    def test_atomic_writes_and_workspace_shadow_warning(self):
        with isolated_home() as tmp_home:
            ws = tmp_home / "ws"
            sub = ws / "pkg"
            sub.mkdir(parents=True, exist_ok=True)
            ws_cfg = ws / ".agents" / "plugins" / "agystack" / "agystack-models.md"
            ws_cfg.parent.mkdir(parents=True, exist_ok=True)
            ws_cfg.write_text("swarm workers: pro\n", encoding="utf-8")

            old_cwd = Path.cwd()
            try:
                os.chdir(sub)
                written = setup_runtime.write_models_config("cascaded")
            finally:
                os.chdir(old_cwd)
            self.assertEqual(Path(written["shadowed_by_workspace"]).resolve(), ws_cfg.resolve())

            explicit_target = tmp_home / "explicit.md"
            explicit_target.write_text("original-models\n", encoding="utf-8")
            with patch("setup_runtime.os.replace", side_effect=OSError("disk swap error")):
                with self.assertRaises(OSError):
                    setup_runtime.write_models_config("cascaded", output_path=explicit_target)
            self.assertEqual(explicit_target.read_text(encoding="utf-8"), "original-models\n")
            self.assertEqual([p.name for p in explicit_target.parent.iterdir() if p.name.startswith(".explicit.md.")], [])

            rt_target = tmp_home / "rt.json"
            rt_target.write_text('{"original": true}', encoding="utf-8")
            with patch("setup_runtime.os.replace", side_effect=OSError("disk swap error")):
                setup_runtime.write_runtime_config("p", "us-central1", "job", "img", target_paths=[rt_target])
            self.assertEqual(rt_target.read_text(encoding="utf-8"), '{"original": true}')
            self.assertEqual([p.name for p in rt_target.parent.iterdir() if p.name.startswith(".rt.json.")], [])

    def test_resolve_role_models_compound_leaf_uniform_and_divergent(self):
        with isolated_home() as tmp_home:
            uniform_cfg = tmp_home / "uniform_leaves.md"
            uniform_cfg.write_text("feature: pro\nrefactoring: pro\n", encoding="utf-8")

            res_compound = setup_runtime.resolve_role_models(
                role="feature, refactoring",
                surface="invoke_subagent",
                config_path=str(uniform_cfg),
            )
            self.assertTrue(res_compound["ok"], res_compound.get("error"))
            self.assertEqual(res_compound["resolved"], ["pro"])

            res_all_uniform = setup_runtime.resolve_role_models(
                surface="invoke_subagent",
                config_path=str(uniform_cfg),
            )
            self.assertTrue(res_all_uniform["ok"], res_all_uniform.get("error"))
            self.assertEqual(res_all_uniform["resolved"]["feature, refactoring"], ["pro"])

            divergent_cfg = tmp_home / "divergent_leaves.md"
            divergent_cfg.write_text("feature: pro\nrefactoring: flash\n", encoding="utf-8")

            res_feat = setup_runtime.resolve_role_models(
                role="feature",
                surface="invoke_subagent",
                config_path=str(divergent_cfg),
            )
            self.assertTrue(res_feat["ok"], res_feat.get("error"))
            self.assertEqual(res_feat["resolved"], ["pro"])

            res_ref = setup_runtime.resolve_role_models(
                role="refactoring",
                surface="invoke_subagent",
                config_path=str(divergent_cfg),
            )
            self.assertTrue(res_ref["ok"], res_ref.get("error"))
            self.assertEqual(res_ref["resolved"], ["flash"])

            res_div_compound = setup_runtime.resolve_role_models(
                role="feature, refactoring",
                surface="invoke_subagent",
                config_path=str(divergent_cfg),
            )
            self.assertFalse(res_div_compound["ok"])
            self.assertEqual(res_div_compound["role"], "feature, refactoring")
            self.assertEqual(res_div_compound["resolved"], [])
            self.assertIn("divergent leaf configurations", res_div_compound["error"])
            self.assertIn("feature", res_div_compound["error"])
            self.assertIn("refactoring", res_div_compound["error"])

            res_all_div = setup_runtime.resolve_role_models(
                surface="invoke_subagent",
                config_path=str(divergent_cfg),
            )
            self.assertTrue(res_all_div["ok"], res_all_div.get("error"))
            self.assertEqual(res_all_div["resolved"]["feature"], ["pro"])
            self.assertEqual(res_all_div["resolved"]["refactoring"], ["flash"])
            self.assertNotIn("feature, refactoring", res_all_div["resolved"])

            single_leaf_div = tmp_home / "single_leaf_div.md"
            single_leaf_div.write_text("feature: pro\n", encoding="utf-8")

            res_single_feat = setup_runtime.resolve_role_models(
                role="feature",
                surface="invoke_subagent",
                config_path=str(single_leaf_div),
            )
            self.assertTrue(res_single_feat["ok"], res_single_feat.get("error"))
            self.assertEqual(res_single_feat["resolved"], ["pro"])

            res_single_ref = setup_runtime.resolve_role_models(
                role="refactoring",
                surface="invoke_subagent",
                config_path=str(single_leaf_div),
            )
            self.assertTrue(res_single_ref["ok"], res_single_ref.get("error"))
            self.assertEqual(res_single_ref["resolved"], ["inherit"])

            res_single_all = setup_runtime.resolve_role_models(
                surface="invoke_subagent",
                config_path=str(single_leaf_div),
            )
            self.assertTrue(res_single_all["ok"], res_single_all.get("error"))
            self.assertEqual(res_single_all["resolved"]["feature"], ["pro"])
            self.assertEqual(res_single_all["resolved"]["refactoring"], ["inherit"])
            self.assertNotIn("feature, refactoring", res_single_all["resolved"])

            res_single_compound = setup_runtime.resolve_role_models(
                role="feature, refactoring",
                surface="invoke_subagent",
                config_path=str(single_leaf_div),
            )
            self.assertFalse(res_single_compound["ok"])
            self.assertEqual(res_single_compound["resolved"], [])
            self.assertIn("feature: ['pro']", res_single_compound["error"])
            self.assertIn("refactoring: ['inherit'] (default)", res_single_compound["error"])

            single_leaf_match = tmp_home / "single_leaf_match.md"
            single_leaf_match.write_text("feature: inherit\n", encoding="utf-8")

            res_single_match = setup_runtime.resolve_role_models(
                role="feature, refactoring",
                surface="invoke_subagent",
                config_path=str(single_leaf_match),
            )
            self.assertTrue(res_single_match["ok"], res_single_match.get("error"))
            self.assertEqual(res_single_match["resolved"], ["inherit"])


class TestCanonicalAntigravityPaths(unittest.TestCase):
    def test_artifact_dir_and_hooks_registration_discover_jetski_and_ide(self):
        for subdir in (".gemini/jetski", ".gemini/antigravity-ide"):
            with isolated_home() as tmp_home:
                brain = tmp_home / subdir / "brain"
                brain.mkdir(parents=True)
                hooks_path = tmp_home / subdir / "hooks.json"
                hooks_path.write_text(
                    json.dumps(
                        {
                            "hooks": {
                                "PreToolUse": [
                                    {"command": "python3 pre_tool_safety.py"},
                                    {"command": "python3 pre_tool_model_policy.py"},
                                ]
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("ANTIGRAVITY_APP_DATA_DIR", None)
                    os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
                    art = setup_runtime.check_artifact_dir()
                    self.assertTrue(art["ok"])
                    self.assertEqual(Path(art["path"]).resolve(), brain.resolve())
                    hooks = setup_runtime.check_hooks_registration(cwd=tmp_home)
                    self.assertTrue(hooks["ok"])
                    self.assertIn(str(hooks_path.resolve()), hooks["registered_files"])

    def test_transcript_projector_resolves_jetski_app_data_dir(self):
        cs_scripts = str(REPO_ROOT / "skills" / "cloud-swarm" / "scripts")
        if cs_scripts not in sys.path:
            sys.path.insert(0, cs_scripts)
        import transcript_projector

        with isolated_home() as tmp_home:
            jetski_dir = tmp_home / ".gemini" / "jetski"
            jetski_dir.mkdir(parents=True)
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ANTIGRAVITY_APP_DATA_DIR", None)
                os.environ.pop("APP_DATA_DIR", None)
                resolved = transcript_projector.resolve_app_data_dir()
                self.assertEqual(resolved, jetski_dir.resolve())


if __name__ == "__main__":
    unittest.main()

