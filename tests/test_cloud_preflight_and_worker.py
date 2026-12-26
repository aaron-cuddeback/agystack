import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib
import urllib.error
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts"))
import cloud_dispatch
import cloud_worker
from cloud_dispatch import (
    _build_vertex_probe_spec,
    _urlopen_with_backoff,
    build_gcloud_command,
    format_monitored_line,
    monitor_execution,
    parse_milestone_log,
    parse_worker_logs,
    resolve_swarm_model,
    run_preflight,
    stage_manifest,
)
from cloud_worker import (
    StagnancyTracker,
    ToolInvocationRecord,
    clean_repo_url,
    clone_and_checkout_task,
    create_agent_hooks,
    download_manifest,
    emit_milestone,
    execute_task,
    is_candidate_file,
    parse_task_manifest,
    resolve_use_vertex,
    resolve_worker_branch,
    resolve_worker_model,
)


class TestCloudWorkerGuardrails(unittest.TestCase):
    def test_candidate_file_filter_languages(self):
        # Legitimate candidate source files across Python, TS/JS, Go, and Rust
        self.assertTrue(is_candidate_file("src/main.py"))
        self.assertTrue(is_candidate_file("backend/app/service.py"))
        self.assertTrue(is_candidate_file("src/index.ts"))
        self.assertTrue(is_candidate_file("ui/components/App.tsx"))
        self.assertTrue(is_candidate_file("cmd/server/main.go"))
        self.assertTrue(is_candidate_file("pkg/api/handler.go"))
        self.assertTrue(is_candidate_file("src/ordering/mod.rs"))
        self.assertTrue(is_candidate_file("candidate-worker/src/lib.rs"))
        self.assertTrue(is_candidate_file("src/nested_dissection.rs"))

    def test_candidate_file_filter_default_excludes(self):
        # Default ignored directories
        ignored_dir_files = [
            ".git/config",
            ".agents/skills/tool.py",
            ".agystack/runtime.json",
            "node_modules/react/index.js",
            "target/debug/app",
            "vendor/cache/pkg.gem",
            ".cargo/config.toml",
            "dist/index.js",
            "build/lib.so",
            ".venv/bin/activate",
            "__pycache__/app.cpython-311.pyc",
        ]
        for f in ignored_dir_files:
            self.assertFalse(is_candidate_file(f), f"Expected {f} to be excluded by default dir rules.")

        # Default exact excluded files
        exact_files = [".git", ".agystack", ".agents"]
        for f in exact_files:
            self.assertFalse(is_candidate_file(f), f"Expected exact file {f} to be excluded.")

    def test_candidate_file_filter_custom_includes_and_excludes(self):
        # Custom candidate list
        explicit_candidates = ["src/model/", "scripts/eval.py"]
        self.assertTrue(is_candidate_file("src/model/transformer.py", explicit_candidates=explicit_candidates))
        self.assertTrue(is_candidate_file("scripts/eval.py", explicit_candidates=explicit_candidates))
        self.assertFalse(is_candidate_file("src/other/worker.py", explicit_candidates=explicit_candidates))
        self.assertFalse(is_candidate_file("main.py", explicit_candidates=explicit_candidates))

        # Custom excludes list
        explicit_excludes = ["src/generated/", "proto/"]
        self.assertFalse(is_candidate_file("src/generated/types.ts", explicit_excludes=explicit_excludes))
        self.assertFalse(is_candidate_file("proto/service.pb.go", explicit_excludes=explicit_excludes))
        self.assertTrue(is_candidate_file("src/valid.ts", explicit_excludes=explicit_excludes))

    def test_parse_worker_logs(self):
        log_sample = """
================================================================================
[STATUS: PASS]
Evidence:
- Task Index: 0
- Branch: worker-0
- Commit SHA: abc1234
Summary:
Optimized Subtree Round 5 gating successfully.
================================================================================
"""
        parsed = parse_worker_logs(log_sample)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["status"], "PASS")
        self.assertIn("Optimized Subtree Round 5", parsed[0]["summary"])

    def test_emit_milestone_formatting(self):
        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            emit_milestone(0, "BOOTING")
            self.assertEqual(mock_out.getvalue(), "[MILESTONE] [TASK 0] [PHASE: BOOTING]\n")

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            emit_milestone(3, "RUNNING_AGENT", "Antigravity SDK agent turn 1")
            self.assertEqual(
                mock_out.getvalue(),
                "[MILESTONE] [TASK 3] [PHASE: RUNNING_AGENT] Antigravity SDK agent turn 1\n",
            )

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            emit_milestone(1, "COMPLETE", "PASS")
            self.assertEqual(mock_out.getvalue(), "[MILESTONE] [TASK 1] [PHASE: COMPLETE] PASS\n")

    def test_parse_milestone_log(self):
        res = parse_milestone_log("[MILESTONE] [TASK 0] [PHASE: BOOTING]")
        self.assertIsNotNone(res)
        self.assertEqual(res["task_index"], "0")
        self.assertEqual(res["phase"], "BOOTING")
        self.assertEqual(res["detail"], "")

        res = parse_milestone_log("[MILESTONE] [TASK 2] [PHASE: COMPLETE] PASS")
        self.assertIsNotNone(res)
        self.assertEqual(res["task_index"], "2")
        self.assertEqual(res["phase"], "COMPLETE")
        self.assertEqual(res["detail"], "PASS")

        res = parse_milestone_log(
            "2026-09-04T22:30:00.123Z [MILESTONE]  [TASK 5]  [PHASE: RUNNING_AGENT]  evaluating slice 0..10"
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["task_index"], "5")
        self.assertEqual(res["phase"], "RUNNING_AGENT")
        self.assertEqual(res["detail"], "evaluating slice 0..10")

        self.assertIsNone(parse_milestone_log("Building candidate worker..."))
        self.assertIsNone(parse_milestone_log("[STATUS: PASS]"))

    def test_build_gcloud_command_sync_and_async(self):
        cmd_async = build_gcloud_command(
            job_name="test-swarm-job",
            tasks_count=4,
            parallelism=10,
            region="us-central1",
            project="test-project",
            env_vars={"KEY1": "VAL1"},
            wait=False,
            max_retries=0,
        )
        self.assertIn("--async", cmd_async)
        self.assertNotIn("--wait", cmd_async)
        self.assertIn("--tasks=4", cmd_async)
        self.assertNotIn("--parallelism", " ".join(cmd_async))
        self.assertNotIn("--max-retries", " ".join(cmd_async))

        cmd_sync = build_gcloud_command(
            job_name="test-swarm-job",
            tasks_count=4,
            parallelism=10,
            region="us-central1",
            project="test-project",
            env_vars={"KEY1": "VAL1"},
            wait=True,
            max_retries=2,
        )
        self.assertIn("--wait", cmd_sync)
        self.assertNotIn("--async", cmd_sync)
        self.assertNotIn("--parallelism", " ".join(cmd_sync))
        self.assertNotIn("--max-retries", " ".join(cmd_sync))

    @patch("subprocess.run")
    def test_monitor_execution_under_threshold(self, mock_subproc):
        describe_output = json.dumps({
            "metadata": {"name": "test-exec-123"},
            "status": {
                "conditions": [{"type": "Completed", "status": "True"}],
                "succeededCount": 2,
            },
        })
        logging_output = "[MILESTONE] [TASK 0] [PHASE: BOOTING]\n[MILESTONE] [TASK 0] [PHASE: COMPLETE] PASS\n"

        def fake_run(cmd, *args, **kwargs):
            m = MagicMock()
            m.returncode = 0
            if "describe" in cmd:
                m.stdout = describe_output
            elif "logging" in cmd:
                m.stdout = logging_output
            else:
                m.stdout = ""
            return m

        mock_subproc.side_effect = fake_run

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            desc = monitor_execution(
                execution_name="test-exec-123",
                project="test-proj",
                region="us-central1",
                task_count=2,
                poll_interval=0.01,
            )
            out = mock_out.getvalue()
            self.assertIn("[MILESTONE] [TASK 0] [PHASE: BOOTING]", out)
            self.assertIn("[MILESTONE] [TASK 0] [PHASE: COMPLETE] PASS", out)
            self.assertIsNotNone(desc)

    @patch("subprocess.run")
    def test_monitor_execution_over_threshold(self, mock_subproc):
        describe_output = json.dumps({
            "metadata": {"name": "test-exec-456"},
            "status": {
                "conditions": [{"type": "Completed", "status": "True"}],
                "succeededCount": 5,
                "runningCount": 0,
                "failedCount": 0,
            },
        })

        mock_res = MagicMock()
        mock_res.returncode = 0
        mock_res.stdout = describe_output
        mock_subproc.return_value = mock_res

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            desc = monitor_execution(
                execution_name="test-exec-456",
                project="test-proj",
                region="us-central1",
                task_count=5,
                poll_interval=0.01,
            )
            out = mock_out.getvalue()
            self.assertIn("[Cloud Swarm] Progress: 5/5 succeeded, 0 running, 0 failed.", out)
            self.assertIsNotNone(desc)

    def test_format_monitored_line_standard(self):
        line = "[MILESTONE] [TASK 0] [PHASE: BOOTING]"
        self.assertEqual(format_monitored_line(line), line)
        line2 = "[STATUS: RUNNING] Normal status update"
        self.assertEqual(format_monitored_line(line2), line2)

    def test_format_monitored_line_alarm_color_tty(self):
        line = "[ALARM] Stagnancy detected in task 3"
        formatted = format_monitored_line(line, use_color=True)
        self.assertEqual(
            formatted,
            "\033[91;1m[ALARM] >>> Stagnancy detected in task 3 <<<\033[0m",
        )
        self.assertNotIn("[ALARM] >>> [ALARM]", formatted)

    def test_format_monitored_line_alarm_no_color(self):
        line = "[ALARM] Stagnancy detected in task 3"
        formatted = format_monitored_line(line, use_color=False)
        self.assertEqual(formatted, "[ALARM] >>> Stagnancy detected in task 3 <<<")
        self.assertNotIn("\033[", formatted)
        self.assertEqual(format_monitored_line("[ALARM]", use_color=False), "[ALARM]")

    def test_format_monitored_line_alarm_idempotency(self):
        already_wrapped = "[ALARM] >>> already alerted <<<"
        self.assertEqual(
            format_monitored_line(already_wrapped, use_color=False),
            already_wrapped,
        )
        self.assertEqual(
            format_monitored_line(already_wrapped, use_color=True),
            f"\033[91;1m{already_wrapped}\033[0m",
        )

    def test_format_monitored_line_potential_loop(self):
        line = "[MILESTONE] [TASK 2] [PHASE: POTENTIAL_LOOP] repeated command detected"
        self.assertEqual(
            format_monitored_line(line, use_color=False),
            f"[ALARM] >>> {line} <<<",
        )
        self.assertEqual(
            format_monitored_line(line, use_color=True),
            f"\033[91;1m[ALARM] >>> {line} <<<\033[0m",
        )

    def test_format_monitored_line_no_false_positive_on_args(self):
        line = "[MILESTONE] 1 TOOL_START grep_search {'query': 'POTENTIAL_LOOP'}"
        self.assertEqual(format_monitored_line(line, use_color=True), line)
        line2 = "[MILESTONE] 2 TOOL_START view_file {'path': '/some/[ALARM]/file.py'}"
        self.assertEqual(format_monitored_line(line2, use_color=True), line2)
        line3 = "[MILESTONE] 3 TOOL_START run_command {'command': 'echo WAITING_FOR_ORCHESTRATOR'}"
        self.assertEqual(format_monitored_line(line3, use_color=True), line3)
        self.assertEqual(format_monitored_line(line3, use_color=False), line3)

    def test_format_monitored_line_waiting_for_orchestrator(self):
        line = "[TASK 1] WAITING_FOR_ORCHESTRATOR steer input needed"
        self.assertEqual(
            format_monitored_line(line, use_color=False),
            "[WAITING_FOR_ORCHESTRATOR] >>> [TASK 1] WAITING_FOR_ORCHESTRATOR steer input needed <<<",
        )
        self.assertEqual(
            format_monitored_line(line, use_color=True),
            "\033[93;1m[WAITING_FOR_ORCHESTRATOR] >>> [TASK 1] WAITING_FOR_ORCHESTRATOR steer input needed <<<\033[0m",
        )
        bare_waiting = "WAITING_FOR_ORCHESTRATOR input needed"
        self.assertEqual(
            format_monitored_line(bare_waiting, use_color=False),
            "[WAITING_FOR_ORCHESTRATOR] >>> WAITING_FOR_ORCHESTRATOR input needed <<<",
        )
        already_wrapped = "[WAITING_FOR_ORCHESTRATOR] >>> steer needed <<<"
        self.assertEqual(format_monitored_line(already_wrapped, use_color=False), already_wrapped)
        self.assertEqual(
            format_monitored_line(already_wrapped, use_color=True),
            f"\033[93;1m{already_wrapped}\033[0m",
        )

    @patch("subprocess.run")
    def test_monitor_execution_alarm_streaming(self, mock_subproc):
        describe_output = json.dumps({
            "metadata": {"name": "test-exec-alarm"},
            "status": {
                "conditions": [{"type": "Completed", "status": "True"}],
                "succeededCount": 1,
            },
        })
        logging_output = (
            "[MILESTONE] [TASK 0] [PHASE: BOOTING]\n"
            "[ALARM] Task 0 stuck in loop\n"
            "[TASK 0] WAITING_FOR_ORCHESTRATOR needs approval\n"
            "[MILESTONE] 0 TOOL_START grep_search {'query': 'POTENTIAL_LOOP'}\n"
        )

        def fake_run(cmd, *args, **kwargs):
            m = MagicMock()
            m.returncode = 0
            if "describe" in cmd:
                m.stdout = describe_output
            elif "logging" in cmd:
                m.stdout = logging_output
            else:
                m.stdout = ""
            return m

        mock_subproc.side_effect = fake_run

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            desc = monitor_execution(
                execution_name="test-exec-alarm",
                project="test-proj",
                region="us-central1",
                task_count=1,
                poll_interval=0.01,
            )
            out = mock_out.getvalue()
            self.assertIn("[MILESTONE] [TASK 0] [PHASE: BOOTING]", out)
            self.assertIn("[ALARM] >>> Task 0 stuck in loop <<<", out)
            self.assertNotIn("[ALARM] >>> [ALARM]", out)
            self.assertIn(
                "[WAITING_FOR_ORCHESTRATOR] >>> [TASK 0] WAITING_FOR_ORCHESTRATOR needs approval <<<",
                out,
            )
            self.assertIn(
                "[MILESTONE] 0 TOOL_START grep_search {'query': 'POTENTIAL_LOOP'}",
                out,
            )
            self.assertNotIn(">>> [MILESTONE] 0 TOOL_START", out)
            self.assertIsNotNone(desc)


