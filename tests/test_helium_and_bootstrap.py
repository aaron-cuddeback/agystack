#!/usr/bin/env python3
"""Tests for Gemini Helium defaults, global Vertex routing, --bootstrap-local, and SessionStart drift checks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SETUP_SCRIPTS = REPO_ROOT / "skills" / "setup-agystack" / "scripts"
SWARM_SCRIPTS = REPO_ROOT / "skills" / "cloud-swarm" / "scripts"

for _p in (str(SETUP_SCRIPTS), str(SWARM_SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cloud_dispatch  # noqa: E402
import cloud_worker  # noqa: E402
import session_start_drift_check  # noqa: E402
import setup_runtime  # noqa: E402


class TestHeliumDefaultsAndRouting(unittest.TestCase):
    def test_helium_aliases_and_effort_levels_across_surfaces(self) -> None:
        for raw in ("helium", "gemini-helium", "gemini-4-helium", "gemini-helium-low", "gemini-helium-medium", "gemini-helium-high", "gemini-helium-xhigh"):
            self.assertTrue(setup_runtime.is_valid_model_token(raw), f"expected valid token: {raw}")
            self.assertEqual(setup_runtime.normalize_model_for_surface(raw, "invoke_subagent")["resolved"], "flash")
            self.assertEqual(setup_runtime.normalize_model_for_surface(raw, "cloud_swarm")["resolved"], "gemini-helium")
            self.assertEqual(cloud_dispatch.resolve_swarm_model(cli_model=raw), "gemini-helium")
            self.assertEqual(cloud_worker.resolve_worker_model(raw_model=raw), "gemini-helium")

        self.assertEqual(setup_runtime.normalize_model_for_surface("gemini-helium", "native_swarm")["resolved"], "gemini-helium-high")
        self.assertEqual(setup_runtime.normalize_model_for_surface("gemini-helium-xhigh", "native_swarm")["resolved"], "gemini-helium-xhigh")
        self.assertEqual(setup_runtime.normalize_model_for_surface("gemini-4-helium-low", "native_swarm")["resolved"], "gemini-helium-low")

    def test_hydrogen_remains_accepted_as_legacy_fallback(self) -> None:
        for raw in ("hydrogen", "gemini-hydrogen", "gemini-4-hydrogen", "gemini-4-hydrogen-medium"):
            self.assertTrue(setup_runtime.is_valid_model_token(raw))
            self.assertEqual(setup_runtime.normalize_model_for_surface(raw, "invoke_subagent")["resolved"], "flash")
            self.assertEqual(setup_runtime.normalize_model_for_surface(raw, "cloud_swarm")["resolved"], "gemini-4-hydrogen")
            self.assertEqual(cloud_worker.resolve_worker_model(raw_model=raw), "gemini-4-hydrogen")

    def test_helium_routes_to_vertex_global_endpoint(self) -> None:
        self.assertEqual(cloud_dispatch._default_location_for_model("gemini-helium", "us-central1"), "global")
        self.assertEqual(
            cloud_dispatch._resolve_vertex_target_location("gemini-helium", "us-central1", None, False),
            "global",
        )
        self.assertEqual(
            cloud_worker._resolve_worker_vertex_location("gemini-helium", None),
            "global",
        )
        spec = cloud_dispatch._build_vertex_probe_spec(
            probe_model="gemini-helium",
            project="proj-123",
            region="us-central1",
            vertex_location=None,
            explicit_vertex_location=False,
        )
        self.assertEqual(spec["target_loc"], "global")
        self.assertIn("/locations/global/publishers/google/models/gemini-helium:generateContent", spec["probe_url"])

    def test_cloud_policy_allows_gemini_helium(self) -> None:
        policy = json.loads((REPO_ROOT / ".agystack-cloud-policy.json").read_text(encoding="utf-8"))
        self.assertIn("gemini-helium", policy["allowed_models"])
        self.assertIn("gemini-4-hydrogen", policy["allowed_models"])


class TestBootstrapLocalAndSessionStartDrift(unittest.TestCase):
    def test_bootstrap_local_is_idempotent_and_preserves_existing_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            config_dir = fake_home / ".gemini" / "config"
            config_dir.mkdir(parents=True, exist_ok=True)
            preexisting_hooks = {
                "aaron-operator-safety": {
                    "PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": "echo ok"}]}]
                }
            }
            (config_dir / "hooks.json").write_text(json.dumps(preexisting_hooks, indent=2) + "\n", encoding="utf-8")

            first = setup_runtime.bootstrap_local_environment(
                home=fake_home,
                plugin_root=REPO_ROOT,
                preset="universal",
                project_id="demo-project-123",
                bucket_name="demo-bucket",
                model="gemini-helium",
            )
            self.assertTrue(first["ok"])
            self.assertEqual(first["models"]["action"], "written")
            self.assertEqual(first["runtime"]["action"], "written")
            self.assertTrue(first["hooks"]["changed"])

            hooks_doc = json.loads((config_dir / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("aaron-operator-safety", hooks_doc)
            self.assertIn("agystack-safety", hooks_doc)
            self.assertIn("agystack-model-policy", hooks_doc)
            self.assertIn("agystack-session-drift", hooks_doc)

            runtime_doc = json.loads(
                (config_dir / "plugins" / "agystack" / "agystack-runtime.json").read_text(encoding="utf-8")
            )
            self.assertEqual(runtime_doc["runtime"], "local")
            self.assertEqual(runtime_doc["model"], "gemini-helium")
            self.assertEqual(runtime_doc["project_id"], "demo-project-123")
            self.assertEqual(runtime_doc["vertex_location"], "global")

            second = setup_runtime.bootstrap_local_environment(
                home=fake_home,
                plugin_root=REPO_ROOT,
                preset="universal",
                project_id="demo-project-123",
                bucket_name="demo-bucket",
                model="gemini-helium",
            )
            self.assertTrue(second["ok"])
            self.assertEqual(second["models"]["action"], "preserved")
            self.assertEqual(second["runtime"]["action"], "preserved")
            self.assertFalse(second["hooks"]["changed"])

    def test_session_start_drift_check_healthy_and_drifted_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir(parents=True, exist_ok=True)
            setup_runtime.bootstrap_local_environment(home=fake_home, plugin_root=REPO_ROOT)

            models_path = fake_home / ".gemini" / "config" / "plugins" / "agystack" / "agystack-models.md"
            hooks_path = fake_home / ".gemini" / "config" / "hooks.json"
            runtime_path = fake_home / ".gemini" / "config" / "plugins" / "agystack" / "agystack-runtime.json"

            healthy = session_start_drift_check.evaluate_session_drift(
                {"cwd": str(fake_home), "hookEventName": "SessionStart"},
                cwd=fake_home,
                hooks_json_paths=[hooks_path],
                model_config_path=models_path,
                runtime_config_path=runtime_path,
                skills_dir=fake_home / ".gemini" / "skills",
            )
            self.assertEqual(healthy, {})

            # Deprecated model configured triggers actionable SessionStart injectSteps
            models_path.write_text("swarm workers: gemini-3.8-flash\n", encoding="utf-8")
            deprecated = session_start_drift_check.evaluate_session_drift(
                {"cwd": str(fake_home), "hookEventName": "SessionStart"},
                cwd=fake_home,
                hooks_json_paths=[hooks_path],
                model_config_path=models_path,
                runtime_config_path=runtime_path,
            )
            self.assertIn("injectSteps", deprecated)
            msg = deprecated["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("gemini-3.8-flash", msg)
            self.assertIn("gemini-helium", msg)

            # Missing hooks.json also flags drift via CLI subprocess
            hooks_path.unlink()
            env = dict(os.environ, HOME=str(fake_home))
            proc = subprocess.run(
                [sys.executable, str(SETUP_SCRIPTS / "session_start_drift_check.py")],
                input=json.dumps({"cwd": str(fake_home), "hookEventName": "SessionStart"}),
                capture_output=True,
                text=True,
                env=env,
                cwd=fake_home,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            out = json.loads(proc.stdout)
            self.assertIn("injectSteps", out)
            self.assertIn("hooks.json", out["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_bootstrap_refuses_symlinked_gemini_ancestor_and_invalid_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside"
            outside.mkdir()
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            (fake_home / ".gemini").symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                setup_runtime.bootstrap_local_environment(home=fake_home, plugin_root=REPO_ROOT)

            clean_home = Path(tmp) / "clean_home"
            clean_home.mkdir()
            with self.assertRaises(ValueError):
                setup_runtime.bootstrap_local_environment(
                    home=clean_home, plugin_root=REPO_ROOT, model="gemini-99-bogus"
                )
            with self.assertRaises(ValueError):
                setup_runtime.bootstrap_local_environment(
                    home=clean_home, plugin_root=REPO_ROOT, region="global", project_id="demo-123"
                )

    def test_session_start_drift_catches_short_deprecated_alias_and_uses_abs_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir(parents=True, exist_ok=True)
            setup_runtime.bootstrap_local_environment(home=fake_home, plugin_root=REPO_ROOT)
            models_path = fake_home / ".gemini" / "config" / "plugins" / "agystack" / "agystack-models.md"
            hooks_path = fake_home / ".gemini" / "config" / "hooks.json"
            models_path.write_text("swarm workers: argon\n", encoding="utf-8")
            drifted = session_start_drift_check.evaluate_session_drift(
                {"cwd": str(fake_home), "hookEventName": "SessionStart"},
                cwd=fake_home,
                hooks_json_paths=[hooks_path],
                model_config_path=models_path,
            )
            self.assertIn("injectSteps", drifted)
            msg = drifted["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("argon", msg)
            self.assertIn(str(SETUP_SCRIPTS / "setup_runtime.py"), msg)

    def test_repo_environment_json_is_valid(self) -> None:
        env_json = json.loads((REPO_ROOT / ".agents" / "environment.json").read_text(encoding="utf-8"))
        self.assertIsInstance(env_json.get("install"), str)
        self.assertNotIn("pipefail", env_json["install"])
        self.assertIn("--bootstrap-local", env_json["install"])
        self.assertIn("bootstrap_guardrails.py", env_json["install"])


if __name__ == "__main__":
    unittest.main()