class TestTaskExecutionAndValidation(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.repo_dir = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_command_runner_success(self):
        task_item = {"type": "command", "command": "echo 'command test output'"}
        status, output = execute_task(
            task_item=task_item,
            task_brief="",
            repo_dir=self.repo_dir,
            model_override="",
            api_key="",
        )
        self.assertEqual(status, "PASS")
        self.assertIn("command test output", output)

    def test_command_runner_failure(self):
        task_item = {
            "type": "command",
            "command": f'"{sys.executable}" -c "import sys; print(\'failing command\', file=sys.stderr); sys.exit(1)"',
        }
        status, output = execute_task(
            task_item=task_item,
            task_brief="",
            repo_dir=self.repo_dir,
            model_override="",
            api_key="",
        )
        self.assertEqual(status, "ISSUES")
        self.assertIn("failing command", output)

    def test_agent_mode_passes_poteto_system_prompt_to_config(self):
        mock_ag = MagicMock()
        mock_config = MagicMock()
        mock_ag.LocalAgentConfig = mock_config
        mock_ag.CapabilitiesConfig = MagicMock()
        mock_ag.policy.allow_all = MagicMock()

        mock_agent_instance = MagicMock()
        mock_resp = MagicMock()
        mock_resp.text = AsyncMock(return_value="completed successfully\n[STATUS: PASS]")
        mock_agent_instance.chat = AsyncMock(return_value=mock_resp)

        mock_agent_cm = MagicMock()
        mock_agent_cm.__aenter__ = AsyncMock(return_value=mock_agent_instance)
        mock_agent_cm.__aexit__ = AsyncMock(return_value=None)
        mock_ag.Agent = MagicMock(return_value=mock_agent_cm)

        modules_patch = {
            "google": MagicMock(),
            "google.antigravity": mock_ag,
        }
        with patch.dict(sys.modules, modules_patch):
            status, output = execute_task(
                task_item={"type": "agent"},
                task_brief="Implement PR-5",
                repo_dir=self.repo_dir,
                model_override="gemini-3.8-flash",
                api_key="test-key",
            )
            self.assertEqual(status, "PASS")
            mock_config.assert_called_once()
            call_kwargs = mock_config.call_args[1]
            self.assertIn("system_prompt", call_kwargs)
            self.assertIn("poteto", call_kwargs["system_prompt"].lower())
            self.assertIn("surgical", call_kwargs["system_prompt"].lower())
            self.assertIn("unslopped", call_kwargs["system_prompt"].lower())

    def test_agent_mode_env_var_overrides_poteto_system_prompt(self):
        mock_ag = MagicMock()
        mock_config = MagicMock()
        mock_ag.LocalAgentConfig = mock_config
        mock_ag.CapabilitiesConfig = MagicMock()
        mock_ag.policy.allow_all = MagicMock()

        mock_agent_instance = MagicMock()
        mock_resp = MagicMock()
        mock_resp.text = AsyncMock(return_value="done\n[STATUS: PASS]")
        mock_agent_instance.chat = AsyncMock(return_value=mock_resp)

        mock_agent_cm = MagicMock()
        mock_agent_cm.__aenter__ = AsyncMock(return_value=mock_agent_instance)
        mock_agent_cm.__aexit__ = AsyncMock(return_value=None)
        mock_ag.Agent = MagicMock(return_value=mock_agent_cm)

        modules_patch = {
            "google": MagicMock(),
            "google.antigravity": mock_ag,
        }
        custom_prompt = "Custom system prompt for worker override"
        with patch.dict(sys.modules, modules_patch), patch.dict(os.environ, {"AGYSTACK_WORKER_SYSTEM_PROMPT": custom_prompt}):
            status, output = execute_task(
                task_item={"type": "agent"},
                task_brief="Custom prompt task",
                repo_dir=self.repo_dir,
                model_override="gemini-3.8-flash",
                api_key="test-key",
            )
            self.assertEqual(status, "PASS")
            call_kwargs = mock_config.call_args[1]
            self.assertEqual(call_kwargs.get("system_prompt"), custom_prompt)

    def test_agent_mode_typeerror_fallback_pops_optional_keys(self):
        mock_ag = MagicMock()
        mock_ag.CapabilitiesConfig = MagicMock()
        mock_ag.policy.allow_all = MagicMock()

        def fake_local_agent_config(**kwargs):
            if "system_prompt" in kwargs or "custom_tools" in kwargs:
                raise TypeError("unsupported parameter")
            return MagicMock()

        mock_ag.LocalAgentConfig = MagicMock(side_effect=fake_local_agent_config)

        mock_agent_instance = MagicMock()
        mock_resp = MagicMock()
        mock_resp.text = AsyncMock(return_value="fallback success\n[STATUS: PASS]")
        mock_agent_instance.chat = AsyncMock(return_value=mock_resp)

        mock_agent_cm = MagicMock()
        mock_agent_cm.__aenter__ = AsyncMock(return_value=mock_agent_instance)
        mock_agent_cm.__aexit__ = AsyncMock(return_value=None)
        mock_ag.Agent = MagicMock(return_value=mock_agent_cm)

        modules_patch = {
            "google": MagicMock(),
            "google.antigravity": mock_ag,
        }
        with patch.dict(sys.modules, modules_patch), patch("cloud_worker.emit_milestone") as mock_milestone:
            status, output = execute_task(
                task_item={"type": "agent"},
                task_brief="Implement PR-5 with fallback",
                repo_dir=self.repo_dir,
                model_override="gemini-3.8-flash",
                api_key="test-key",
            )
            self.assertEqual(status, "PASS")
            self.assertEqual(mock_ag.LocalAgentConfig.call_count, 2)
            fallback_kwargs = mock_ag.LocalAgentConfig.call_args[1]
            self.assertNotIn("system_prompt", fallback_kwargs)
            self.assertNotIn("custom_tools", fallback_kwargs)
            milestone_phases = [call.args[1] for call in mock_milestone.call_args_list]
            self.assertIn("AGENT_FALLBACK", milestone_phases)


class TestPreflightGlobalAndRegionalURL(unittest.TestCase):
    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_vertex_global_url_and_headers(self, mock_subproc, mock_urlopen):
        def fake_run(cmd, *args, **kwargs):
            m = MagicMock()
            m.returncode = 0
            if "print-access-token" in cmd:
                m.stdout = "token-xyz\n"
            else:
                m.stdout = "HEAD\n"
            return m
        mock_subproc.side_effect = fake_run

        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        run_preflight(
            repo_url="https://github.com/test/repo.git",
            gh_token="gh-token",
            use_vertex=True,
            gemini_api_key="",
            project="my-gcp-project",
            region="us-central1",
            model="gemini-3.8-flash",
            dry_run=False,
            gcs_bucket="test-bucket",
        )

        mock_urlopen.assert_called_once()
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(
            req.full_url,
            "https://aiplatform.googleapis.com/v1/projects/my-gcp-project/locations/global/publishers/google/models/gemini-3.8-flash:generateContent",
        )
        self.assertEqual(req.get_header("X-goog-user-project"), "my-gcp-project")
        self.assertEqual(req.get_header("Authorization"), "Bearer token-xyz")
        req_body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(req_body.get("generationConfig", {}).get("maxOutputTokens"), 1)

    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_vertex_regional_url_and_headers(self, mock_subproc, mock_urlopen):
        def fake_run(cmd, *args, **kwargs):
            m = MagicMock()
            m.returncode = 0
            if "print-access-token" in cmd:
                m.stdout = "token-xyz\n"
            else:
                m.stdout = "HEAD\n"
            return m
        mock_subproc.side_effect = fake_run

        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        run_preflight(
            repo_url="https://github.com/test/repo.git",
            gh_token="gh-token",
            use_vertex=True,
            gemini_api_key="",
            project="my-gcp-project",
            region="europe-west4",
            model="gemini-1.5-flash",
            dry_run=False,
            gcs_bucket="test-bucket",
        )

        mock_urlopen.assert_called_once()
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(
            req.full_url,
            "https://europe-west4-aiplatform.googleapis.com/v1/projects/my-gcp-project/locations/europe-west4/publishers/google/models/gemini-1.5-flash:generateContent",
        )
        self.assertEqual(req.get_header("X-goog-user-project"), "my-gcp-project")

    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_vertex_partner_model_url_and_guidance(self, mock_subproc, mock_urlopen):
        def fake_run(cmd, *args, **kwargs):
            m = MagicMock()
            m.returncode = 0
            if "print-access-token" in cmd:
                m.stdout = "token-xyz\n"
            else:
                m.stdout = "HEAD\n"
            return m
        mock_subproc.side_effect = fake_run

        # 1. Success case: verifies rawPredict endpoint and resolution to claude-3-opus@20240229 in us-east5
        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        run_preflight(
            repo_url="https://github.com/test/repo.git",
            gh_token="gh-token",
            use_vertex=True,
            gemini_api_key="",
            project="my-gcp-project",
            region="global",
            model="opus-5.5",
            dry_run=False,
            gcs_bucket="test-bucket",
        )

        mock_urlopen.assert_called_once()
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(
            req.full_url,
            "https://us-east5-aiplatform.googleapis.com/v1/projects/my-gcp-project/locations/us-east5/publishers/anthropic/models/claude-3-opus@20240229:rawPredict",
        )
        self.assertEqual(req.get_header("X-goog-user-project"), "my-gcp-project")
        self.assertEqual(req.get_header("Authorization"), "Bearer token-xyz")
        req_body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(req_body.get("anthropic_version"), "vertex-2023-10-16")
        self.assertEqual(req_body.get("messages"), [{"role": "user", "content": "ping"}])
        self.assertEqual(req_body.get("max_tokens"), 1)

        # 2. HTTP 404 error case: raises RuntimeError with Model Garden instructions
        mock_urlopen.reset_mock()
        http_404 = urllib.error.HTTPError(
            url=req.full_url,
            code=404,
            msg="Not Found",
            hdrs={},
            fp=io.BytesIO(b'{"error": {"code": 404, "message": "Publisher model not found"}}'),
        )
        mock_urlopen.side_effect = http_404

        with self.assertRaises(RuntimeError) as ctx:
            run_preflight(
                repo_url="https://github.com/test/repo.git",
                gh_token="gh-token",
                use_vertex=True,
                gemini_api_key="",
                project="my-gcp-project",
                region="global",
                model="opus-5.5",
                dry_run=False,
                gcs_bucket="test-bucket",
            )
        err_msg = str(ctx.exception)
        self.assertIn("opus-5.5", err_msg)
        self.assertIn("claude-3-opus@20240229", err_msg)
        self.assertIn("us-east5", err_msg)
        self.assertIn("404 Not Found", err_msg)
        self.assertIn("Model Garden", err_msg)
        self.assertIn("Enable", err_msg)

    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_vertex_deepseek_model_url(self, mock_subproc, mock_urlopen):
        def fake_run(cmd, *args, **kwargs):
            m = MagicMock()
            m.returncode = 0
            if "print-access-token" in cmd:
                m.stdout = "token-xyz\n"
            else:
                m.stdout = "HEAD\n"
            return m
        mock_subproc.side_effect = fake_run

        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        run_preflight(
            repo_url="https://github.com/test/repo.git",
            gh_token="gh-token",
            use_vertex=True,
            gemini_api_key="",
            project="my-gcp-project",
            region="global",
            model="deepseek-v4.1-flash",
            dry_run=False,
            gcs_bucket="test-bucket",
        )

        mock_urlopen.assert_called_once()
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(
            req.full_url,
            "https://aiplatform.googleapis.com/v1/projects/my-gcp-project/locations/global/publishers/deepseek-ai/models/deepseek-v4.1-flash-maas:generateContent",
        )
        self.assertEqual(req.get_header("X-goog-user-project"), "my-gcp-project")
        self.assertEqual(req.get_header("Authorization"), "Bearer token-xyz")
        req_body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(req_body.get("generationConfig", {}).get("maxOutputTokens"), 1)

    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_deepseek_auto_vertex_and_canonical_alias(self, mock_subproc, mock_urlopen):
        def fake_run(cmd, *args, **kwargs):
            m = MagicMock()
            m.returncode = 0
            if "print-access-token" in cmd:
                m.stdout = "token-xyz\n"
            else:
                m.stdout = "HEAD\n"
            return m
        mock_subproc.side_effect = fake_run

        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        run_preflight(
            repo_url="https://github.com/test/repo.git",
            gh_token="gh-token",
            use_vertex=False,
            gemini_api_key="",
            project="my-gcp-project",
            region="global",
            model="deepseek",
            dry_run=False,
            gcs_bucket="test-bucket",
        )

        mock_urlopen.assert_called_once()
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(
            req.full_url,
            "https://aiplatform.googleapis.com/v1/projects/my-gcp-project/locations/global/publishers/deepseek-ai/models/deepseek-v4.1-flash-maas:generateContent",
        )
        self.assertEqual(req.get_header("Authorization"), "Bearer token-xyz")
        req_body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(req_body.get("generationConfig", {}).get("maxOutputTokens"), 1)

    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_vertex_gemini_generation_config_max_output_tokens(self, mock_subproc, mock_urlopen):
        def fake_run(cmd, *args, **kwargs):
            m = MagicMock()
            m.returncode = 0
            if "print-access-token" in cmd:
                m.stdout = "token-xyz\n"
            else:
                m.stdout = "HEAD\n"
            return m
        mock_subproc.side_effect = fake_run

        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        run_preflight(
            repo_url="https://github.com/test/repo.git",
            gh_token="gh-token",
            use_vertex=True,
            gemini_api_key="",
            project="my-gcp-project",
            region="us-central1",
            model="gemini-4-argon",
            dry_run=False,
            gcs_bucket="test-bucket",
        )

        mock_urlopen.assert_called_once()
        req = mock_urlopen.call_args[0][0]
        req_body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(req_body.get("generationConfig", {}).get("maxOutputTokens"), 1)

    def test_tier3_dedicated_models_interception(self):
        for model in ("glm-5-3-flash", "llama-3.3-70b", "GLM-5-3-FLASH", "Llama-3.3-70b", "glm-5.3", "llama-3.3", "glm-5.3-flash", "llama-3.3-70b-instruct"):
            with self.subTest(model=model):
                with self.assertRaises(RuntimeError) as ctx:
                    run_preflight(
                        repo_url="https://github.com/org/repo.git",
                        gh_token="test-token",
                        use_vertex=True,
                        gemini_api_key="",
                        project="test-proj",
                        region="us-central1",
                        model=model,
                        dry_run=False,
                    )
                self.assertIn("Tier 3 open-weights model requiring a dedicated GPU cluster endpoint", str(ctx.exception))
                self.assertIn("gemini-4-neon, gemini-4-carbon, gemini-helium, gemini-4-hydrogen, deepseek-v4.1-flash", str(ctx.exception))

    def test_cloud_dispatch_list_models_flag(self):
        import cloud_dispatch
        with patch("sys.argv", ["cloud_dispatch.py", "--list-models"]), patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            cloud_dispatch.main()
            out = mock_out.getvalue()
            self.assertIn("Vertex AI Model Garden Tiers for Cloud Swarms:", out)
            self.assertIn("Tier 1: Native MaaS", out)
            self.assertIn("Tier 2: Gated Partner MaaS", out)
            self.assertIn("Tier 3: Dedicated GPU Cluster Endpoints", out)
            self.assertIn("glm-5-3-flash", out)
            self.assertIn("llama-3.3-70b", out)
            self.assertIn("gemini-4-neon", out)
            self.assertIn("gemini-4-carbon", out)
            self.assertIn("gemini-helium", out)
            self.assertIn("gemini-4-argon", out)
            self.assertIn("gemini-4-hydrogen", out)
            self.assertIn("deepseek-v4.1-flash", out)

    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_free_tier_indicator_rejection(self, mock_subproc, mock_urlopen):
        mock_subproc.return_value = MagicMock(returncode=0, stdout="HEAD\n")

        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.read.return_value = b'{"error": "rate limit <= 5 rpm"}'
        mock_resp.headers = {"x-rate-limit": "5rpm"}
        mock_urlopen.return_value = mock_resp

        with self.assertRaises(RuntimeError) as ctx:
            run_preflight(
                repo_url="https://github.com/test/repo.git",
                gh_token="gh-token",
                use_vertex=False,
                gemini_api_key="AIzaTestKey",
                project="",
                region="us-central1",
                model="gemini-3.8-flash",
                dry_run=False,
                gcs_bucket="test-bucket",
            )
        self.assertIn("Free-tier Gemini API key detected", str(ctx.exception))

    def test_resolve_swarm_model_cli_override(self):
        # Direct CLI override takes highest precedence
        self.assertEqual(resolve_swarm_model(cli_model="gemini-2.5-flash"), "gemini-2.5-flash")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-3.7-flash"), "gemini-3.7-flash")

    def test_resolve_swarm_model_tier_mappings(self):
        # Tiers map to concrete Cloud Run / Vertex AI models
        self.assertEqual(resolve_swarm_model(cli_model="pro"), "gemini-3.1-pro")
        self.assertEqual(resolve_swarm_model(cli_model="flash"), "gemini-helium")
        self.assertEqual(resolve_swarm_model(cli_model="flash_lite"), "gemini-3.1-flash-lite")
        self.assertEqual(resolve_swarm_model(cli_model="flash-lite"), "gemini-3.1-flash-lite")
        self.assertEqual(resolve_swarm_model(cli_model="inherit"), "gemini-helium")
        self.assertEqual(resolve_swarm_model(cli_model="auto"), "gemini-helium")
        self.assertEqual(resolve_swarm_model(cli_model="inherit-parent"), "gemini-helium")
        self.assertEqual(resolve_swarm_model(cli_model="inherit_parent"), "gemini-helium")
        self.assertEqual(resolve_swarm_model(cli_model="helium"), "gemini-helium")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-helium"), "gemini-helium")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-4-helium"), "gemini-helium")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-helium-xhigh"), "gemini-helium")
        self.assertEqual(resolve_swarm_model(cli_model="argon"), "gemini-4-argon")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-argon"), "gemini-4-argon")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-4-argon-high"), "gemini-4-argon")
        self.assertEqual(resolve_swarm_model(cli_model="neon"), "gemini-4-neon")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-4-neon"), "gemini-4-neon")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-4-neon-xhigh"), "gemini-4-neon")
        self.assertEqual(resolve_swarm_model(cli_model="carbon"), "gemini-4-carbon")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-carbon"), "gemini-4-carbon")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-4-carbon"), "gemini-4-carbon")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-4-carbon-high"), "gemini-4-carbon")
        self.assertEqual(resolve_swarm_model(cli_model="hydrogen"), "gemini-4-hydrogen")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-4-hydrogen-medium"), "gemini-4-hydrogen")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-3.8-flash-high"), "gemini-3.8-flash")
        self.assertEqual(resolve_swarm_model(cli_model="orchestrator"), "gemini-helium")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-pro-orchestrator-g1-pro"), "gemini-helium")
        self.assertEqual(resolve_swarm_model(cli_model="gemini-pro-orchestrator-neon"), "gemini-helium")
        self.assertEqual(resolve_swarm_model(cli_model="gemini"), "gemini-helium")
        self.assertEqual(resolve_swarm_model(cli_model="deepseek"), "deepseek-v4.1-flash")
        self.assertEqual(resolve_swarm_model(cli_model="deepseek-flash"), "deepseek-v4.1-flash")
        self.assertEqual(cloud_worker.resolve_worker_model("helium"), "gemini-helium")
        self.assertEqual(cloud_worker.resolve_worker_model("gemini-4-helium"), "gemini-helium")
        self.assertEqual(cloud_worker.resolve_worker_model("gemini-helium-xhigh"), "gemini-helium")
        self.assertEqual(cloud_worker.resolve_worker_model("argon"), "gemini-4-argon")
        self.assertEqual(cloud_worker.resolve_worker_model("gemini-4-argon-high"), "gemini-4-argon")
        self.assertEqual(cloud_worker.resolve_worker_model("neon"), "gemini-4-neon")
        self.assertEqual(cloud_worker.resolve_worker_model("gemini-4-neon"), "gemini-4-neon")
        self.assertEqual(cloud_worker.resolve_worker_model("gemini-4-neon-xhigh"), "gemini-4-neon")
        self.assertEqual(cloud_worker.resolve_worker_model("carbon"), "gemini-4-carbon")
        self.assertEqual(cloud_worker.resolve_worker_model("gemini-carbon"), "gemini-4-carbon")
        self.assertEqual(cloud_worker.resolve_worker_model("gemini-4-carbon"), "gemini-4-carbon")
        self.assertEqual(cloud_worker.resolve_worker_model("gemini-4-carbon-high"), "gemini-4-carbon")
        self.assertEqual(cloud_worker.resolve_worker_model("hydrogen"), "gemini-4-hydrogen")
        self.assertEqual(cloud_worker.resolve_worker_model("gemini-4-hydrogen-medium"), "gemini-4-hydrogen")
        self.assertEqual(cloud_worker.resolve_worker_model("gemini-3.8-flash-high"), "gemini-3.8-flash")
        self.assertEqual(cloud_worker.resolve_worker_model("orchestrator"), "gemini-helium")
        self.assertEqual(cloud_worker.resolve_worker_model("gemini-pro-orchestrator-g1-pro"), "gemini-helium")
        self.assertEqual(cloud_worker.resolve_worker_model("gemini-pro-orchestrator-neon"), "gemini-helium")
        self.assertEqual(cloud_worker.resolve_worker_model("deepseek"), "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas")
        self.assertEqual(cloud_worker.resolve_worker_model("deepseek-flash"), "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas")

    def test_resolve_swarm_model_parent_model_inheritance(self):
        # Explicit parent_model argument
        self.assertEqual(
            resolve_swarm_model(cli_model="inherit", parent_model="gemini-3.7-flash"),
            "gemini-3.7-flash",
        )
        self.assertEqual(
            resolve_swarm_model(cli_model="auto", parent_model="gemini-3.1-pro"),
            "gemini-3.1-pro",
        )
        # Inherited from ANTIGRAVITY_MODEL env var
        with patch.dict(os.environ, {"ANTIGRAVITY_MODEL": "claude-3-7-sonnet"}):
            self.assertEqual(resolve_swarm_model(cli_model="inherit"), "claude-3-7-sonnet")
        # Inherited from GEMINI_MODEL env var
        with patch.dict(os.environ, {"GEMINI_MODEL": "gemini-2.5-flash"}):
            self.assertEqual(resolve_swarm_model(cli_model="inherit"), "gemini-2.5-flash")
        self.assertEqual(
            resolve_swarm_model(cli_model="inherit", parent_model="gemini-pro-orchestrator"),
            "gemini-helium",
        )
        self.assertEqual(
            resolve_swarm_model(cli_model="inherit", parent_model="gemini-pro-orchestrator-carbon"),
            "gemini-helium",
        )
        with patch.dict(os.environ, {"ANTIGRAVITY_MODEL": "gemini-pro-orchestrator-carbon"}):
            self.assertEqual(resolve_swarm_model(cli_model="inherit"), "gemini-helium")

    def test_resolve_swarm_model_runtime_config_and_agystack_models(self):
        # Explicit model in runtime config
        self.assertEqual(resolve_swarm_model(runtime_model="gemini-2.5-pro"), "gemini-2.5-pro")

        # When runtime config is 'inherit', it resolves to role or default
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            f.write("# Model config\nswarm workers: pro\n")
            f_path = Path(f.name)
        try:
            resolved = resolve_swarm_model(runtime_model="inherit", agystack_models_path=f_path)
            self.assertEqual(resolved, "gemini-3.1-pro")
        finally:
            f_path.unlink(missing_ok=True)

    def test_resolve_swarm_model_rejects_invalid_agystack_models_entries(self):
        for content in (
            "swarm workers: gemini-99-bogus\n",
            "swarm workers:\n",
        ):
            with self.subTest(content=content.strip()):
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
                    f.write(content)
                    bad_file = Path(f.name)
                try:
                    with self.assertRaises(ValueError) as ctx:
                        resolve_swarm_model(runtime_model="inherit", agystack_models_path=bad_file)
                    self.assertIn("Invalid model configuration", str(ctx.exception))
                finally:
                    bad_file.unlink(missing_ok=True)

    def test_resolve_swarm_model_comment_only_agystack_models_falls_back(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            f.write("# empty\n")
            comment_file = Path(f.name)
        try:
            env_clean = {k: v for k, v in os.environ.items() if k not in ("ANTIGRAVITY_MODEL", "ACTIVE_PARENT_MODEL", "GEMINI_MODEL")}
            with patch.dict(os.environ, env_clean, clear=True):
                resolved = resolve_swarm_model(runtime_model="inherit", agystack_models_path=comment_file)
                self.assertEqual(resolved, "gemini-helium")
        finally:
            comment_file.unlink(missing_ok=True)

    def test_resolve_swarm_model_accepts_legacy_cloud_swarm_models_in_config(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            f.write("swarm workers: gemini-2.5-flash\n")
            cfg_file = Path(f.name)
        try:
            resolved = resolve_swarm_model(runtime_model="inherit", agystack_models_path=cfg_file)
            self.assertEqual(resolved, "gemini-2.5-flash")
        finally:
            cfg_file.unlink(missing_ok=True)

    def test_cloud_dispatch_main_exits_cleanly_on_invalid_agystack_models(self):
        import cloud_dispatch

        with tempfile.TemporaryDirectory() as tmp_dir:
            ws = Path(tmp_dir)
            bad_cfg = ws / "agystack-models.md"
            bad_cfg.write_text("swarm workers: gemini-99-bogus\n", encoding="utf-8")
            stderr_buf = io.StringIO()
            old_cwd = Path.cwd()
            try:
                os.chdir(ws)
                with patch.dict(
                    os.environ,
                    {
                        "HOME": str(ws),
                        "USERPROFILE": str(ws),
                        "APPDATA": str(ws / ".config"),
                        "HOMEDRIVE": "",
                        "HOMEPATH": "",
                    },
                    clear=False,
                ), patch(
                    "sys.argv", ["cloud_dispatch.py", "--dry-run"]
                ), patch("sys.stderr", stderr_buf):
                    with self.assertRaises(SystemExit) as cm:
                        cloud_dispatch.main()
                    self.assertEqual(cm.exception.code, 1)
            finally:
                os.chdir(old_cwd)
            self.assertIn("Error: Invalid model configuration", stderr_buf.getvalue())

    def test_worker_resolve_model_per_task_and_alias(self):
        # 1. Per-task override in task_item takes highest precedence
        task_with_model = {"type": "agent", "model": "gemini-3.1-pro"}
        self.assertEqual(
            resolve_worker_model(raw_model="gemini-2.5-flash", task_item=task_with_model),
            "gemini-3.1-pro",
        )

        # 2. Per-task alias resolution
        task_with_alias = {"type": "agent", "model": "flash_lite"}
        self.assertEqual(
            resolve_worker_model(raw_model="", task_item=task_with_alias),
            "gemini-3.1-flash-lite",
        )

        # 3. Raw model alias resolution
        self.assertEqual(resolve_worker_model(raw_model="pro"), "gemini-3.1-pro")
        self.assertEqual(resolve_worker_model(raw_model="flash"), "gemini-helium")
        self.assertEqual(resolve_worker_model(raw_model="auto"), "gemini-helium")
        self.assertEqual(resolve_worker_model(raw_model="inherit-parent"), "gemini-helium")

        # 4. Custom model slug passthrough
        self.assertEqual(resolve_worker_model(raw_model="gemini-2.5-flash"), "gemini-2.5-flash")

        # 5. Default model from env var
        with patch.dict(os.environ, {"DEFAULT_SWARM_MODEL": "gemini-2.5-flash"}):
            self.assertEqual(resolve_worker_model(raw_model="auto"), "gemini-2.5-flash")
            self.assertEqual(resolve_worker_model(raw_model=""), "gemini-2.5-flash")


class TestSecureSwarmAndManifestStaging(unittest.TestCase):
    def setUp(self):
        self.temp_dir_obj = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self.temp_dir_obj.name)

    def tearDown(self):
        self.temp_dir_obj.cleanup()

    def test_manifest_staging_avoids_large_task_manifest_env(self):
        # 1. Test stage_manifest uploads to gs://<bucket>/swarms/<session_id>/manifest.json
        large_tasks = [{"task_id": i, "brief": f"Task number {i} with substantial description " * 20} for i in range(50)]
        manifest_serialized = json.dumps(large_tasks)
        self.assertGreater(len(manifest_serialized), 32 * 1024)

        with patch.dict(os.environ, {"STORAGE_MESSENGER_LOCAL_DIR": str(self.temp_dir)}):
            staged_uri = stage_manifest(
                manifest_data=large_tasks,
                bucket_name="my-manifest-bucket",
                session_id="session-test-42",
            )
            self.assertEqual(staged_uri, "gs://my-manifest-bucket/swarms/session-test-42/manifest.json")
            staged_file = self.temp_dir / "my-manifest-bucket" / "swarms" / "session-test-42" / "manifest.json"
            self.assertTrue(staged_file.is_file())
            loaded = json.loads(staged_file.read_text(encoding="utf-8"))
            self.assertEqual(len(loaded), 50)
            self.assertEqual(loaded[0]["task_id"], 0)

        # 2. Test CLI dispatcher sets MANIFEST_URI and omits TASK_MANIFEST when bucket is provided
        manifest_path = self.temp_dir / "manifest.json"
        manifest_path.write_text(manifest_serialized, encoding="utf-8")

        dispatch_script = Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts" / "cloud_dispatch.py"
        cmd = [
            sys.executable,
            str(dispatch_script),
            "--dry-run",
            "--runtime", "cloud-run",
            "--manifest", str(manifest_path),
            "--gcs-bucket", "my-manifest-bucket",
            "--session-id", "session-test-42",
            "--repo", "https://github.com/test/repo.git",
            "--vertex",
            "--project", "test-project",
        ]
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            cwd=str(self.temp_dir),
            env=dict(os.environ, GH_TOKEN="test_tok"),
        )
        payload = json.loads(res.stdout)
        env_vars = payload["env_vars"]

        self.assertIn("MANIFEST_URI", env_vars)
        self.assertEqual(env_vars["MANIFEST_URI"], "gs://my-manifest-bucket/swarms/session-test-42/manifest.json")
        self.assertNotIn("TASK_MANIFEST", env_vars)

        # 3. Test that when no GCS bucket is provided, it falls back to TASK_MANIFEST
        cmd_no_bkt = [
            sys.executable,
            str(dispatch_script),
            "--dry-run",
            "--runtime", "cloud-run",
            "--manifest", str(manifest_path),
            "--gcs-bucket", "",
            "--repo", "https://github.com/test/repo.git",
            "--vertex",
            "--project", "test-project",
        ]
        res_no_bkt = subprocess.run(
            cmd_no_bkt,
            capture_output=True,
            text=True,
            check=True,
            cwd=str(self.temp_dir),
            env=dict(os.environ, GH_TOKEN="test_tok"),
        )
        payload_no_bkt = json.loads(res_no_bkt.stdout)
        env_vars_no_bkt = payload_no_bkt["env_vars"]

        self.assertIn("TASK_MANIFEST", env_vars_no_bkt)
        self.assertNotIn("MANIFEST_URI", env_vars_no_bkt)

    def test_worker_loads_tasks_from_manifest_uri(self):
        tasks = [
            {"brief": "Implement secure storage staging", "candidate_files": ["dispatch.py"]},
            {"command": "pytest -q tests/test_secure.py"},
        ]
        bkt = "test-worker-bucket"
        sess = "swarm-worker-1"
        target_file = self.temp_dir / bkt / "swarms" / sess / "manifest.json"
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_text(json.dumps(tasks), encoding="utf-8")

        manifest_uri = f"gs://{bkt}/swarms/{sess}/manifest.json"

        with patch.dict(os.environ, {
            "STORAGE_MESSENGER_LOCAL_DIR": str(self.temp_dir),
            "MANIFEST_URI": manifest_uri,
        }, clear=False):
            os.environ.pop("TASK_MANIFEST", None)
            os.environ.pop("TASK_BRIEF", None)

            # Worker loads task index 0
            item0, brief0 = parse_task_manifest(task_index=0)
            self.assertEqual(brief0, "Implement secure storage staging")
            self.assertEqual(item0["candidate_files"], ["dispatch.py"])

            # Worker loads task index 1
            item1, brief1 = parse_task_manifest(task_index=1)
            self.assertEqual(brief1, "pytest -q tests/test_secure.py")

            # Out of bounds index
            with self.assertRaises(IndexError):
                parse_task_manifest(task_index=2)

        # Test download_manifest directly
        with patch.dict(os.environ, {"STORAGE_MESSENGER_LOCAL_DIR": str(self.temp_dir)}):
            content = download_manifest(manifest_uri)
            self.assertEqual(json.loads(content), tasks)

    def test_git_clone_scrubs_tokens_from_remote_origin_url(self):
        # 1. Test clean_repo_url helper directly
        token_url = "https://x-access-token:ghp_999SECRETTOKEN999@github.com/my-org/my-repo.git"
        cleaned = clean_repo_url(token_url)
        self.assertEqual(cleaned, "https://github.com/my-org/my-repo.git")
        self.assertNotIn("ghp_999SECRETTOKEN999", cleaned)
        self.assertNotIn("x-access-token", cleaned)

        # 2. Test clone_and_checkout_task on an actual git repo
        source_repo_dir = self.temp_dir / "source-repo"
        source_repo_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init"], cwd=source_repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=source_repo_dir, check=True)
        subprocess.run(["git", "config", "user.email", "user@test.org"], cwd=source_repo_dir, check=True)
        (source_repo_dir / "README.md").write_text("# Test Repo", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=source_repo_dir, check=True)
        subprocess.run(["git", "commit", "-m", "initial commit"], cwd=source_repo_dir, check=True)

        worker_dest = self.temp_dir / "cloned-worker-repo"
        fake_token = "ghp_VERYSECRETTOKEN123456789"
        with patch("cloud_worker.subprocess.run", wraps=subprocess.run) as mock_subproc:
            clone_and_checkout_task(
                repo_url=str(source_repo_dir),
                gh_token=fake_token,
                branch_name="worker-7",
                repo_dir=worker_dest,
            )
            clone_calls = [call[0][0] for call in mock_subproc.call_args_list if "clone" in call[0][0]]
            self.assertTrue(len(clone_calls) > 0)
            for cmd in clone_calls:
                for arg in cmd:
                    self.assertNotIn(fake_token, arg)

        # Inspect .git/config in cloned repo
        git_config_path = worker_dest / ".git" / "config"
        self.assertTrue(git_config_path.is_file())
        config_text = git_config_path.read_text(encoding="utf-8")
        self.assertNotIn(fake_token, config_text)
        self.assertNotIn("x-access-token", config_text)

        # Verify remote.origin.url matches clean URL
        res = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            cwd=worker_dest,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(res.stdout.strip(), str(source_repo_dir))

        # Verify checkout branch
        branch_res = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=worker_dest,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(branch_res.stdout.strip(), "worker-7")

    def test_zero_push_architecture_omits_git_push(self):
        self.assertFalse(hasattr(cloud_worker, "push_candidate_branch"))

    def test_build_gcloud_command_supports_set_secrets_and_vertex_mode(self):
        # 1. Supports --set-secrets with dict mapping
        cmd = build_gcloud_command(
            job_name="test-worker-job",
            tasks_count=5,
            parallelism=5,
            region="us-central1",
            project="test-proj",
            env_vars={"REPO_URL": "https://github.com/test/repo.git"},
            secrets_mapping={
                "GEMINI_API_KEY": "gemini-key:latest",
                "SLACK_WEBHOOK": "slack-secret:1",
            },
        )
        self.assertFalse(any(arg.startswith("--set-secrets=") for arg in cmd))
        self.assertFalse(any(arg.startswith("--parallelism=") for arg in cmd))
        self.assertFalse(any(arg.startswith("--max-retries=") for arg in cmd))

        # 2. Supports set_secrets argument without passing to execute
        cmd_str = build_gcloud_command(
            job_name="test-worker-job",
            tasks_count=1,
            parallelism=1,
            region="us-central1",
            project="test-proj",
            env_vars={},
            set_secrets="GEMINI_API_KEY=my-secret:latest",
        )
        self.assertNotIn("--set-secrets", " ".join(cmd_str))

        # 3. Omits GEMINI_API_KEY in Vertex AI mode via auth_mode="vertex"
        cmd_vertex = build_gcloud_command(
            job_name="test-worker-job",
            tasks_count=1,
            parallelism=1,
            region="us-central1",
            project="test-proj",
            env_vars={
                "GEMINI_API_KEY": "AIzaSySuperSecretKey",
                "REPO_URL": "https://github.com/test/repo.git",
            },
            auth_mode="vertex",
        )
        cmd_vertex_str = " ".join(cmd_vertex)
        self.assertNotIn("AIzaSySuperSecretKey", cmd_vertex_str)
        self.assertNotIn("GEMINI_API_KEY", cmd_vertex_str)

        # 4. Omits GEMINI_API_KEY when USE_VERTEX_AI is in env_vars
        cmd_vertex_env = build_gcloud_command(
            job_name="test-worker-job",
            tasks_count=1,
            parallelism=1,
            region="us-central1",
            project="test-proj",
            env_vars={
                "GEMINI_API_KEY": "AIzaSySuperSecretKey",
                "USE_VERTEX_AI": "1",
            },
        )
        self.assertNotIn("AIzaSySuperSecretKey", " ".join(cmd_vertex_env))

        # 5. Preserves GEMINI_API_KEY in non-Vertex mode
        cmd_studio = build_gcloud_command(
            job_name="test-worker-job",
            tasks_count=1,
            parallelism=1,
            region="us-central1",
            project="test-proj",
            env_vars={
                "GEMINI_API_KEY": "AIzaSySuperSecretKey",
                "REPO_URL": "https://github.com/test/repo.git",
            },
            auth_mode="api_key",
        )
        self.assertIn("GEMINI_API_KEY=AIzaSySuperSecretKey", " ".join(cmd_studio))

    def test_build_gcloud_command_secrets_mapping_strips_env_vars(self):
        # Test that when secrets_mapping={"GH_TOKEN": "gh-token:latest", "GEMINI_API_KEY": "gemini-key:latest"} is passed,
        # GH_TOKEN and GEMINI_API_KEY are in --set-secrets and completely absent from --update-env-vars.
        cmd = build_gcloud_command(
            job_name="test-worker-job",
            tasks_count=2,
            parallelism=2,
            region="us-central1",
            project="test-proj",
            env_vars={
                "REPO_URL": "https://github.com/test/repo.git",
                "GH_TOKEN": "ghp_secret_token_123",
                "GEMINI_API_KEY": "AIzaSySecretGeminiKey456",
                "APP_ENV": "production",
            },
            secrets_mapping={
                "GH_TOKEN": "gh-token:latest",
                "GEMINI_API_KEY": "gemini-key:latest",
            },
        )
        self.assertFalse(any(arg.startswith("--set-secrets=") for arg in cmd))

        update_env_arg = next((arg for arg in cmd if arg.startswith("--update-env-vars=")), "")
        self.assertIn("APP_ENV=production", update_env_arg)
        self.assertIn("REPO_URL=https://github.com/test/repo.git", update_env_arg)
        self.assertNotIn("GH_TOKEN", update_env_arg)
        self.assertNotIn("ghp_secret_token_123", update_env_arg)
        self.assertNotIn("GEMINI_API_KEY", update_env_arg)
        self.assertNotIn("AIzaSySecretGeminiKey456", update_env_arg)

    def test_build_gcloud_command_set_secrets_string_strips_env_vars(self):
        # Test that when set_secrets="GH_TOKEN=gh-token:latest" is passed,
        # GH_TOKEN is in --set-secrets and absent from --update-env-vars.
        cmd = build_gcloud_command(
            job_name="test-worker-job",
            tasks_count=1,
            parallelism=1,
            region="us-central1",
            project="test-proj",
            env_vars={
                "REPO_URL": "https://github.com/test/repo.git",
                "GH_TOKEN": "ghp_secret_token_123",
                "OTHER_VAR": "val",
            },
            set_secrets="GH_TOKEN=gh-token:latest",
        )
        self.assertFalse(any(arg.startswith("--set-secrets=") for arg in cmd))

        update_env_arg = next((arg for arg in cmd if arg.startswith("--update-env-vars=")), "")
        self.assertIn("OTHER_VAR=val", update_env_arg)
        self.assertNotIn("GH_TOKEN", update_env_arg)
        self.assertNotIn("ghp_secret_token_123", update_env_arg)

    def test_build_gcloud_command_vertex_mode_completely_absent_from_update_env_vars(self):
        # Test that in Vertex AI mode, GEMINI_API_KEY is completely absent from --update-env-vars.
        cmd = build_gcloud_command(
            job_name="test-worker-job",
            tasks_count=1,
            parallelism=1,
            region="us-central1",
            project="test-proj",
            env_vars={
                "REPO_URL": "https://github.com/test/repo.git",
                "GEMINI_API_KEY": "AIzaSySuperSecretKey",
                "EXTRA_VAR": "extra",
            },
            auth_mode="vertex",
        )
        update_env_arg = next((arg for arg in cmd if arg.startswith("--update-env-vars=")), "")
        self.assertIn("EXTRA_VAR=extra", update_env_arg)
        self.assertNotIn("GEMINI_API_KEY", update_env_arg)
        self.assertNotIn("AIzaSySuperSecretKey", update_env_arg)

        # Also verify when USE_VERTEX_AI=1 in env_vars
        cmd_env = build_gcloud_command(
            job_name="test-worker-job",
            tasks_count=1,
            parallelism=1,
            region="us-central1",
            project="test-proj",
            env_vars={
                "GEMINI_API_KEY": "AIzaSySuperSecretKey",
                "USE_VERTEX_AI": "1",
            },
        )
        update_env_env = next((arg for arg in cmd_env if arg.startswith("--update-env-vars=")), "")
        self.assertNotIn("GEMINI_API_KEY", update_env_env)
        self.assertNotIn("AIzaSySuperSecretKey", update_env_env)

    def test_cli_dispatch_omits_secrets_from_env_vars_when_using_set_secrets_or_runtime_config(self):
        dispatch_script = Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts" / "cloud_dispatch.py"
        manifest_path = self.temp_dir / "manifest_empty.json"
        manifest_path.write_text("[]", encoding="utf-8")

        # 1. CLI flag --set-secrets removes GH_TOKEN and GEMINI_API_KEY from env_vars and update-env-vars
        cmd = [
            sys.executable,
            str(dispatch_script),
            "--dry-run",
            "--runtime", "cloud-run",
            "--manifest", str(manifest_path),
            "--repo", "https://github.com/test/repo.git",
            "--set-secrets", "GH_TOKEN=gh-token:latest,GEMINI_API_KEY=gemini-key:latest",
            "--project", "test-project",
        ]
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            cwd=str(self.temp_dir),
            env=dict(os.environ, GH_TOKEN="secret_gh_tok", GEMINI_API_KEY="secret_gem_key"),
        )
        payload = json.loads(res.stdout)
        env_vars = payload["env_vars"]
        self.assertNotIn("GH_TOKEN", env_vars)
        self.assertNotIn("GEMINI_API_KEY", env_vars)
        gcloud_cmd = payload["gcloud_command"]
        self.assertNotIn("--set-secrets=", gcloud_cmd)
        self.assertNotIn("--parallelism=", gcloud_cmd)
        self.assertNotIn("--max-retries=", gcloud_cmd)
        self.assertNotIn("secret_gh_tok", gcloud_cmd)
        self.assertNotIn("secret_gem_key", gcloud_cmd)
        for part in gcloud_cmd.split():
            if part.startswith("--update-env-vars="):
                self.assertNotIn("GH_TOKEN", part)
                self.assertNotIn("GEMINI_API_KEY", part)

        # 2. runtime_cfg default secrets in agystack-runtime.json
        cfg_file = self.temp_dir / "agystack-runtime.json"
        cfg_file.write_text(json.dumps({
            "secrets": {
                "GH_TOKEN": "gh-token:latest",
                "GEMINI_API_KEY": "gemini-key:latest",
            }
        }), encoding="utf-8")
        cmd_cfg = [
            sys.executable,
            str(dispatch_script),
            "--dry-run",
            "--runtime", "cloud-run",
            "--manifest", str(manifest_path),
            "--repo", "https://github.com/test/repo.git",
            "--project", "test-project",
        ]
        res_cfg = subprocess.run(
            cmd_cfg,
            capture_output=True,
            text=True,
            check=True,
            cwd=str(self.temp_dir),
            env=dict(os.environ, GH_TOKEN="secret_gh_tok", GEMINI_API_KEY="secret_gem_key"),
        )
        payload_cfg = json.loads(res_cfg.stdout)
        self.assertNotIn("GH_TOKEN", payload_cfg["env_vars"])
        self.assertNotIn("GEMINI_API_KEY", payload_cfg["env_vars"])
        gcloud_cmd_cfg = payload_cfg["gcloud_command"]
        self.assertNotIn("--set-secrets=", gcloud_cmd_cfg)
        self.assertNotIn("--parallelism=", gcloud_cmd_cfg)
        self.assertNotIn("--max-retries=", gcloud_cmd_cfg)

    @patch("cloud_worker.run_command")
    def test_clone_and_checkout_task_passes_base_branch(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        clone_and_checkout_task(
            repo_url="https://github.com/test-org/test-repo.git",
            gh_token="test-token",
            branch_name="worker-1",
            repo_dir=Path("/tmp/fake-dir"),
            base_branch="feature/custom-base",
        )
        clone_calls = [call[0][0] for call in mock_run.call_args_list if len(call[0][0]) > 1 and "clone" in call[0][0]]
        self.assertTrue(len(clone_calls) > 0)
        clone_cmd = clone_calls[0]
        self.assertIn("--branch", clone_cmd)
        branch_idx = clone_cmd.index("--branch")
        self.assertEqual(clone_cmd[branch_idx + 1], "feature/custom-base")

    def test_clone_from_source_bundle_requires_exact_ref_match(self):
        src_wip = self.temp_dir / "src_wip"
        src_wip.mkdir()
        subprocess.run(["git", "init", "-b", "main-wip", str(src_wip)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(src_wip), "config", "user.name", "Test User"], check=True)
        subprocess.run(["git", "-C", str(src_wip), "config", "user.email", "test@example.test"], check=True)
        (src_wip / "app.py").write_text("print('wip')\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(src_wip), "add", "app.py"], check=True)
        subprocess.run(["git", "-C", str(src_wip), "commit", "-m", "wip init"], check=True, capture_output=True)

        wip_bundle = self.temp_dir / "wip.bundle"
        subprocess.run(
            ["git", "-C", str(src_wip), "bundle", "create", str(wip_bundle), "HEAD", "main-wip"],
            check=True,
            capture_output=True,
        )
        wip_bytes = wip_bundle.read_bytes()

        dest_wip = self.temp_dir / "dest_wip"
        with patch("cloud_worker._download_gcs_bytes", return_value=wip_bytes), patch(
            "cloud_worker.run_command", wraps=cloud_worker.run_command
        ) as spy_run:
            cloud_worker.clone_from_source_bundle(
                source_bundle_uri="gs://test-bucket/wip.bundle",
                branch_name="worker-wip",
                repo_dir=dest_wip,
                base_branch="main",
            )

        clone_cmds = [
            call.args[0]
            for call in spy_run.call_args_list
            if len(call.args[0]) > 1 and call.args[0][0] == "git" and call.args[0][1] == "clone"
        ]
        self.assertEqual(len(clone_cmds), 1)
        self.assertNotIn("--branch", clone_cmds[0])
        self.assertTrue((dest_wip / "app.py").is_file())

        src_main = self.temp_dir / "src_main"
        src_main.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(src_main)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(src_main), "config", "user.name", "Test User"], check=True)
        subprocess.run(["git", "-C", str(src_main), "config", "user.email", "test@example.test"], check=True)
        (src_main / "main.py").write_text("print('main')\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(src_main), "add", "main.py"], check=True)
        subprocess.run(["git", "-C", str(src_main), "commit", "-m", "main init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(src_main), "checkout", "-b", "main-wip"], check=True, capture_output=True)
        (src_main / "wip.py").write_text("print('wip')\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(src_main), "add", "wip.py"], check=True)
        subprocess.run(["git", "-C", str(src_main), "commit", "-m", "wip branch"], check=True, capture_output=True)

        exact_bundle = self.temp_dir / "exact.bundle"
        subprocess.run(
            ["git", "-C", str(src_main), "bundle", "create", str(exact_bundle), "HEAD", "main", "main-wip"],
            check=True,
            capture_output=True,
        )
        dest_main = self.temp_dir / "dest_main"
        with patch("cloud_worker._download_gcs_bytes", return_value=exact_bundle.read_bytes()), patch(
            "cloud_worker.run_command", wraps=cloud_worker.run_command
        ) as spy_run_exact:
            cloud_worker.clone_from_source_bundle(
                source_bundle_uri="gs://test-bucket/exact.bundle",
                branch_name="worker-main",
                repo_dir=dest_main,
                base_branch="main",
            )
        exact_clone_cmds = [
            call.args[0]
            for call in spy_run_exact.call_args_list
            if len(call.args[0]) > 1 and call.args[0][0] == "git" and call.args[0][1] == "clone"
        ]
        self.assertEqual(len(exact_clone_cmds), 1)
        self.assertIn("--branch", exact_clone_cmds[0])
        self.assertEqual(exact_clone_cmds[0][exact_clone_cmds[0].index("--branch") + 1], "main")

    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_run_preflight_with_base_branch_probe_and_missing_rejection(self, mock_subproc, mock_urlopen):
        mock_res = MagicMock()
        mock_res.returncode = 0
        mock_res.stdout = ""
        mock_subproc.return_value = mock_res

        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.read.return_value = b'{"candidates": []}'
        mock_resp.headers = {}
        mock_urlopen.return_value = mock_resp

        with self.assertRaises(RuntimeError) as ctx:
            run_preflight(
                repo_url="https://github.com/test/repo.git",
                gh_token="gh-token",
                use_vertex=False,
                gemini_api_key="AIzaTestKey",
                project="test-proj",
                region="us-central1",
                model="gemini-3.8-flash",
                dry_run=True,
                base_branch="non-existent-branch",
            )
        self.assertIn("Base branch 'non-existent-branch' not found on remote origin", str(ctx.exception))

        call_args = mock_subproc.call_args[0][0]
        self.assertEqual(call_args[0:2], ["git", "-c"])
        self.assertIn("ls-remote", call_args)
        self.assertIn("--heads", call_args)
        self.assertEqual(call_args[-1], "non-existent-branch")

        mock_res.stdout = "abc1234567890abcdef\trefs/heads/valid-branch\n"
        run_preflight(
            repo_url="https://github.com/test/repo.git",
            gh_token="gh-token",
            use_vertex=False,
            gemini_api_key="AIzaTestKey",
            project="test-proj",
            region="us-central1",
            model="gemini-3.8-flash",
            dry_run=True,
            base_branch="valid-branch",
        )

    def test_manifest_and_session_branch_resolution(self):
        with patch.dict(os.environ, {"SWARM_SESSION_ID": "session-xyz-123"}):
            branch = resolve_worker_branch(task_item={}, task_index=3)
            self.assertEqual(branch, "agystack/session-xyz-123/worker-3")

        with patch.dict(os.environ, {"SWARM_SESSION_ID": "session-xyz-123"}):
            branch_override = resolve_worker_branch(task_item={"branch": "custom-override-branch"}, task_index=3)
            self.assertEqual(branch_override, "custom-override-branch")

        with patch.dict(os.environ, {}, clear=True):
            branch_fallback = resolve_worker_branch(task_item={}, task_index=2)
            self.assertEqual(branch_fallback, "worker-2")


class TestDispatcherPartialFailureGating(unittest.TestCase):
    def test_partial_failure_output_gating_warning_and_suppression(self):
        from cloud_dispatch import print_candidate_patches_table
        harvested = [
            {"task_index": 0, "status": "PASS", "score": 95.0, "score_delta": 5.0, "patch_file": ".slices/s1/w0.diff"},
            {"task_index": 1, "status": "ISSUES", "score": 40.0, "score_delta": -5.0, "patch_file": None},
        ]
        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            print_candidate_patches_table(harvested, exec_succeeded=False, failed_count=1, allow_partial=False)
            out = mock_out.getvalue()
            self.assertIn("[WARNING: SWARM EXECUTION EXPERIENCED PARTIAL FAILURES: 1 TASKS FAILED]", out)
            self.assertIn("Quarantined Candidate #1", out)
            self.assertNotIn("* Winning Candidate #1", out)

    def test_partial_failure_output_gating_bypassed_with_flag(self):
        from cloud_dispatch import print_candidate_patches_table
        harvested = [
            {"task_index": 0, "status": "PASS", "score": 95.0, "score_delta": 5.0, "patch_file": ".slices/s1/w0.diff"},
        ]
        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            print_candidate_patches_table(harvested, exec_succeeded=False, failed_count=1, allow_partial=True)
            out = mock_out.getvalue()
            self.assertIn("* Winning Candidate #1", out)


class TestStagnancyTrackerAndHooks(unittest.TestCase):
    def test_stagnancy_tracker_identical_calls_trigger_alarm(self):
        tracker = StagnancyTracker()
        rec1 = ToolInvocationRecord.create("view_file", {"path": "main.py"})
        rec2 = ToolInvocationRecord.create("view_file", {"path": "main.py"})
        rec3 = ToolInvocationRecord.create("view_file", {"path": "main.py"})

        stagnant1, count1, warn1 = tracker.record_start(rec1)
        self.assertFalse(stagnant1)
        self.assertEqual(count1, 1)
        self.assertEqual(warn1, "")

        stagnant2, count2, warn2 = tracker.record_start(rec2)
        self.assertFalse(stagnant2)
        self.assertEqual(count2, 2)
        self.assertEqual(warn2, "")

        stagnant3, count3, warn3 = tracker.record_start(rec3)
        self.assertTrue(stagnant3)
        self.assertEqual(count3, 3)
        self.assertIn("Warning", warn3)
        self.assertIn("view_file", warn3)
        self.assertIn("3 consecutive times", warn3)

    def test_stagnancy_tracker_reset_on_arg_or_tool_change(self):
        tracker = StagnancyTracker()
        rec1 = ToolInvocationRecord.create("view_file", {"path": "main.py"})
        rec2 = ToolInvocationRecord.create("view_file", {"path": "main.py"})
        tracker.record_start(rec1)
        tracker.record_start(rec2)

        rec_diff_args = ToolInvocationRecord.create("view_file", {"path": "other.py"})
        stagnant, count, _ = tracker.record_start(rec_diff_args)
        self.assertFalse(stagnant)
        self.assertEqual(count, 1)

        rec_diff_tool = ToolInvocationRecord.create("run_command", {"command": "pytest"})
        stagnant_tool, count_tool, _ = tracker.record_start(rec_diff_tool)
        self.assertFalse(stagnant_tool)
        self.assertEqual(count_tool, 1)

    def test_stagnancy_tracker_record_start_never_cancels_or_raises(self):
        tracker = StagnancyTracker()
        stagnant, count, warn = tracker.record_start(None)
        self.assertFalse(stagnant)
        self.assertEqual(count, 1)

        rec = ToolInvocationRecord.create("view_file", {"path": "main.py"})
        for i in range(1, 15):
            stagnant, count, _ = tracker.record_start(rec)
            self.assertEqual(count, i)
            if i >= 3:
                self.assertTrue(stagnant)

    def test_create_agent_hooks_abort_on_steer_instruction(self):
        class FakeHookResult:
            def __init__(self, allow=True, error_message="", custom_context=""):
                self.allow = allow
                self.error_message = error_message
                self.custom_context = custom_context

        class FakeHooks:
            def pre_tool_call_decide(self, fn):
                return fn

            def post_tool_call(self, fn):
                return fn

        fake_hooks = FakeHooks()
        fake_types = MagicMock()
        fake_types.HookResult = FakeHookResult

        mock_messenger = MagicMock()
        mock_messenger.check_steer_instructions.return_value = ["ABORT immediately requested by orchestrator"]

        tracker = StagnancyTracker()
        hooks_list = create_agent_hooks(
            messenger=mock_messenger,
            task_index=2,
            tracker=tracker,
            hooks_module=fake_hooks,
            types_module=fake_types,
        )
        self.assertEqual(len(hooks_list), 2)
        pre_hook, _ = hooks_list

        tool_call = MagicMock()
        tool_call.name = "run_command"
        tool_call.args = {"command": "rm -rf /tmp/test"}

        import asyncio

        with patch("cloud_worker.emit_milestone") as mock_milestone:
            res = asyncio.run(pre_hook(tool_call))
            self.assertFalse(res.allow)
            self.assertIn("Execution aborted by orchestrator", res.error_message)
            mock_milestone.assert_any_call(2, "ABORT_REQUESTED", "ABORT immediately requested by orchestrator")

    def test_create_agent_hooks_allows_tool_and_emits_milestones(self):
        class FakeHookResult:
            def __init__(self, allow=True, error_message="", custom_context=""):
                self.allow = allow
                self.error_message = error_message
                self.custom_context = custom_context

        class FakeHooks:
            def pre_tool_call_decide(self, fn):
                return fn

            def post_tool_call(self, fn):
                return fn

        fake_hooks = FakeHooks()
        fake_types = MagicMock()
        fake_types.HookResult = FakeHookResult

        tracker = StagnancyTracker()
        hooks_list = create_agent_hooks(
            messenger=None,
            task_index=1,
            tracker=tracker,
            hooks_module=fake_hooks,
            types_module=fake_types,
        )
        pre_hook, post_hook = hooks_list

        tool_call = MagicMock()
        tool_call.name = "grep_search"
        tool_call.args = {"query": "TODO"}

        import asyncio

        with patch("cloud_worker.emit_milestone") as mock_milestone:
            res = asyncio.run(pre_hook(tool_call))
            self.assertTrue(res.allow)
            mock_milestone.assert_any_call(1, "TOOL_START", "grep_search: query='TODO'")

            data = MagicMock()
            data.name = "grep_search"
            data.args = {"query": "TODO"}
            data.output = "match found"
            asyncio.run(post_hook(data))
            tool_end_calls = [c for c in mock_milestone.call_args_list if c[0][1] == "TOOL_END"]
            self.assertTrue(len(tool_end_calls) > 0)
            self.assertIn("grep_search in", tool_end_calls[0][0][2])

    def test_create_agent_hooks_emits_tool_error_milestone(self):
        class FakeHooks:
            def pre_tool_call_decide(self, fn):
                return fn

            def post_tool_call(self, fn):
                return fn

            def on_tool_error(self, fn):
                return fn

        fake_hooks = FakeHooks()
        fake_types = MagicMock()

        tracker = StagnancyTracker()
        hooks_list = create_agent_hooks(
            messenger=None,
            task_index=5,
            tracker=tracker,
            hooks_module=fake_hooks,
            types_module=fake_types,
        )
        self.assertEqual(len(hooks_list), 3)
        on_error_hook = hooks_list[2]

        import asyncio

        with patch("cloud_worker.emit_milestone") as mock_milestone:
            err = FileNotFoundError("No such file: foo.md")
            asyncio.run(on_error_hook(err))
            mock_milestone.assert_any_call(5, "TOOL_ERROR", "No such file: foo.md")

    def test_post_tool_call_raw_string_resolves_in_flight(self):
        class FakeHookResult:
            def __init__(self, allow=True, error_message="", custom_context=""):
                self.allow = allow
                self.error_message = error_message
                self.custom_context = custom_context

        class FakeHooks:
            def pre_tool_call_decide(self, fn):
                return fn

            def post_tool_call(self, fn):
                return fn

        fake_hooks = FakeHooks()
        fake_types = MagicMock()
        fake_types.HookResult = FakeHookResult

        tracker = StagnancyTracker()
        hooks_list = create_agent_hooks(
            messenger=None,
            task_index=3,
            tracker=tracker,
            hooks_module=fake_hooks,
            types_module=fake_types,
        )
        pre_hook, post_hook = hooks_list

        tool_call = MagicMock()
        tool_call.name = "read_file"
        tool_call.args = {"path": "config.json"}

        import asyncio

        with patch("cloud_worker.emit_milestone") as mock_milestone:
            res = asyncio.run(pre_hook(tool_call))
            self.assertTrue(res.allow)
            mock_milestone.assert_any_call(3, "TOOL_START", "read_file: path='config.json'")

            raw_output = '{"status": "ok"}'
            asyncio.run(post_hook(raw_output))

            tool_end_calls = [c for c in mock_milestone.call_args_list if c[0][1] == "TOOL_END"]
            self.assertEqual(len(tool_end_calls), 1)
            self.assertIn("read_file in", tool_end_calls[0][0][2])

            self.assertEqual(len(tracker.window), 1)
            rec = tracker.window[0]
            self.assertEqual(rec.tool_name, "read_file")
            self.assertTrue(rec.success)
            self.assertGreaterEqual(rec.duration_s, 0.0)
            self.assertNotEqual(rec.output_hash, "")

    def test_post_tool_call_structured_object(self):
        class FakeHookResult:
            def __init__(self, allow=True, error_message="", custom_context=""):
                self.allow = allow
                self.error_message = error_message
                self.custom_context = custom_context

        class FakeHooks:
            def pre_tool_call_decide(self, fn):
                return fn

            def post_tool_call(self, fn):
                return fn

        fake_hooks = FakeHooks()
        fake_types = MagicMock()
        fake_types.HookResult = FakeHookResult

        tracker = StagnancyTracker()
        hooks_list = create_agent_hooks(
            messenger=None,
            task_index=4,
            tracker=tracker,
            hooks_module=fake_hooks,
            types_module=fake_types,
        )
        pre_hook, post_hook = hooks_list

        tool_call = MagicMock()
        tool_call.name = "list_directory"
        tool_call.args = {"dir": "src"}

        import asyncio

        with patch("cloud_worker.emit_milestone") as mock_milestone:
            asyncio.run(pre_hook(tool_call))

            data = MagicMock()
            data.name = "list_directory"
            data.output = ["a.py", "b.py"]
            data.error = None

            asyncio.run(post_hook(data))

            tool_end_calls = [c for c in mock_milestone.call_args_list if c[0][1] == "TOOL_END"]
            self.assertEqual(len(tool_end_calls), 1)
            self.assertIn("list_directory in", tool_end_calls[0][0][2])

            self.assertEqual(len(tracker.window), 1)
            rec = tracker.window[0]
            self.assertEqual(rec.tool_name, "list_directory")
            self.assertTrue(rec.success)
            self.assertGreaterEqual(rec.duration_s, 0.0)

    def test_on_tool_error_pops_in_flight_and_records_failure(self):
        class FakeHookResult:
            def __init__(self, allow=True, error_message="", custom_context=""):
                self.allow = allow
                self.error_message = error_message
                self.custom_context = custom_context

        class FakeHooks:
            def pre_tool_call_decide(self, fn):
                return fn

            def post_tool_call(self, fn):
                return fn

            def on_tool_error(self, fn):
                return fn

        fake_hooks = FakeHooks()
        fake_types = MagicMock()
        fake_types.HookResult = FakeHookResult

        tracker = StagnancyTracker()
        hooks_list = create_agent_hooks(
            messenger=None,
            task_index=2,
            tracker=tracker,
            hooks_module=fake_hooks,
            types_module=fake_types,
        )
        self.assertEqual(len(hooks_list), 3)
        pre_hook, _, on_error_hook = hooks_list

        tool_call = MagicMock()
        tool_call.name = "failing_tool"
        tool_call.args = {"x": 1}

        import asyncio

        with patch("cloud_worker.emit_milestone") as mock_milestone:
            asyncio.run(pre_hook(tool_call))
            err = RuntimeError("Process terminated with code 1")
            res = asyncio.run(on_error_hook(err))
            self.assertIsNone(res)

            mock_milestone.assert_any_call(
                2, "TOOL_ERROR", "failing_tool: Process terminated with code 1"
            )

            self.assertEqual(len(tracker.window), 1)
            rec = tracker.window[0]
            self.assertEqual(rec.tool_name, "failing_tool")
            self.assertFalse(rec.success)
            self.assertGreaterEqual(rec.duration_s, 0.0)

    def test_pre_tool_call_steer_custom_context_passed_to_hook_result(self):
        class FakeHookResult:
            def __init__(self, allow=True, error_message="", custom_context=""):
                self.allow = allow
                self.error_message = error_message
                self.custom_context = custom_context

        class FakeHooks:
            def pre_tool_call_decide(self, fn):
                return fn

            def post_tool_call(self, fn):
                return fn

        fake_hooks = FakeHooks()
        fake_types = MagicMock()
        fake_types.HookResult = FakeHookResult

        mock_messenger = MagicMock()
        mock_messenger.check_steer_instructions.return_value = ["Focus on fixing parsing logic in parser.py"]

        tracker = StagnancyTracker()
        hooks_list = create_agent_hooks(
            messenger=mock_messenger,
            task_index=0,
            tracker=tracker,
            hooks_module=fake_hooks,
            types_module=fake_types,
        )
        pre_hook, _ = hooks_list

        tool_call = MagicMock()
        tool_call.name = "run_command"
        tool_call.args = {"command": "cargo test"}

        import asyncio

        with patch("cloud_worker.emit_milestone") as mock_milestone:
            res = asyncio.run(pre_hook(tool_call))
            self.assertTrue(res.allow)
            self.assertEqual(res.custom_context, "Focus on fixing parsing logic in parser.py")
            mock_milestone.assert_any_call(
                0, "STEER_APPLIED", "Focus on fixing parsing logic in parser.py"
            )

    def test_command_task_timeout_handling(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            repo_dir = Path(tmp_dir)
            with patch.dict(os.environ, {"COMMAND_TIMEOUT": "1"}):
                status, output = execute_task(
                    task_item={
                        "type": "command",
                        "command": f'"{sys.executable}" -c "import time; print(\'started\', flush=True); time.sleep(2)"',
                    },
                    task_brief="Run long command",
                    repo_dir=repo_dir,
                    model_override="flash",
                    api_key="test-key",
                )
                self.assertEqual(status, "ISSUES")
                self.assertIn("timed out after 1 seconds", output)
                self.assertIn("started", output)


class TestNoVertexMode(unittest.TestCase):
    def setUp(self):
        self.temp_dir_obj = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self.temp_dir_obj.name)

    def tearDown(self):
        self.temp_dir_obj.cleanup()

    def test_build_gcloud_command_keeps_api_key_when_use_vertex_ai_zero_overrides_auth_mode(self):
        cmd = build_gcloud_command(
            job_name="test-worker-job",
            tasks_count=2,
            parallelism=2,
            region="us-central1",
            project="test-proj",
            env_vars={
                "USE_VERTEX_AI": "0",
                "GEMINI_API_KEY": "AIzaKeepMe123",
                "REPO_URL": "https://github.com/test/repo.git",
            },
            auth_mode="vertex",
            use_vertex=False,
        )
        update_env_arg = next(arg for arg in cmd if arg.startswith("--update-env-vars="))
        self.assertIn("USE_VERTEX_AI=0", update_env_arg)
        self.assertIn("GEMINI_API_KEY=AIzaKeepMe123", update_env_arg)

    def test_cli_no_vertex_overrides_vertex_runtime_config(self):
        cfg_file = self.temp_dir / "agystack-runtime.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "runtime": "cloud-run",
                    "project_id": "vertex-proj-123",
                    "region": "us-central1",
                    "auth_mode": "vertex",
                    "vertex": True,
                    "gcs_bucket": "test-bucket",
                    "model": "gemini-4-hydrogen",
                }
            ),
            encoding="utf-8",
        )
        manifest_path = self.temp_dir / "manifest.json"
        manifest_path.write_text(json.dumps([{"type": "command", "command": "echo hi"}]), encoding="utf-8")

        dispatch_script = Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts" / "cloud_dispatch.py"
        res = subprocess.run(
            [
                sys.executable,
                str(dispatch_script),
                "--dry-run",
                "--runtime", "cloud-run",
                "--no-vertex",
                "--manifest",
                str(manifest_path),
                "--repo",
                "https://github.com/test/repo.git",
            ],
            cwd=str(self.temp_dir),
            capture_output=True,
            text=True,
            check=True,
            env=dict(os.environ, GH_TOKEN="test_gh_tok", GEMINI_API_KEY="AIzaNoVertexDryRun"),
        )
        payload = json.loads(res.stdout)
        env_vars = payload["env_vars"]
        self.assertEqual(env_vars.get("USE_VERTEX_AI"), "0")
        self.assertEqual(env_vars.get("GEMINI_API_KEY"), "REDACTED")
        self.assertNotIn("VERTEXAI_PROJECT", env_vars)
        self.assertNotIn("VERTEXAI_LOCATION", env_vars)
        self.assertIn("USE_VERTEX_AI=0", payload["gcloud_command"])
        self.assertIn("GEMINI_API_KEY=REDACTED", payload["gcloud_command"])

    def test_cli_rejects_vertex_and_no_vertex_together(self):
        dispatch_script = Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts" / "cloud_dispatch.py"
        res = subprocess.run(
            [sys.executable, str(dispatch_script), "--vertex", "--no-vertex", "--dry-run"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("--no-vertex", res.stderr)
        self.assertIn("--vertex", res.stderr)

    def test_cli_no_vertex_rejects_partner_and_deepseek_models(self):
        dispatch_script = Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts" / "cloud_dispatch.py"
        for model in ("claude-3-7-sonnet", "fable", "deepseek", "deepseek-v4.1-flash"):
            with self.subTest(model=model):
                res = subprocess.run(
                    [
                        sys.executable,
                        str(dispatch_script),
                        "--no-vertex",
                        "--model",
                        model,
                        "--dry-run",
                        "--runtime",
                        "cloud-run",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("Vertex AI", res.stderr)
                self.assertIn("--no-vertex", res.stderr)

        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="HEAD\n")):
            with self.assertRaises(RuntimeError) as ctx:
                run_preflight(
                    repo_url="https://github.com/test/repo.git",
                    gh_token="gh-token",
                    use_vertex=False,
                    gemini_api_key="AIzaTestKey",
                    project="my-proj",
                    region="us-central1",
                    model="claude-3-7-sonnet",
                    dry_run=False,
                    gcs_bucket="test-bucket",
                    no_vertex=True,
                )
            self.assertIn("Vertex AI", str(ctx.exception))

    def test_cli_no_vertex_rejects_per_task_partner_and_deepseek_models(self):
        dispatch_script = Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts" / "cloud_dispatch.py"
        for task_model in ("claude-3-7-sonnet", "opus-5.5", "fable", "deepseek", "deepseek-v4.1-flash"):
            with self.subTest(task_model=task_model):
                manifest_path = self.temp_dir / f"manifest_{task_model.replace('/', '_')}.json"
                manifest_path.write_text(
                    json.dumps({
                        "tasks": [
                            {"type": "agent", "brief": "ok", "model": "gemini-2.5-flash"},
                            {"type": "agent", "brief": "bad", "model": task_model},
                        ]
                    }),
                    encoding="utf-8",
                )
                res = subprocess.run(
                    [
                        sys.executable,
                        str(dispatch_script),
                        "--no-vertex",
                        "--model",
                        "gemini-2.5-flash",
                        "--manifest",
                        str(manifest_path),
                        "--dry-run",
                        "--runtime",
                        "cloud-run",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    env=dict(os.environ, GH_TOKEN="test_tok", GEMINI_API_KEY="AIzaTestKey"),
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("Task 1", res.stderr)
                self.assertIn(task_model, res.stderr)
                self.assertIn("--no-vertex", res.stderr)

        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="HEAD\n")):
            with self.assertRaises(RuntimeError) as ctx:
                run_preflight(
                    repo_url="https://github.com/test/repo.git",
                    gh_token="gh-token",
                    use_vertex=False,
                    gemini_api_key="AIzaTestKey",
                    project="my-proj",
                    region="us-central1",
                    model="gemini-2.5-flash",
                    dry_run=False,
                    gcs_bucket="test-bucket",
                    no_vertex=True,
                    tasks=[{"type": "agent", "brief": "bad", "model": "claude-3-7-sonnet"}],
                )
            self.assertIn("Task 0", str(ctx.exception))
            self.assertIn("claude-3-7-sonnet", str(ctx.exception))
            self.assertIn("--no-vertex", str(ctx.exception))

    def test_worker_resolve_use_vertex_honors_use_vertex_ai_zero_with_project_env(self):
        env_forced_off = {
            "USE_VERTEX_AI": "0",
            "VERTEXAI_PROJECT": "proj-1",
            "GCP_PROJECT": "proj-2",
        }
        self.assertFalse(resolve_use_vertex("gemini-2.5-flash", env_forced_off))
        self.assertFalse(resolve_use_vertex("gemini-4-hydrogen", {**env_forced_off, "USE_VERTEX_AI": "false"}))
        self.assertFalse(resolve_use_vertex("gemini-4-hydrogen", {**env_forced_off, "USE_VERTEX_AI": "no"}))
        for flag_val in ("0", "false", "no"):
            for vertex_model in (
                "claude-3-7-sonnet@20250219",
                "fable-5-1",
                "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
            ):
                with self.subTest(flag=flag_val, model=vertex_model):
                    with self.assertRaises(ValueError) as ctx:
                        resolve_use_vertex(vertex_model, {**env_forced_off, "USE_VERTEX_AI": flag_val})
                    self.assertIn("USE_VERTEX_AI=0", str(ctx.exception))
                    self.assertIn(vertex_model, str(ctx.exception))
        self.assertTrue(resolve_use_vertex("claude-3-7-sonnet@20250219", {}))
        self.assertTrue(resolve_use_vertex("publishers/deepseek-ai/models/deepseek-v4.1-flash-maas", {}))
        self.assertTrue(resolve_use_vertex("gemini-2.5-flash", {"VERTEXAI_PROJECT": "proj-1"}))

    def test_worker_main_blocks_when_use_vertex_ai_zero_and_task_model_is_vertex_only(self):
        env = {
            "REPO_URL": "https://github.com/test/repo.git",
            "TASK_MANIFEST": json.dumps([{"type": "agent", "brief": "test task", "model": "claude-3-7-sonnet"}]),
            "USE_VERTEX_AI": "0",
            "GEMINI_API_KEY": "AIzaWorkerKey",
            "MODEL_OVERRIDE": "gemini-2.5-flash",
            "CLOUD_RUN_TASK_INDEX": "0",
        }
        with patch.dict(os.environ, env, clear=True), patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            with patch("cloud_worker.clone_and_checkout_task") as mock_clone:
                with self.assertRaises(SystemExit) as ctx:
                    cloud_worker.main()
            self.assertEqual(ctx.exception.code, 1)
            mock_clone.assert_not_called()
            self.assertIn("[STATUS: BLOCKED]", mock_out.getvalue())
            self.assertIn("USE_VERTEX_AI=0", mock_out.getvalue())

    def test_worker_main_passes_use_vertex_false_when_use_vertex_ai_is_zero(self):
        env = {
            "REPO_URL": "https://github.com/test/repo.git",
            "TASK_MANIFEST": json.dumps([{"type": "agent", "brief": "test task"}]),
            "USE_VERTEX_AI": "0",
            "VERTEXAI_PROJECT": "template-proj",
            "GCP_PROJECT": "template-gcp-proj",
            "GEMINI_API_KEY": "AIzaWorkerKey",
            "MODEL_OVERRIDE": "gemini-2.5-flash",
            "CLOUD_RUN_TASK_INDEX": "0",
        }
        with patch.dict(os.environ, env, clear=True):
            with patch("cloud_worker.clone_and_checkout_task"), patch(
                "cloud_worker.execute_task", return_value=("PASS", "ok")
            ) as mock_exec, patch("cloud_worker.run_command", return_value=MagicMock(returncode=0, stdout="")):
                with tempfile.TemporaryDirectory() as tmp_work:
                    with patch("cloud_worker.Path", wraps=Path) as _:
                        with patch("tempfile.gettempdir", return_value=tmp_work):
                            with patch("os.chdir"):
                                cloud_worker.main()
            mock_exec.assert_called_once()
            self.assertFalse(mock_exec.call_args.kwargs["use_vertex"])
            self.assertEqual(mock_exec.call_args.kwargs["api_key"], "AIzaWorkerKey")


class TestPreflightBackoff(unittest.TestCase):
    @patch("cloud_dispatch.time.sleep")
    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_vertex_429_retries_and_succeeds_on_attempt_3(self, mock_subproc, mock_urlopen, mock_sleep):
        def fake_run(cmd, *args, **kwargs):
            m = MagicMock(returncode=0)
            m.stdout = "token-xyz\n" if "print-access-token" in cmd else "HEAD\n"
            return m

        mock_subproc.side_effect = fake_run

        err1 = urllib.error.HTTPError("https://example.com", 429, "Too Many Requests", {}, io.BytesIO(b"rate limit"))
        err2 = urllib.error.HTTPError("https://example.com", 429, "Too Many Requests", {}, io.BytesIO(b"rate limit"))
        ok_resp = MagicMock()
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.read.return_value = b"{}"
        ok_resp.headers = {}
        mock_urlopen.side_effect = [err1, err2, ok_resp]

        run_preflight(
            repo_url="https://github.com/test/repo.git",
            gh_token="gh-token",
            use_vertex=True,
            gemini_api_key="",
            project="my-proj",
            region="us-central1",
            model="gemini-4-hydrogen",
            dry_run=False,
            gcs_bucket="test-bucket",
        )

        self.assertEqual(mock_urlopen.call_count, 3)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [1.0, 2.0])

    @patch("cloud_dispatch.time.sleep")
    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_ai_studio_429_honors_retry_after_capped(self, mock_subproc, mock_urlopen, mock_sleep):
        mock_subproc.return_value = MagicMock(returncode=0, stdout="HEAD\n")

        err1 = urllib.error.HTTPError(
            "https://generativelanguage.googleapis.com",
            429,
            "Too Many Requests",
            {"Retry-After": "3"},
            io.BytesIO(b'{"error": "temporary capacity"}'),
        )
        err2 = urllib.error.HTTPError(
            "https://generativelanguage.googleapis.com",
            503,
            "Unavailable",
            {"Retry-After": "30"},
            io.BytesIO(b'{"error": "backend busy"}'),
        )
        ok_resp = MagicMock()
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.read.return_value = b'{"candidates": []}'
        ok_resp.headers = {}
        mock_urlopen.side_effect = [err1, err2, ok_resp]

        run_preflight(
            repo_url="https://github.com/test/repo.git",
            gh_token="gh-token",
            use_vertex=False,
            gemini_api_key="AIzaPaidKey",
            project="",
            region="us-central1",
            model="gemini-2.5-flash",
            dry_run=False,
            gcs_bucket="test-bucket",
        )

        self.assertEqual(mock_urlopen.call_count, 3)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [3.0, 8.0])

    @patch("cloud_dispatch.time.sleep")
    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_transient_timeout_and_urlerror_retry_then_succeed(self, mock_subproc, mock_urlopen, mock_sleep):
        mock_subproc.return_value = MagicMock(returncode=0, stdout="HEAD\n")

        ok_resp = MagicMock()
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.read.return_value = b'{"candidates": []}'
        ok_resp.headers = {}
        mock_urlopen.side_effect = [
            TimeoutError("read operation timed out"),
            urllib.error.URLError(TimeoutError("connect timed out")),
            ok_resp,
        ]

        run_preflight(
            repo_url="https://github.com/test/repo.git",
            gh_token="gh-token",
            use_vertex=False,
            gemini_api_key="AIzaPaidKey",
            project="",
            region="us-central1",
            model="gemini-2.5-flash",
            dry_run=False,
            gcs_bucket="test-bucket",
        )

        self.assertEqual(mock_urlopen.call_count, 3)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [1.0, 2.0])

    @patch("cloud_dispatch.time.sleep")
    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_exhausts_max_attempts_and_includes_attempt_count(self, mock_subproc, mock_urlopen, mock_sleep):
        def fake_run(cmd, *args, **kwargs):
            m = MagicMock(returncode=0)
            m.stdout = "token-xyz\n" if "print-access-token" in cmd else "HEAD\n"
            return m

        mock_subproc.side_effect = fake_run

        mock_urlopen.side_effect = [
            urllib.error.HTTPError("https://example.com", 429, "Too Many Requests", {}, io.BytesIO(b"busy"))
            for _ in range(4)
        ]

        with self.assertRaises(RuntimeError) as ctx:
            run_preflight(
                repo_url="https://github.com/test/repo.git",
                gh_token="gh-token",
                use_vertex=True,
                gemini_api_key="",
                project="my-proj",
                region="us-central1",
                model="gemini-4-hydrogen",
                dry_run=False,
                gcs_bucket="test-bucket",
            )
        self.assertEqual(mock_urlopen.call_count, 4)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [1.0, 2.0, 4.0])
        self.assertIn("4 attempt(s)", str(ctx.exception))
        self.assertIn("HTTP 429", str(ctx.exception))

        mock_urlopen.reset_mock()
        mock_sleep.reset_mock()
        mock_urlopen.side_effect = [TimeoutError("timed out") for _ in range(4)]

        with self.assertRaises(RuntimeError) as ctx_timeout:
            run_preflight(
                repo_url="https://github.com/test/repo.git",
                gh_token="gh-token",
                use_vertex=False,
                gemini_api_key="AIzaPaidKey",
                project="",
                region="us-central1",
                model="gemini-2.5-flash",
                dry_run=False,
                gcs_bucket="test-bucket",
            )
        self.assertEqual(mock_urlopen.call_count, 4)
        self.assertEqual(mock_sleep.call_count, 3)
        self.assertIn("4 attempt(s)", str(ctx_timeout.exception))

    @patch("cloud_dispatch.time.sleep")
    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_ai_studio_free_tier_429_fails_fast_without_retry(self, mock_subproc, mock_urlopen, mock_sleep):
        mock_subproc.return_value = MagicMock(returncode=0, stdout="HEAD\n")

        for err_msg in (
            "Quota exceeded for free_tier_requests",
            "Quota exceeded: 5 rpm",
            "Quota exceeded: 5 requests per minute",
            "generativelanguage.googleapis.com/generate_content_free_tier_requests",
            "freetier limit reached",
        ):
            with self.subTest(err_msg=err_msg):
                mock_urlopen.reset_mock()
                mock_sleep.reset_mock()
                mock_urlopen.side_effect = urllib.error.HTTPError(
                    "https://generativelanguage.googleapis.com",
                    429,
                    "Too Many Requests",
                    {},
                    io.BytesIO(json.dumps({"error": err_msg}).encode("utf-8")),
                )

                with self.assertRaises(RuntimeError) as ctx:
                    run_preflight(
                        repo_url="https://github.com/test/repo.git",
                        gh_token="gh-token",
                        use_vertex=False,
                        gemini_api_key="AIzaFreeKey",
                        project="",
                        region="us-central1",
                        model="gemini-2.5-flash",
                        dry_run=False,
                        gcs_bucket="test-bucket",
                    )
                self.assertEqual(mock_urlopen.call_count, 1)
                mock_sleep.assert_not_called()
                self.assertIn("HTTP 429", str(ctx.exception))

    @patch("cloud_dispatch.time.sleep")
    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_ai_studio_higher_rpm_429_retries_and_succeeds(self, mock_subproc, mock_urlopen, mock_sleep):
        mock_subproc.return_value = MagicMock(returncode=0, stdout="HEAD\n")

        for err_msg in (
            "Rate limit 15 rpm exceeded",
            "Rate limit 25 requests per minute exceeded",
            "Quota exceeded: 125 requests per minute",
            "Rate limit 15rpm exceeded",
            "Rate limit 2.5 rpm exceeded",
        ):
            with self.subTest(err_msg=err_msg):
                mock_urlopen.reset_mock()
                mock_sleep.reset_mock()
                err1 = urllib.error.HTTPError(
                    "https://generativelanguage.googleapis.com",
                    429,
                    "Too Many Requests",
                    {},
                    io.BytesIO(json.dumps({"error": err_msg}).encode("utf-8")),
                )
                err2 = urllib.error.HTTPError(
                    "https://generativelanguage.googleapis.com",
                    429,
                    "Too Many Requests",
                    {},
                    io.BytesIO(json.dumps({"error": err_msg}).encode("utf-8")),
                )
                ok_resp = MagicMock()
                ok_resp.__enter__.return_value = ok_resp
                ok_resp.read.return_value = b'{"candidates": []}'
                ok_resp.headers = {}
                mock_urlopen.side_effect = [err1, err2, ok_resp]

                run_preflight(
                    repo_url="https://github.com/test/repo.git",
                    gh_token="gh-token",
                    use_vertex=False,
                    gemini_api_key="AIzaPaidKey",
                    project="",
                    region="us-central1",
                    model="gemini-2.5-flash",
                    dry_run=False,
                    gcs_bucket="test-bucket",
                )

                self.assertEqual(mock_urlopen.call_count, 3)
                self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [1.0, 2.0])

    @patch("cloud_dispatch._urlopen_no_redirect")
    def test_urlopen_with_backoff_direct_fail_fast_pred_and_non_transient_urlerror(self, mock_urlopen):
        sleeps = []
        req = urllib.request.Request("https://example.com", method="POST")

        mock_urlopen.side_effect = urllib.error.HTTPError(
            "https://example.com",
            429,
            "Too Many",
            {},
            io.BytesIO(b"hard quota stop"),
        )
        with self.assertRaises(urllib.error.HTTPError):
            _urlopen_with_backoff(
                req,
                timeout=5,
                fail_fast_pred=lambda exc, body: "hard quota" in body,
                sleep_fn=sleeps.append,
            )
        self.assertEqual(mock_urlopen.call_count, 1)
        self.assertEqual(sleeps, [])

        mock_urlopen.reset_mock()
        mock_urlopen.side_effect = urllib.error.URLError("unknown host configuration")
        with self.assertRaises(urllib.error.URLError):
            _urlopen_with_backoff(req, timeout=5, sleep_fn=sleeps.append)
        self.assertEqual(mock_urlopen.call_count, 1)
        self.assertEqual(sleeps, [])


class TestPerTaskVertexLocationAndPreflight(unittest.TestCase):
    def setUp(self):
        self.temp_dir_obj = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self.temp_dir_obj.name)
        (self.temp_dir / "agystack-runtime.json").write_text("{}", encoding="utf-8")

    def tearDown(self):
        self.temp_dir_obj.cleanup()

    def test_per_task_partner_only_updates_vertex_location_and_enables_vertex(self):
        dispatch_script = Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts" / "cloud_dispatch.py"
        manifest_path = self.temp_dir / "manifest_partner.json"
        manifest_path.write_text(
            json.dumps([
                {"type": "agent", "brief": "claude task", "model": "claude-3-7-sonnet"},
                {"type": "command", "command": "pytest -q"},
            ]),
            encoding="utf-8",
        )

        res = subprocess.run(
            [
                sys.executable,
                str(dispatch_script),
                "--dry-run",
                "--runtime", "cloud-run",
                "--model",
                "gemini-3.8-flash",
                "--region",
                "us-central1",
                "--project",
                "test-proj",
                "--manifest",
                str(manifest_path),
                "--repo",
                "https://github.com/test/repo.git",
            ],
            cwd=str(self.temp_dir),
            capture_output=True,
            text=True,
            check=True,
            env=dict(os.environ, GH_TOKEN="test_tok", GEMINI_API_KEY="AIzaPaidKey"),
        )
        payload = json.loads(res.stdout)
        env_vars = payload["env_vars"]
        self.assertEqual(env_vars.get("USE_VERTEX_AI"), "1")
        self.assertEqual(env_vars.get("VERTEXAI_LOCATION"), "us-central1")
        self.assertNotIn("VERTEXAI_LOCATION_EXPLICIT", env_vars)
        self.assertNotIn("GEMINI_API_KEY", env_vars)

        res_global_reg = subprocess.run(
            [
                sys.executable,
                str(dispatch_script),
                "--dry-run",
                "--runtime", "cloud-run",
                "--model",
                "gemini-3.8-flash",
                "--region",
                "global",
                "--project",
                "test-proj",
                "--manifest",
                str(manifest_path),
                "--repo",
                "https://github.com/test/repo.git",
            ],
            cwd=str(self.temp_dir),
            capture_output=True,
            text=True,
            check=True,
            env=dict(os.environ, GH_TOKEN="test_tok", GEMINI_API_KEY="AIzaPaidKey"),
        )
        payload_global = json.loads(res_global_reg.stdout)
        self.assertEqual(payload_global["env_vars"].get("VERTEXAI_LOCATION"), "us-east5")
        self.assertNotIn("VERTEXAI_LOCATION_EXPLICIT", payload_global["env_vars"])

    def test_per_task_deepseek_only_updates_vertex_location_to_global(self):
        dispatch_script = Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts" / "cloud_dispatch.py"
        manifest_path = self.temp_dir / "manifest_deepseek.json"
        manifest_path.write_text(
            json.dumps([{"type": "agent", "brief": "ds task", "model": "deepseek-v4.1-flash"}]),
            encoding="utf-8",
        )

        for top_model in ("claude-3-7-sonnet", "gemini-1.5-flash"):
            with self.subTest(top_model=top_model):
                res = subprocess.run(
                    [
                        sys.executable,
                        str(dispatch_script),
                        "--dry-run",
                        "--runtime", "cloud-run",
                        "--model",
                        top_model,
                        "--region",
                        "us-central1",
                        "--project",
                        "test-proj",
                        "--manifest",
                        str(manifest_path),
                        "--repo",
                        "https://github.com/test/repo.git",
                    ],
                    cwd=str(self.temp_dir),
                    capture_output=True,
                    text=True,
                    check=True,
                    env=dict(os.environ, GH_TOKEN="test_tok", GEMINI_API_KEY="AIzaPaidKey"),
                )
                payload = json.loads(res.stdout)
                env_vars = payload["env_vars"]
                self.assertEqual(env_vars.get("USE_VERTEX_AI"), "1")
                self.assertEqual(env_vars.get("VERTEXAI_LOCATION"), "global")
                self.assertNotIn("VERTEXAI_LOCATION_EXPLICIT", env_vars)

    def test_explicit_vertex_location_preserved_with_per_task_models(self):
        dispatch_script = Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts" / "cloud_dispatch.py"
        manifest_path = self.temp_dir / "manifest_explicit.json"
        manifest_path.write_text(
            json.dumps([{"type": "agent", "brief": "claude task", "model": "claude-3-7-sonnet"}]),
            encoding="utf-8",
        )

        res = subprocess.run(
            [
                sys.executable,
                str(dispatch_script),
                "--dry-run",
                "--runtime", "cloud-run",
                "--model",
                "gemini-3.8-flash",
                "--region",
                "us-central1",
                "--vertex-location",
                "europe-west1",
                "--project",
                "test-proj",
                "--manifest",
                str(manifest_path),
                "--repo",
                "https://github.com/test/repo.git",
            ],
            cwd=str(self.temp_dir),
            capture_output=True,
            text=True,
            check=True,
            env=dict(os.environ, GH_TOKEN="test_tok", GEMINI_API_KEY="AIzaPaidKey"),
        )
        payload = json.loads(res.stdout)
        self.assertEqual(payload["env_vars"].get("VERTEXAI_LOCATION"), "europe-west1")
        self.assertEqual(payload["env_vars"].get("VERTEXAI_LOCATION_EXPLICIT"), "1")

        # Also verify runtime_cfg["vertex_location"] is preserved when not passed on CLI
        (self.temp_dir / "agystack-runtime.json").write_text(
            json.dumps({"vertex_location": "asia-southeast1"}),
            encoding="utf-8",
        )
        res_cfg = subprocess.run(
            [
                sys.executable,
                str(dispatch_script),
                "--dry-run",
                "--runtime", "cloud-run",
                "--model",
                "gemini-3.8-flash",
                "--region",
                "us-central1",
                "--project",
                "test-proj",
                "--manifest",
                str(manifest_path),
                "--repo",
                "https://github.com/test/repo.git",
            ],
            cwd=str(self.temp_dir),
            capture_output=True,
            text=True,
            check=True,
            env=dict(os.environ, GH_TOKEN="test_tok", GEMINI_API_KEY="AIzaPaidKey"),
        )
        payload_cfg = json.loads(res_cfg.stdout)
        self.assertEqual(payload_cfg["env_vars"].get("VERTEXAI_LOCATION"), "asia-southeast1")
        self.assertEqual(payload_cfg["env_vars"].get("VERTEXAI_LOCATION_EXPLICIT"), "1")

    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_probes_distinct_per_task_partner_and_deepseek_models(self, mock_subproc, mock_urlopen):
        def fake_run(cmd, *args, **kwargs):
            m = MagicMock(returncode=0)
            m.stdout = "token-xyz\n" if "print-access-token" in cmd else "HEAD\n"
            return m

        mock_subproc.side_effect = fake_run
        ok_resp = MagicMock()
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.read.return_value = b"{}"
        ok_resp.headers = {}
        mock_urlopen.return_value = ok_resp

        # 1. Top-level Gemini + per-task Claude partner + per-task DeepSeek (with duplicate Claude)
        run_preflight(
            repo_url="https://github.com/test/repo.git",
            gh_token="gh-token",
            use_vertex=False,
            gemini_api_key="AIzaPaidKey",
            project="my-gcp-project",
            region="us-central1",
            model="gemini-3.8-flash",
            dry_run=False,
            gcs_bucket="test-bucket",
            tasks=[
                {"type": "agent", "brief": "t0", "model": "claude-3-7-sonnet"},
                {"type": "agent", "brief": "t1", "model": "deepseek-v4.1-flash"},
                {"type": "agent", "brief": "t2", "model": "claude-3-7-sonnet"},
            ],
        )

        self.assertEqual(mock_urlopen.call_count, 3)
        probed_urls = [c.args[0].full_url for c in mock_urlopen.call_args_list]
        self.assertEqual(
            probed_urls,
            [
                "https://aiplatform.googleapis.com/v1/projects/my-gcp-project/locations/global/publishers/google/models/gemini-3.8-flash:generateContent",
                "https://us-central1-aiplatform.googleapis.com/v1/projects/my-gcp-project/locations/us-central1/publishers/anthropic/models/claude-3-7-sonnet@20250219:rawPredict",
                "https://aiplatform.googleapis.com/v1/projects/my-gcp-project/locations/global/publishers/deepseek-ai/models/deepseek-v4.1-flash-maas:generateContent",
            ],
        )

        # 2. Unaccepted per-task partner model raises RuntimeError during preflight
        mock_urlopen.reset_mock()
        http_404 = urllib.error.HTTPError(
            url=probed_urls[1],
            code=404,
            msg="Not Found",
            hdrs={},
            fp=io.BytesIO(b'{"error": {"code": 404, "message": "Publisher model not found"}}'),
        )
        mock_urlopen.side_effect = [ok_resp, http_404]

        with self.assertRaises(RuntimeError) as ctx:
            run_preflight(
                repo_url="https://github.com/test/repo.git",
                gh_token="gh-token",
                use_vertex=False,
                gemini_api_key="AIzaPaidKey",
                project="my-gcp-project",
                region="us-central1",
                model="gemini-3.8-flash",
                dry_run=False,
                gcs_bucket="test-bucket",
                tasks=[{"type": "agent", "brief": "t0", "model": "claude-3-7-sonnet"}],
            )
        self.assertIn("claude-3-7-sonnet", str(ctx.exception))
        self.assertIn("Model Garden", str(ctx.exception))

        # 3. Top-level regional partner + per-task DeepSeek (non-explicit) probes DeepSeek against global
        mock_urlopen.reset_mock()
        mock_urlopen.side_effect = None
        mock_urlopen.return_value = ok_resp

        run_preflight(
            repo_url="https://github.com/test/repo.git",
            gh_token="gh-token",
            use_vertex=True,
            gemini_api_key="",
            project="my-gcp-project",
            region="us-central1",
            model="claude-3-7-sonnet",
            vertex_location="us-central1",
            explicit_vertex_location=False,
            dry_run=False,
            gcs_bucket="test-bucket",
            tasks=[{"type": "agent", "brief": "t0", "model": "deepseek-v4.1-flash"}],
        )
        self.assertEqual(mock_urlopen.call_count, 2)
        probed_urls_regional_top = [c.args[0].full_url for c in mock_urlopen.call_args_list]
        self.assertEqual(
            probed_urls_regional_top,
            [
                "https://us-central1-aiplatform.googleapis.com/v1/projects/my-gcp-project/locations/us-central1/publishers/anthropic/models/claude-3-7-sonnet@20250219:rawPredict",
                "https://aiplatform.googleapis.com/v1/projects/my-gcp-project/locations/global/publishers/deepseek-ai/models/deepseek-v4.1-flash-maas:generateContent",
            ],
        )

        # 4. Explicit vertex_location probes both top-level and per-task DeepSeek at explicit location
        mock_urlopen.reset_mock()
        mock_urlopen.side_effect = None
        mock_urlopen.return_value = ok_resp

        run_preflight(
            repo_url="https://github.com/test/repo.git",
            gh_token="gh-token",
            use_vertex=True,
            gemini_api_key="",
            project="my-gcp-project",
            region="us-central1",
            model="claude-3-7-sonnet",
            vertex_location="us-central1",
            explicit_vertex_location=True,
            dry_run=False,
            gcs_bucket="test-bucket",
            tasks=[{"type": "agent", "brief": "t0", "model": "deepseek-v4.1-flash"}],
        )
        self.assertEqual(mock_urlopen.call_count, 2)
        probed_urls_explicit = [c.args[0].full_url for c in mock_urlopen.call_args_list]
        self.assertEqual(
            probed_urls_explicit,
            [
                "https://us-central1-aiplatform.googleapis.com/v1/projects/my-gcp-project/locations/us-central1/publishers/anthropic/models/claude-3-7-sonnet@20250219:rawPredict",
                "https://us-central1-aiplatform.googleapis.com/v1/projects/my-gcp-project/locations/us-central1/publishers/deepseek-ai/models/deepseek-v4.1-flash-maas:generateContent",
            ],
        )

    @patch("cloud_dispatch._urlopen_no_redirect")
    @patch("subprocess.run")
    def test_preflight_deduplicates_single_model_manifest_to_one_probe(self, mock_subproc, mock_urlopen):
        def fake_run(cmd, *args, **kwargs):
            m = MagicMock(returncode=0)
            m.stdout = "token-xyz\n" if "print-access-token" in cmd else "HEAD\n"
            return m

        mock_subproc.side_effect = fake_run
        ok_resp = MagicMock()
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.read.return_value = b"{}"
        ok_resp.headers = {}
        mock_urlopen.return_value = ok_resp

        run_preflight(
            repo_url="https://github.com/test/repo.git",
            gh_token="gh-token",
            use_vertex=True,
            gemini_api_key="",
            project="my-gcp-project",
            region="us-central1",
            model="gemini-helium",
            dry_run=False,
            gcs_bucket="test-bucket",
            tasks=[
                {"type": "agent", "brief": "t0"},
                {"type": "agent", "brief": "t1", "model": "gemini-helium"},
                {"type": "agent", "brief": "t2", "model": "flash"},
            ],
        )
        mock_urlopen.assert_called_once()

    def test_worker_mixed_manifest_resolves_location_per_task_model(self):
        # 1. Partner task with VERTEXAI_LOCATION="global" falls back to GCP_REGION or us-east5
        mock_anthropic = MagicMock()
        mock_claude_client = MagicMock()
        mock_block = MagicMock()
        mock_block.text = "Done.\n[STATUS: PASS]"
        mock_claude_client.messages.create.return_value = MagicMock(content=[mock_block])
        mock_anthropic.AnthropicVertex.return_value = mock_claude_client

        with patch.dict(sys.modules, {"anthropic": mock_anthropic}):
            with patch.dict(
                os.environ,
                {"VERTEXAI_LOCATION": "global", "GCP_REGION": "europe-west1", "REGION": ""},
                clear=False,
            ):
                st, _ = execute_task(
                    task_item={"model": "claude-3-7-sonnet"},
                    task_brief="Claude task",
                    repo_dir=self.temp_dir,
                    model_override="gemini-3.8-flash",
                    api_key="",
                    use_vertex=True,
                    project="my-proj",
                    location="global",
                )
                self.assertEqual(st, "PASS")
                mock_anthropic.AnthropicVertex.assert_called_with(
                    project_id="my-proj",
                    region="europe-west1",
                )

            mock_anthropic.AnthropicVertex.reset_mock()
            with patch.dict(
                os.environ,
                {"VERTEXAI_LOCATION": "global", "GCP_REGION": "", "REGION": ""},
                clear=False,
            ):
                st2, _ = execute_task(
                    task_item={"model": "claude-3-7-sonnet"},
                    task_brief="Claude task",
                    repo_dir=self.temp_dir,
                    model_override="gemini-3.8-flash",
                    api_key="",
                    use_vertex=True,
                    project="my-proj",
                    location="global",
                )
                self.assertEqual(st2, "PASS")
                mock_anthropic.AnthropicVertex.assert_called_with(
                    project_id="my-proj",
                    region="us-east5",
                )

        # 2. DeepSeek task with regional VERTEXAI_LOCATION="us-east5" forces "global" when non-explicit,
        # and honors explicit location when VERTEXAI_LOCATION_EXPLICIT="1".
        mock_genai = MagicMock()
        mock_ds_client = MagicMock()
        mock_ds_resp = MagicMock()
        mock_ds_resp.text = "DeepSeek done.\n[STATUS: PASS]"
        mock_ds_resp.function_calls = []
        mock_ds_resp.candidates = []
        mock_ds_client.models.generate_content.return_value = mock_ds_resp
        mock_genai.Client.return_value = mock_ds_client

        with patch.dict(sys.modules, {"google.genai": mock_genai}), patch.dict(
            os.environ,
            {"VERTEXAI_LOCATION": "us-east5"},
            clear=False,
        ):
            st_ds, _ = execute_task(
                task_item={"model": "deepseek-v4.1-flash"},
                task_brief="DeepSeek task",
                repo_dir=self.temp_dir,
                model_override="claude-3-7-sonnet",
                api_key="",
                use_vertex=True,
                project="my-proj",
                location="us-east5",
            )
            self.assertEqual(st_ds, "PASS")
            mock_genai.Client.assert_called_once()
            self.assertEqual(mock_genai.Client.call_args[1].get("location"), "global")
            self.assertEqual(os.environ.get("VERTEXAI_LOCATION"), "us-east5")

        mock_genai.Client.reset_mock()
        with patch.dict(sys.modules, {"google.genai": mock_genai}), patch.dict(
            os.environ,
            {"VERTEXAI_LOCATION": "us-east5", "VERTEXAI_LOCATION_EXPLICIT": "1"},
            clear=False,
        ):
            st_ds_exp, _ = execute_task(
                task_item={"model": "deepseek-v4.1-flash"},
                task_brief="DeepSeek explicit task",
                repo_dir=self.temp_dir,
                model_override="claude-3-7-sonnet",
                api_key="",
                use_vertex=True,
                project="my-proj",
                location="us-east5",
            )
            self.assertEqual(st_ds_exp, "PASS")
            mock_genai.Client.assert_called_once()
            self.assertEqual(mock_genai.Client.call_args[1].get("location"), "us-east5")
            self.assertEqual(os.environ.get("VERTEXAI_LOCATION"), "us-east5")

        # 3. Gemini 4 task with regional VERTEXAI_LOCATION="us-east5" uses "global" when non-explicit,
        # and honors explicit location when VERTEXAI_LOCATION_EXPLICIT="1".
        mock_ag = MagicMock()
        mock_config = MagicMock()
        mock_ag.LocalAgentConfig = mock_config
        mock_ag.CapabilitiesConfig = MagicMock()
        mock_ag.policy.allow_all = MagicMock()
        mock_agent_instance = MagicMock()
        mock_ag_resp = MagicMock()
        mock_ag_resp.text = AsyncMock(return_value="Gemini done\n[STATUS: PASS]")
        mock_agent_instance.chat = AsyncMock(return_value=mock_ag_resp)
        mock_agent_cm = MagicMock()
        mock_agent_cm.__aenter__ = AsyncMock(return_value=mock_agent_instance)
        mock_agent_cm.__aexit__ = AsyncMock(return_value=None)
        mock_ag.Agent = MagicMock(return_value=mock_agent_cm)

        with patch.dict(sys.modules, {"google": MagicMock(), "google.antigravity": mock_ag}), patch.dict(
            os.environ,
            {"VERTEXAI_LOCATION": "us-east5"},
            clear=False,
        ):
            st_gem, _ = execute_task(
                task_item={"model": "gemini-4-hydrogen"},
                task_brief="Gemini 4 task",
                repo_dir=self.temp_dir,
                model_override="claude-3-7-sonnet",
                api_key="",
                use_vertex=True,
                project="my-proj",
                location="us-east5",
            )
            self.assertEqual(st_gem, "PASS")
            mock_config.assert_called_once()
            self.assertEqual(mock_config.call_args[1].get("location"), "global")

        mock_config.reset_mock()
        with patch.dict(sys.modules, {"google": MagicMock(), "google.antigravity": mock_ag}), patch.dict(
            os.environ,
            {"VERTEXAI_LOCATION": "us-east5", "VERTEXAI_LOCATION_EXPLICIT": "1"},
            clear=False,
        ):
            st_gem_exp, _ = execute_task(
                task_item={"model": "gemini-4-hydrogen"},
                task_brief="Gemini 4 explicit task",
                repo_dir=self.temp_dir,
                model_override="claude-3-7-sonnet",
                api_key="",
                use_vertex=True,
                project="my-proj",
                location="us-east5",
            )
            self.assertEqual(st_gem_exp, "PASS")
            mock_config.assert_called_once()
            self.assertEqual(mock_config.call_args[1].get("location"), "us-east5")

    def test_mixed_manifest_dry_run_forwards_gcp_region_for_partner_fallback(self):
        dispatch_script = Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts" / "cloud_dispatch.py"
        manifest_path = self.temp_dir / "manifest_mixed.json"
        manifest_path.write_text(
            json.dumps([
                {"type": "agent", "brief": "gemini task"},
                {"type": "agent", "brief": "claude task", "model": "claude-3-7-sonnet"},
            ]),
            encoding="utf-8",
        )

        res = subprocess.run(
            [
                sys.executable,
                str(dispatch_script),
                "--dry-run",
                "--runtime", "cloud-run",
                "--model",
                "gemini-3.8-flash",
                "--region",
                "europe-west1",
                "--project",
                "test-proj",
                "--manifest",
                str(manifest_path),
                "--repo",
                "https://github.com/test/repo.git",
            ],
            cwd=str(self.temp_dir),
            capture_output=True,
            text=True,
            check=True,
            env=dict(os.environ, GH_TOKEN="test_tok", GEMINI_API_KEY="AIzaPaidKey"),
        )
        payload = json.loads(res.stdout)
        env_vars = payload["env_vars"]
        self.assertEqual(env_vars.get("USE_VERTEX_AI"), "1")
        self.assertEqual(env_vars.get("VERTEXAI_LOCATION"), "global")
        self.assertEqual(env_vars.get("GCP_REGION"), "europe-west1")
        self.assertNotIn("VERTEXAI_LOCATION_EXPLICIT", env_vars)

    def test_main_preflight_auto_partner_location_still_probes_top_gemini_on_global(self):
        import cloud_dispatch

        manifest_path = self.temp_dir / "manifest_partner_only.json"
        manifest_path.write_text(
            json.dumps([{"type": "agent", "brief": "claude task", "model": "claude-3-7-sonnet"}]),
            encoding="utf-8",
        )

        def fake_run(cmd, *args, **kwargs):
            m = MagicMock(returncode=0)
            m.stdout = "token-xyz\n" if "print-access-token" in cmd else "HEAD\n"
            return m

        ok_resp = MagicMock()
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.read.return_value = b"{}"
        ok_resp.headers = {}

        orig_cwd = os.getcwd()
        try:
            os.chdir(self.temp_dir)
            with patch("cloud_dispatch.subprocess.run", side_effect=fake_run), patch(
                "cloud_dispatch._urlopen_no_redirect", return_value=ok_resp
            ) as mock_urlopen, patch.dict(
                os.environ, {"GH_TOKEN": "gh-token", "GEMINI_API_KEY": "AIzaPaidKey"}, clear=False
            ), patch.object(
                sys,
                "argv",
                [
                    "cloud_dispatch.py",
                    "--preflight",
                    "--model",
                    "gemini-3.8-flash",
                    "--region",
                    "us-central1",
                    "--project",
                    "my-proj",
                    "--gcs-bucket",
                    "test-bucket",
                    "--repo",
                    "https://github.com/test/repo.git",
                    "--manifest",
                    str(manifest_path),
                ],
            ):
                cloud_dispatch.main()
        finally:
            os.chdir(orig_cwd)

        self.assertEqual(mock_urlopen.call_count, 2)
        probed_urls = [c.args[0].full_url for c in mock_urlopen.call_args_list]
        self.assertEqual(
            probed_urls,
            [
                "https://aiplatform.googleapis.com/v1/projects/my-proj/locations/global/publishers/google/models/gemini-3.8-flash:generateContent",
                "https://us-central1-aiplatform.googleapis.com/v1/projects/my-proj/locations/us-central1/publishers/anthropic/models/claude-3-7-sonnet@20250219:rawPredict",
            ],
        )

    def test_preflight_and_worker_vertex_location_parity_matrix(self):
        import cloud_dispatch

        model_families = (
            "claude-3-7-sonnet",
            "deepseek-v4.1-flash",
            "gemini-4-neon",
            "gemini-2.0-flash",
        )
        explicit_modes = (
            (None, "europe-west1"),
            (None, "global"),
            ("us-central1", "europe-west1"),
            ("global", "europe-west1"),
        )

        def expected_for(model_name: str, explicit_loc: str, region_name: str, resolved_vloc: str) -> str:
            non_global_reg = region_name if region_name != "global" else ""
            if model_name == "claude-3-7-sonnet":
                if explicit_loc and explicit_loc != "global":
                    return explicit_loc
                if not explicit_loc and resolved_vloc and resolved_vloc != "global":
                    return resolved_vloc
                return non_global_reg or "us-east5"
            if model_name in ("deepseek-v4.1-flash", "gemini-4-neon"):
                return explicit_loc if explicit_loc else "global"
            if explicit_loc:
                return explicit_loc
            if resolved_vloc and resolved_vloc != "global":
                return resolved_vloc
            return non_global_reg or "us-central1"

        def assert_probe_url_matches(spec: dict, expected_loc: str) -> None:
            expected_host = (
                "https://aiplatform.googleapis.com/"
                if expected_loc == "global"
                else f"https://{expected_loc}-aiplatform.googleapis.com/"
            )
            self.assertTrue(spec["probe_url"].startswith(expected_host), spec["probe_url"])
            self.assertIn(f"/locations/{expected_loc}/", spec["probe_url"])

        def run_dry_dispatch(top_model: str, manifest_tasks, region_name: str, explicit_loc):
            manifest_path = self.temp_dir / "matrix_manifest.json"
            manifest_path.write_text(json.dumps(manifest_tasks), encoding="utf-8")
            argv = [
                "cloud_dispatch.py",
                "--dry-run",
                "--runtime", "cloud-run",
                "--vertex",
                "--model",
                top_model,
                "--region",
                region_name,
                "--project",
                "matrix-proj",
                "--manifest",
                str(manifest_path),
                "--repo",
                "https://github.com/test/repo.git",
            ]
            if explicit_loc is not None:
                argv.extend(["--vertex-location", explicit_loc])

            orig_cwd = os.getcwd()
            try:
                os.chdir(self.temp_dir)
                with patch.dict(
                    os.environ,
                    {"GH_TOKEN": "gh-tok", "GEMINI_API_KEY": ""},
                    clear=False,
                ), patch.object(sys, "argv", argv), patch("sys.stdout", new_callable=io.StringIO) as out:
                    cloud_dispatch.main()
                    return json.loads(out.getvalue())["env_vars"]
            finally:
                os.chdir(orig_cwd)

        def run_worker_capture_location(task_model: str, top_model: str, env_vars: dict) -> str:
            mock_anthropic = MagicMock()
            mock_claude_client = MagicMock()
            mock_block = MagicMock()
            mock_block.text = "Done.\n[STATUS: PASS]"
            mock_claude_client.messages.create.return_value = MagicMock(content=[mock_block])
            mock_anthropic.AnthropicVertex.return_value = mock_claude_client

            mock_genai = MagicMock()
            mock_ds_client = MagicMock()
            mock_ds_resp = MagicMock()
            mock_ds_resp.text = "DeepSeek done.\n[STATUS: PASS]"
            mock_ds_resp.function_calls = []
            mock_ds_resp.candidates = []
            mock_ds_client.models.generate_content.return_value = mock_ds_resp
            mock_genai.Client.return_value = mock_ds_client

            mock_ag = MagicMock()
            mock_config = MagicMock()
            mock_ag.LocalAgentConfig = mock_config
            mock_ag.CapabilitiesConfig = MagicMock()
            mock_ag.policy.allow_all = MagicMock()
            mock_agent_instance = MagicMock()
            mock_ag_resp = MagicMock()
            mock_ag_resp.text = AsyncMock(return_value="Gemini done\n[STATUS: PASS]")
            mock_agent_instance.chat = AsyncMock(return_value=mock_ag_resp)
            mock_agent_cm = MagicMock()
            mock_agent_cm.__aenter__ = AsyncMock(return_value=mock_agent_instance)
            mock_agent_cm.__aexit__ = AsyncMock(return_value=None)
            mock_ag.Agent = MagicMock(return_value=mock_agent_cm)

            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("VERTEXAI_LOCATION", "VERTEXAI_LOCATION_EXPLICIT", "GCP_REGION", "REGION")
            }
            for k in ("VERTEXAI_LOCATION", "VERTEXAI_LOCATION_EXPLICIT", "GCP_REGION", "REGION"):
                if k in env_vars:
                    clean_env[k] = env_vars[k]

            modules_patch = {
                "anthropic": mock_anthropic,
                "google": MagicMock(),
                "google.genai": mock_genai,
                "google.antigravity": mock_ag,
            }
            worker_loc = (
                clean_env.get("VERTEXAI_LOCATION")
                or clean_env.get("GCP_REGION")
                or clean_env.get("REGION")
            )
            with patch.dict(sys.modules, modules_patch), patch.dict(os.environ, clean_env, clear=True):
                st, _ = execute_task(
                    task_item={"model": task_model} if task_model else {"brief": "default"},
                    task_brief="Matrix parity task",
                    repo_dir=self.temp_dir,
                    model_override=top_model,
                    api_key="",
                    use_vertex=True,
                    project="matrix-proj",
                    location=worker_loc,
                )
                self.assertEqual(st, "PASS")

            resolved = cloud_worker.resolve_worker_model(raw_model=top_model, task_item={"model": task_model})
            if cloud_worker.is_deepseek_model(resolved):
                return mock_genai.Client.call_args[1]["location"]
            if cloud_worker.is_partner_model(resolved):
                return mock_anthropic.AnthropicVertex.call_args[1]["region"]
            return mock_config.call_args[1]["location"]

        mixed_tasks = [{"type": "agent", "brief": f"t-{m}", "model": m} for m in model_families]

        for explicit_loc, region_name in explicit_modes:
            for target_model in model_families:
                # A. Top-level model in a mixed manifest
                with self.subTest(
                    scope="top_level",
                    explicit_loc=explicit_loc,
                    region=region_name,
                    model=target_model,
                ):
                    top_manifest = [{"type": "agent", "brief": "default-top"}] + [
                        {"type": "agent", "brief": f"t-{m}", "model": m}
                        for m in model_families
                        if m != target_model
                    ]
                    env_vars = run_dry_dispatch(target_model, top_manifest, region_name, explicit_loc)
                    expected_loc = expected_for(
                        target_model, explicit_loc or "", region_name, env_vars["VERTEXAI_LOCATION"]
                    )
                    spec = _build_vertex_probe_spec(
                        probe_model=target_model,
                        project="matrix-proj",
                        region=region_name,
                        vertex_location=env_vars["VERTEXAI_LOCATION"],
                        is_top_model=True,
                        explicit_vertex_location=(explicit_loc is not None),
                    )
                    worker_loc = run_worker_capture_location(target_model, target_model, env_vars)
                    self.assertEqual(spec["target_loc"], expected_loc)
                    self.assertEqual(worker_loc, spec["target_loc"])
                    assert_probe_url_matches(spec, expected_loc)

                # B. Per-task model in mixed manifests across different top-level models
                for top_model in ("gemini-4-neon", "claude-3-7-sonnet", "gemini-2.0-flash"):
                    with self.subTest(
                        scope="per_task",
                        explicit_loc=explicit_loc,
                        region=region_name,
                        top_model=top_model,
                        task_model=target_model,
                    ):
                        env_vars = run_dry_dispatch(top_model, mixed_tasks, region_name, explicit_loc)
                        expected_loc = expected_for(
                            target_model, explicit_loc or "", region_name, env_vars["VERTEXAI_LOCATION"]
                        )
                        spec = _build_vertex_probe_spec(
                            probe_model=target_model,
                            project="matrix-proj",
                            region=region_name,
                            vertex_location=env_vars["VERTEXAI_LOCATION"],
                            is_top_model=False,
                            explicit_vertex_location=(explicit_loc is not None),
                        )
                        worker_loc = run_worker_capture_location(target_model, top_model, env_vars)
                        self.assertEqual(spec["target_loc"], expected_loc)
                        self.assertEqual(worker_loc, spec["target_loc"])
                        assert_probe_url_matches(spec, expected_loc)

        # C. Consensus-global manifest with top-level gemini-2.0-flash (Finding 2 regression guard)
        for explicit_loc, expected_20_loc in ((None, "europe-west1"), ("global", "global")):
            with self.subTest(scope="consensus_global_top_20", explicit_loc=explicit_loc):
                env_vars = run_dry_dispatch(
                    "gemini-2.0-flash",
                    [{"type": "agent", "brief": "g4", "model": "gemini-4-neon"}],
                    "europe-west1",
                    explicit_loc,
                )
                self.assertEqual(env_vars["VERTEXAI_LOCATION"], "global")
                spec = _build_vertex_probe_spec(
                    probe_model="gemini-2.0-flash",
                    project="matrix-proj",
                    region="europe-west1",
                    vertex_location=env_vars["VERTEXAI_LOCATION"],
                    is_top_model=True,
                    explicit_vertex_location=(explicit_loc is not None),
                )
                worker_loc = run_worker_capture_location("gemini-2.0-flash", "gemini-2.0-flash", env_vars)
                self.assertEqual(spec["target_loc"], expected_20_loc)
                self.assertEqual(worker_loc, expected_20_loc)

        # D. Explicit regional vertex_location on gemini-3.8-flash preserves 404 regional probe & worker parity
        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="token-xyz\n")), patch(
            "cloud_dispatch._urlopen_no_redirect",
            side_effect=urllib.error.HTTPError(
                url="https://us-central1-aiplatform.googleapis.com",
                code=404,
                msg="Not Found",
                hdrs={},
                fp=io.BytesIO(b'{"error": {"code": 404, "message": "Not found"}}'),
            ),
        ):
            with self.assertRaises(RuntimeError) as ctx_404:
                run_preflight(
                    repo_url="https://github.com/test/repo.git",
                    gh_token="gh-token",
                    use_vertex=True,
                    gemini_api_key="",
                    project="my-proj",
                    region="us-central1",
                    model="gemini-3.8-flash",
                    vertex_location="us-central1",
                    dry_run=False,
                    gcs_bucket="test-bucket",
                )
            self.assertIn("us-central1", str(ctx_404.exception))
            self.assertIn("404 Not Found", str(ctx_404.exception))

    def test_preflight_rejects_per_task_tier3_dedicated_model(self):
        with self.assertRaises(RuntimeError) as ctx:
            run_preflight(
                repo_url="https://github.com/test/repo.git",
                gh_token="gh-token",
                use_vertex=True,
                gemini_api_key="",
                project="my-proj",
                region="us-central1",
                model="gemini-4-hydrogen",
                dry_run=False,
                gcs_bucket="test-bucket",
                tasks=[{"type": "agent", "brief": "bad", "model": "glm-5-3-flash"}],
            )
        self.assertIn("glm-5-3-flash", str(ctx.exception))
        self.assertIn("Tier 3", str(ctx.exception))

    def test_dispatch_exports_default_swarm_model_for_worker_inherit(self):
        dispatch_script = Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts" / "cloud_dispatch.py"
        res = subprocess.run(
            [
                sys.executable,
                str(dispatch_script),
                "--dry-run",
                "--runtime", "cloud-run",
                "--model",
                "gemini-4-neon",
                "--repo",
                "https://github.com/test/repo.git",
            ],
            cwd=str(self.temp_dir),
            capture_output=True,
            text=True,
            check=True,
            env=dict(os.environ, GH_TOKEN="test_tok", GEMINI_API_KEY="AIzaPaidKey"),
        )
        env_vars = json.loads(res.stdout)["env_vars"]
        self.assertEqual(env_vars.get("MODEL_OVERRIDE"), "gemini-4-neon")
        self.assertEqual(env_vars.get("DEFAULT_SWARM_MODEL"), "gemini-4-neon")
        with patch.dict(os.environ, env_vars, clear=False):
            os.environ.pop("DEFAULT_MODEL", None)
            self.assertEqual(
                cloud_worker.resolve_worker_model(task_item={"model": "inherit"}),
                "gemini-4-neon",
            )

    def test_no_vertex_allows_overridden_top_vertex_model_and_probes_only_task_models(self):
        dispatch_script = Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts" / "cloud_dispatch.py"
        override_manifest = self.temp_dir / "override_manifest.json"
        override_manifest.write_text(
            json.dumps([{"type": "agent", "brief": "studio task", "model": "gemini-4-hydrogen"}]),
            encoding="utf-8",
        )
        res = subprocess.run(
            [
                sys.executable,
                str(dispatch_script),
                "--dry-run",
                "--runtime", "cloud-run",
                "--no-vertex",
                "--model",
                "claude-3-7-sonnet",
                "--manifest",
                str(override_manifest),
                "--repo",
                "https://github.com/test/repo.git",
            ],
            cwd=str(self.temp_dir),
            capture_output=True,
            text=True,
            check=True,
            env=dict(os.environ, GH_TOKEN="test_tok", GEMINI_API_KEY="AIzaPaidKey"),
        )
        payload = json.loads(res.stdout)
        self.assertEqual(payload["env_vars"].get("USE_VERTEX_AI"), "0")

        inherit_manifest = self.temp_dir / "inherit_manifest.json"
        inherit_manifest.write_text(
            json.dumps([{"type": "agent", "brief": "inherit task", "model": "inherit"}]),
            encoding="utf-8",
        )
        bad_res = subprocess.run(
            [
                sys.executable,
                str(dispatch_script),
                "--dry-run",
                "--runtime", "cloud-run",
                "--no-vertex",
                "--model",
                "claude-3-7-sonnet",
                "--manifest",
                str(inherit_manifest),
                "--repo",
                "https://github.com/test/repo.git",
            ],
            cwd=str(self.temp_dir),
            capture_output=True,
            text=True,
            check=False,
            env=dict(os.environ, GH_TOKEN="test_tok", GEMINI_API_KEY="AIzaPaidKey"),
        )
        self.assertNotEqual(bad_res.returncode, 0)
        self.assertIn("--no-vertex", bad_res.stderr)

        probed_urls = []

        def fake_urlopen(req, timeout=15):
            probed_urls.append(req.full_url)
            resp = MagicMock()
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            resp.read.return_value = b'{"candidates": []}'
            resp.headers = {}
            return resp

        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="HEAD\n")), patch(
            "cloud_dispatch._urlopen_no_redirect", side_effect=fake_urlopen
        ):
            run_preflight(
                repo_url="https://github.com/test/repo.git",
                gh_token="gh-token",
                use_vertex=False,
                gemini_api_key="AIzaPaidKey",
                project=None,
                region="us-central1",
                model="claude-3-7-sonnet",
                no_vertex=True,
                dry_run=False,
                gcs_bucket="test-bucket",
                tasks=[{"type": "agent", "brief": "studio task", "model": "gemini-4-hydrogen"}],
            )
        self.assertEqual(len(probed_urls), 1)
        self.assertIn("gemini-4-hydrogen", probed_urls[0])
        self.assertNotIn("claude-3-7-sonnet", probed_urls[0])

    def test_no_vertex_preflight_skips_local_ping_when_gemini_api_key_secret_configured(self):
        env_clean = {k: v for k, v in os.environ.items() if k != "GEMINI_API_KEY"}
        env_clean["GH_TOKEN"] = "test_tok"
        argv = [
            "cloud_dispatch.py",
            "--preflight",
            "--no-vertex",
            "--model",
            "gemini-4-hydrogen",
            "--gcs-bucket",
            "test-bucket",
            "--set-secrets",
            "GEMINI_API_KEY=gemini-key:latest",
            "--repo",
            "https://github.com/test/repo.git",
        ]
        out = io.StringIO()
        with patch.dict(os.environ, env_clean, clear=True), patch("sys.argv", argv), patch(
            "os.getcwd", return_value=str(self.temp_dir)
        ), patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="HEAD\n")), patch(
            "cloud_dispatch._urlopen_no_redirect", side_effect=AssertionError("should not ping local key")
        ), patch("sys.stdout", out):
            cloud_dispatch.main()
        self.assertIn("GEMINI_API_KEY configured via Secret Manager; skipping local key ping.", out.getvalue())

    def test_default_runtime_global_vertex_location_not_marked_explicit(self):
        dispatch_script = Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts" / "cloud_dispatch.py"
        (self.temp_dir / "agystack-runtime.json").write_text(
            json.dumps({"vertex_location": "global"}),
            encoding="utf-8",
        )
        manifest_path = self.temp_dir / "partner_manifest.json"
        manifest_path.write_text(
            json.dumps([{"type": "agent", "brief": "claude task", "model": "claude-3-7-sonnet"}]),
            encoding="utf-8",
        )

        res = subprocess.run(
            [
                sys.executable,
                str(dispatch_script),
                "--dry-run",
                "--runtime", "cloud-run",
                "--model",
                "gemini-4-hydrogen",
                "--region",
                "us-central1",
                "--project",
                "test-proj",
                "--manifest",
                str(manifest_path),
                "--repo",
                "https://github.com/test/repo.git",
            ],
            cwd=str(self.temp_dir),
            capture_output=True,
            text=True,
            check=True,
            env=dict(os.environ, GH_TOKEN="test_tok", GEMINI_API_KEY="AIzaPaidKey"),
        )
        env_vars = json.loads(res.stdout)["env_vars"]
        self.assertEqual(env_vars.get("VERTEXAI_LOCATION"), "us-central1")
        self.assertNotIn("VERTEXAI_LOCATION_EXPLICIT", env_vars)


class TestSwarmModelPrecedenceDeduplication(unittest.TestCase):
    def test_resolve_swarm_model_uses_setup_runtime_precedence(self):
        with tempfile.TemporaryDirectory() as tmp_home:
            home_path = Path(tmp_home).resolve()
            ws = home_path / "workspace"
            ws.mkdir(parents=True, exist_ok=True)
            global_cfg = home_path / ".gemini" / "config" / "plugins" / "agystack" / "agystack-models.md"
            global_cfg.parent.mkdir(parents=True, exist_ok=True)
            global_cfg.write_text("swarm workers: gemini-4-hydrogen-medium\n", encoding="utf-8")

            ws_cfg = ws / ".agents" / "plugins" / "agystack" / "agystack-models.md"
            ws_cfg.parent.mkdir(parents=True, exist_ok=True)
            ws_cfg.write_text("swarm workers: gemini-4-neon-high\n", encoding="utf-8")

            old_cwd = Path.cwd()
            try:
                os.chdir(ws)
                with patch.dict(
                    os.environ,
                    {
                        "HOME": str(home_path),
                        "USERPROFILE": str(home_path),
                        "APPDATA": str(home_path / ".config"),
                        "HOMEDRIVE": "",
                        "HOMEPATH": "",
                    },
                    clear=False,
                ):
                    self.assertEqual(resolve_swarm_model(), "gemini-4-neon")
                    ws_cfg.unlink()
                    self.assertEqual(resolve_swarm_model(), "gemini-4-hydrogen")
            finally:
                os.chdir(old_cwd)

    def test_harvest_session_succeeds_with_invalid_agystack_models_config(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir).resolve()
            ws = root / "workspace"
            ws.mkdir(parents=True, exist_ok=True)
            ws_cfg = ws / ".agents" / "plugins" / "agystack" / "agystack-models.md"
            ws_cfg.parent.mkdir(parents=True, exist_ok=True)
            ws_cfg.write_text("swarm workers: gemini-99-bogus\n", encoding="utf-8")

            storage_dir = root / "storage"
            session_id = "sess-invalid-cfg-harvest"
            bucket = "test-bkt"
            task_dir = storage_dir / bucket / f"swarms/{session_id}" / "task-0"
            task_dir.mkdir(parents=True, exist_ok=True)
            (task_dir / "status.json").write_text(json.dumps({"task_index": 0, "status": "PASS"}), encoding="utf-8")
            (task_dir / "patch.diff").write_text("--- a/f\n+++ b/f\n+ok\n", encoding="utf-8")

            old_cwd = Path.cwd()
            out = io.StringIO()
            try:
                os.chdir(ws)
                with patch.dict(
                    os.environ,
                    {
                        "HOME": str(root),
                        "USERPROFILE": str(root),
                        "APPDATA": str(root / ".config"),
                        "HOMEDRIVE": "",
                        "HOMEPATH": "",
                        "STORAGE_MESSENGER_LOCAL_DIR": str(storage_dir),
                    },
                    clear=False,
                ), patch(
                    "sys.argv",
                    [
                        "cloud_dispatch.py",
                        "--harvest-session",
                        session_id,
                        "--tasks",
                        "1",
                        "--gcs-bucket",
                        bucket,
                    ],
                ), patch("sys.stdout", out):
                    cloud_dispatch.main()
            finally:
                os.chdir(old_cwd)

            self.assertIn("Winning Candidate #1", out.getvalue())

    def test_deepseek_publisher_ids_preserved_and_canonical_override(self):
        self.assertEqual(
            resolve_swarm_model(cli_model="deepseek-v4.1-flash-maas@001"),
            "deepseek-v4.1-flash-maas@001",
        )
        self.assertEqual(
            resolve_swarm_model(cli_model="publishers/deepseek-ai/models/deepseek-v4.1-flash-maas"),
            "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
        )
        self.assertIn("deepseek-v4.1-flash", cloud_dispatch.DEEPSEEK_CANONICAL_ALIASES)
        self.assertEqual(
            cloud_worker.resolve_worker_model("deepseek-v4.1-flash"),
            "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
        )

        with tempfile.TemporaryDirectory() as tmp_dir, patch("cloud_dispatch.run_preflight"):
            ws = Path(tmp_dir).resolve()
            manifest_path = ws / "manifest.json"
            manifest_path.write_text(
                json.dumps([{"type": "agent", "brief": "deepseek override test"}]),
                encoding="utf-8",
            )
            old_cwd = Path.cwd()
            try:
                os.chdir(ws)
                for cli_model in (
                    "deepseek",
                    "deepseek-v4.1-flash-maas@001",
                    "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
                ):
                    with self.subTest(cli_model=cli_model):
                        out = io.StringIO()
                        with patch.dict(
                            os.environ,
                            {
                                "HOME": str(ws),
                                "USERPROFILE": str(ws),
                                "APPDATA": str(ws / ".config"),
                                "HOMEDRIVE": "",
                                "HOMEPATH": "",
                                "GH_TOKEN": "test_tok",
                            },
                            clear=False,
                        ), patch(
                            "sys.argv",
                            [
                                "cloud_dispatch.py",
                                "--manifest",
                                str(manifest_path),
                                "--model",
                                cli_model,
                                "--project",
                                "test-proj",
                                "--gcs-bucket",
                                "test-bkt",
                                "--repo",
                                "https://github.com/test/repo.git",
                                "--dry-run",
                                "--runtime",
                                "cloud-run",
                            ],
                        ), patch("sys.stdout", out):
                            cloud_dispatch.main()
                        env_vars = json.loads(out.getvalue())["env_vars"]
                        self.assertEqual(
                            env_vars.get("MODEL_OVERRIDE"),
                            "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
                        )
                        self.assertEqual(
                            env_vars.get("DEFAULT_SWARM_MODEL"),
                            "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
                        )
            finally:
                os.chdir(old_cwd)

    def test_claude_55_display_aliases_per_task_vertex_and_models_path_hardening(self):
        from worker.partner_engine import PARTNER_MODEL_ALIASES, is_partner_model

        for disp, target in (
            ("Claude Opus 5.5 (thinking)", "claude-3-opus@20240229"),
            ("Claude Opus 5.5", "claude-3-opus@20240229"),
            ("Claude Sonnet 5.5 (thinking)", "claude-3-5-sonnet-v2@20241022"),
            ("Claude Sonnet 5.5", "claude-3-5-sonnet-v2@20241022"),
        ):
            self.assertEqual(PARTNER_MODEL_ALIASES.get(disp.lower()), target)
            self.assertTrue(is_partner_model(disp))
            self.assertEqual(resolve_worker_model(disp), target)

        with tempfile.TemporaryDirectory() as tmp_dir:
            ws = Path(tmp_dir).resolve()
            missing_cfg = ws / "does_not_exist.md"
            with self.assertRaises(ValueError) as ctx_missing:
                resolve_swarm_model(agystack_models_path=missing_cfg)
            self.assertIn("Model configuration file not found", str(ctx_missing.exception))

            partial_cfg = ws / "partial.md"
            partial_cfg.write_text("feature, refactoring: gemini-4-neon-high\n", encoding="utf-8")
            self.assertEqual(
                resolve_swarm_model(agystack_models_path=partial_cfg, parent_model="gemini-4-neon"),
                "gemini-helium",
            )

            manifest_path = ws / "manifest_opus.json"
            manifest_path.write_text(
                json.dumps([{"type": "agent", "brief": "hard", "model": "Claude Opus 5.5 (thinking)"}]),
                encoding="utf-8",
            )
            dispatch_script = (
                Path(__file__).resolve().parent.parent
                / "skills"
                / "cloud-swarm"
                / "scripts"
                / "cloud_dispatch.py"
            )
            res = subprocess.run(
                [
                    sys.executable,
                    str(dispatch_script),
                    "--dry-run",
                    "--runtime", "cloud-run",
                    "--model",
                    "gemini-3.8-flash",
                    "--region",
                    "us-central1",
                    "--project",
                    "test-proj",
                    "--manifest",
                    str(manifest_path),
                    "--repo",
                    "https://github.com/test/repo.git",
                ],
                cwd=str(ws),
                capture_output=True,
                text=True,
                check=True,
                env=dict(os.environ, GH_TOKEN="test_tok", GEMINI_API_KEY="AIzaPaidKey"),
            )
            env_vars = json.loads(res.stdout)["env_vars"]
            self.assertEqual(env_vars.get("USE_VERTEX_AI"), "1")
            self.assertEqual(env_vars.get("VERTEXAI_LOCATION"), "us-central1")


if __name__ == "__main__":
    unittest.main()

