#!/usr/bin/env python3
"""TLC trace conformance tests binding real StorageMessenger behavior to MailboxProtocol.tla."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SWARM_SCRIPTS = REPO_ROOT / "skills" / "cloud-swarm" / "scripts"
if str(SWARM_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SWARM_SCRIPTS))

from storage_messenger import PreconditionFailed, StorageMessenger  # noqa: E402

EXPECTED_TLA_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
MAILBOX_FORMAL_DIR = Path(__file__).resolve().parent


def resolve_tla_jar() -> Path:
    candidates: list[Path] = []
    env_jar = os.environ.get("TLA2TOOLS_JAR") or os.environ.get("TLA2TOOLS")
    if env_jar:
        candidates.append(Path(env_jar))
    cache_base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    candidates.append(cache_base / "h2f-tla" / "tla2tools-1.7.4.jar")
    candidates.append(cache_base / "agystack-tla" / "tla2tools-1.7.4.jar")

    for cand in candidates:
        if cand.is_file():
            digest = hashlib.sha256(cand.read_bytes()).hexdigest()
            if digest == EXPECTED_TLA_SHA256:
                return cand
    raise RuntimeError(
        "tla2tools-1.7.4.jar matching expected SHA-256 not found; run formal/lib/tlc.sh --ensure-jar"
    )


def validate_tla_trace(
    *,
    model_dir: Path,
    module_name: str,
    constants: dict[str, str | int | bool],
    steps: list[dict[str, str]],
) -> tuple[bool, str]:
    if not steps:
        raise ValueError("trace steps must be non-empty")
    jar = resolve_tla_jar()
    java_bin = os.environ.get("JAVA", "java")
    with tempfile.TemporaryDirectory(prefix="agystack-tla-trace-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        mod_name = f"TraceCheck_{module_name}"
        step_count = len(steps)
        step_clauses: list[str] = []
        for idx, step in enumerate(steps):
            post = step.get("post")
            post_clause = f"\n     /\\ ({post})" if post else ""
            step_clauses.append(
                f"  \\/ /\\ traceIdx = {idx}\n"
                f"     /\\ ({step['action']})"
                f"{post_clause}\n"
                f"     /\\ traceIdx' = {idx + 1}"
            )

        tla_lines = [
            f"---- MODULE {mod_name} ----",
            f"EXTENDS {module_name}",
            "VARIABLE traceIdx",
            "TraceInit == Init /\\ traceIdx = 0",
            "TraceNext ==",
            *step_clauses,
            f"  \\/ /\\ traceIdx = {step_count} /\\ UNCHANGED <<vars, traceIdx>>",
            "TraceSpec == TraceInit /\\ [][TraceNext]_<<vars, traceIdx>>",
            f"TraceNotComplete == traceIdx < {step_count}",
            "====",
            "",
        ]
        const_lines = []
        for key, val in constants.items():
            if isinstance(val, bool):
                rendered = "TRUE" if val else "FALSE"
            else:
                rendered = str(val)
            const_lines.append(f"  {key} = {rendered}")
        cfg_lines = [
            "SPECIFICATION TraceSpec",
            "CHECK_DEADLOCK FALSE",
            *(["CONSTANTS", *const_lines] if const_lines else []),
            "INVARIANTS",
            "  TraceNotComplete",
            "",
        ]
        tla_path = tmp_path / f"{mod_name}.tla"
        cfg_path = tmp_path / f"{mod_name}.cfg"
        tla_path.write_text("\n".join(tla_lines), encoding="utf-8")
        cfg_path.write_text("\n".join(cfg_lines), encoding="utf-8")

        res = subprocess.run(
            [
                java_bin,
                "-XX:+UseParallelGC",
                f"-Djava.io.tmpdir={tmp_path}",
                f"-DTLA-Library={model_dir}",
                "-cp",
                str(jar),
                "tlc2.TLC",
                "-workers",
                "1",
                "-metadir",
                str(tmp_path / "states"),
                "-config",
                str(cfg_path),
                str(tla_path),
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        output = (res.stdout or "") + "\n" + (res.stderr or "")
        if "Error: Invariant TraceNotComplete is violated" in output:
            return True, output
        if "Model checking completed. No error has been found." in output:
            return False, output
        raise RuntimeError(f"TLC trace validation error for {module_name}:\n{output[:2000]}")


class FakeGcsBlob:
    def __init__(self, bucket: "FakeGcsBucket", name: str) -> None:
        self._bucket = bucket
        self.name = name

    def exists(self) -> bool:
        return self.name in self._bucket.objects

    def upload_from_string(
        self,
        data: str,
        content_type: str = "application/json",
        if_generation_match: int | None = None,
    ) -> None:
        _ = content_type
        if self._bucket.require_cas_for_pending_steer and self.name.endswith("_steer.json"):
            parsed_preview = json.loads(data)
            if parsed_preview.get("status") == "pending" and if_generation_match != 0:
                raise AssertionError(
                    f"CAS violation: pending steer upload to {self.name} omitted if_generation_match=0"
                )
        if self._bucket.require_cas_for_question and self.name.endswith("_question.json"):
            parsed_preview = json.loads(data)
            if parsed_preview.get("status") == "pending" and if_generation_match != 0:
                raise AssertionError(
                    f"CAS violation: question upload to {self.name} omitted if_generation_match=0"
                )

        if self._bucket.before_upload is not None:
            self._bucket.before_upload(self.name, data, if_generation_match)

        existing = self._bucket.objects.get(self.name)
        current_gen = 0 if existing is None else existing["generation"]
        if if_generation_match is not None and if_generation_match != current_gen:
            self._bucket.events.append(
                {
                    "op": "upload_precondition_failed",
                    "name": self.name,
                    "if_generation_match": if_generation_match,
                    "current_generation": current_gen,
                }
            )
            raise PreconditionFailed(
                f"412 Precondition Failed: {self.name} generation {current_gen} != {if_generation_match}"
            )

        new_gen = current_gen + 1
        self._bucket.objects[self.name] = {"data": data, "generation": new_gen}
        self._bucket.events.append(
            {
                "op": "upload",
                "name": self.name,
                "if_generation_match": if_generation_match,
                "generation": new_gen,
                "envelope": json.loads(data),
            }
        )

    def download_as_text(self) -> str:
        if self.name not in self._bucket.objects:
            raise FileNotFoundError(self.name)
        return self._bucket.objects[self.name]["data"]

    def delete(self) -> None:
        self._bucket.objects.pop(self.name, None)


class FakeGcsBucket:
    def __init__(
        self,
        name: str,
        *,
        require_cas_for_pending_steer: bool = True,
        require_cas_for_question: bool = True,
    ) -> None:
        self.name = name
        self.objects: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.require_cas_for_pending_steer = require_cas_for_pending_steer
        self.require_cas_for_question = require_cas_for_question
        self.before_upload: Any = None
        self.on_list_blobs: Any = None

    def blob(self, name: str) -> FakeGcsBlob:
        return FakeGcsBlob(self, name)

    def list_blobs(self, prefix: str = "") -> list[FakeGcsBlob]:
        if self.on_list_blobs is not None:
            self.on_list_blobs(prefix)
        return [
            FakeGcsBlob(self, obj_name)
            for obj_name in sorted(self.objects)
            if obj_name.startswith(prefix)
        ]


class FakeGcsClient:
    def __init__(
        self,
        *,
        require_cas_for_pending_steer: bool = True,
        require_cas_for_question: bool = True,
    ) -> None:
        self._buckets: dict[str, FakeGcsBucket] = {}
        self._require_steer_cas = require_cas_for_pending_steer
        self._require_question_cas = require_cas_for_question

    def bucket(self, name: str) -> FakeGcsBucket:
        if name not in self._buckets:
            self._buckets[name] = FakeGcsBucket(
                name,
                require_cas_for_pending_steer=self._require_steer_cas,
                require_cas_for_question=self._require_question_cas,
            )
        return self._buckets[name]


def _events_to_tla_steps(events: list[dict[str, Any]]) -> list[dict[str, str]]:
    steps: list[dict[str, str]] = []
    for ev in events:
        op = ev["op"]
        if op == "poll_steer":
            seq = ev["seq"]
            steps.append(
                {
                    "action": f"PollSteer({seq})",
                    "post": f'{seq} \\in seenSteers\' /\\ inboxSteer\'[{seq}] = "pending"',
                }
            )
            continue
        if op == "apply_steer":
            seq = ev["seq"]
            steps.append(
                {
                    "action": f"ApplySteer({seq})",
                    "post": f"{seq} \\in appliedSteers'",
                }
            )
            continue
        if op == "worker_restart":
            steps.append(
                {
                    "action": "WorkerRestart",
                    "post": "seenSteers' = {} /\\ workerQSeq' = 0",
                }
            )
            continue
        if op != "upload":
            continue
        name = ev["name"]
        env = ev["envelope"]
        seq = int(env["seq"])
        status = env["status"]
        if name.endswith("_question.json"):
            steps.append(
                {
                    "action": "SendQuestion",
                    "post": f'workerQSeq\' = {seq} /\\ outboxQ\'[{seq}] = "pending"',
                }
            )
        elif name.endswith("_reply.json"):
            if status == "pending":
                steps.append(
                    {
                        "action": f"SendReply({seq})",
                        "post": f'inboxReply\'[{seq}] = "pending"',
                    }
                )
            elif status == "acknowledged":
                steps.append(
                    {
                        "action": f"AckReply({seq})",
                        "post": f'inboxReply\'[{seq}] = "acked"',
                    }
                )
        elif name.endswith("_steer.json"):
            if status == "pending":
                steps.append(
                    {
                        "action": f"SendSteer({seq})",
                        "post": f'inboxSteer\'[{seq}] = "pending"',
                    }
                )
            elif status == "acknowledged":
                steps.append(
                    {
                        "action": f"AckSteer({seq})",
                        "post": f'inboxSteer\'[{seq}] = "acked" /\\ {seq} \\in ackedSteers\'',
                    }
                )
    return steps


class TestMailboxTraceConformance(unittest.TestCase):
    BASE_CONSTANTS: dict[str, int | bool] = {
        "MaxQ": 2,
        "MaxS": 2,
        "MaxRestarts": 1,
        "UseSteerCAS": True,
        "EarlyAckBeforeApply": False,
        "UseQuestionCAS": True,
    }

    def test_real_storage_messenger_trace_conforms_to_tla_and_mutations_fail(self) -> None:
        client = FakeGcsClient()
        bucket = client.bucket("trace-bucket")
        worker = StorageMessenger(
            bucket_name="trace-bucket",
            session_id="trace-sess-1",
            task_index=0,
            is_worker=True,
            storage_client=client,
        )
        orch = StorageMessenger(
            bucket_name="trace-bucket",
            session_id="trace-sess-1",
            task_index=0,
            is_worker=False,
            storage_client=client,
        )

        q1 = worker.send_question("Proceed with migration?")
        self.assertEqual(q1.seq, 1)
        pending = orch.list_pending_questions()
        self.assertEqual([q.seq for q in pending], [1])
        orch.send_reply(task_index=0, seq=1, reply_text="Proceed")
        reply = worker.wait_for_reply(seq=1, timeout_seconds=1.0, poll_interval=0.01)
        self.assertEqual(reply, "Proceed")

        s1 = orch.send_steer(task_index=0, instruction="First steer")
        self.assertEqual(s1.seq, 1)
        steers_1 = worker.check_steer_instructions()
        self.assertEqual([s.seq for s in steers_1], [1])
        bucket.events.append({"op": "poll_steer", "seq": 1})
        steer1_obj = json.loads(
            bucket.objects["swarms/trace-sess-1/tasks/task-0/inbox/0001_steer.json"]["data"]
        )
        self.assertEqual(steer1_obj["status"], "pending")
        bucket.events.append({"op": "apply_steer", "seq": 1})
        self.assertTrue(worker.ack_steer_instruction(1))
        steer1_acked = json.loads(
            bucket.objects["swarms/trace-sess-1/tasks/task-0/inbox/0001_steer.json"]["data"]
        )
        self.assertEqual(steer1_acked["status"], "acknowledged")

        s2 = orch.send_steer(task_index=0, instruction="Second steer")
        self.assertEqual(s2.seq, 2)
        steers_2 = worker.check_steer_instructions()
        self.assertEqual([s.seq for s in steers_2], [2])
        bucket.events.append({"op": "poll_steer", "seq": 2})
        bucket.events.append({"op": "apply_steer", "seq": 2})
        self.assertTrue(worker.ack_steer_instruction(2))

        cas_uploads = [
            ev
            for ev in bucket.events
            if ev["op"] == "upload"
            and (
                ev["name"].endswith("_question.json")
                or (ev["name"].endswith("_steer.json") and ev["envelope"]["status"] == "pending")
            )
        ]
        self.assertEqual(len(cas_uploads), 3)
        self.assertTrue(all(ev["if_generation_match"] == 0 for ev in cas_uploads))

        steps = _events_to_tla_steps(bucket.events)
        self.assertEqual(len(steps), 11)
        accepted, output = validate_tla_trace(
            model_dir=MAILBOX_FORMAL_DIR,
            module_name="MailboxProtocol",
            constants=self.BASE_CONSTANTS,
            steps=steps,
        )
        self.assertTrue(accepted, f"Real StorageMessenger trace rejected by TLC:\n{output}")

        # Negative trace 1: SendReply before SendQuestion must be rejected.
        mutated_reply_first = list(steps)
        mutated_reply_first[0], mutated_reply_first[1] = (
            mutated_reply_first[1],
            mutated_reply_first[0],
        )
        bad_reply, _ = validate_tla_trace(
            model_dir=MAILBOX_FORMAL_DIR,
            module_name="MailboxProtocol",
            constants=self.BASE_CONSTANTS,
            steps=mutated_reply_first,
        )
        self.assertFalse(bad_reply, "Out-of-order SendReply before SendQuestion unexpectedly accepted")

        # Negative trace 2: AckSteer before ApplySteer must be rejected.
        mutated_ack_early = list(steps)
        mutated_ack_early[5], mutated_ack_early[6] = (
            mutated_ack_early[6],
            mutated_ack_early[5],
        )
        bad_ack, _ = validate_tla_trace(
            model_dir=MAILBOX_FORMAL_DIR,
            module_name="MailboxProtocol",
            constants=self.BASE_CONSTANTS,
            steps=mutated_ack_early,
        )
        self.assertFalse(bad_ack, "AckSteer before ApplySteer unexpectedly accepted")

        # Negative trace 3: ApplySteer before PollSteer must be rejected.
        mutated_apply_early = list(steps)
        mutated_apply_early[4], mutated_apply_early[5] = (
            mutated_apply_early[5],
            mutated_apply_early[4],
        )
        bad_apply, _ = validate_tla_trace(
            model_dir=MAILBOX_FORMAL_DIR,
            module_name="MailboxProtocol",
            constants=self.BASE_CONSTANTS,
            steps=mutated_apply_early,
        )
        self.assertFalse(bad_apply, "ApplySteer before PollSteer unexpectedly accepted")

    def test_send_steer_and_question_require_cas_precondition_and_retry_on_conflict(self) -> None:
        raw_client = FakeGcsClient()
        raw_bucket = raw_client.bucket("cas-bucket")
        steer_blob = raw_bucket.blob("swarms/cas-sess/tasks/task-0/inbox/0001_steer.json")
        steer_blob.upload_from_string('{"seq": 1, "status": "pending"}', if_generation_match=0)
        with self.assertRaises(PreconditionFailed):
            steer_blob.upload_from_string('{"seq": 1, "status": "pending"}', if_generation_match=0)
        with self.assertRaises(AssertionError):
            steer_blob.upload_from_string('{"seq": 1, "status": "pending"}')

        q_blob = raw_bucket.blob("swarms/cas-sess/tasks/task-0/outbox/0001_question.json")
        q_blob.upload_from_string('{"seq": 1, "status": "pending"}', if_generation_match=0)
        with self.assertRaises(PreconditionFailed):
            q_blob.upload_from_string('{"seq": 1, "status": "pending"}', if_generation_match=0)
        with self.assertRaises(AssertionError):
            q_blob.upload_from_string('{"seq": 1, "status": "pending"}')

        race_client = FakeGcsClient()
        race_bucket = race_client.bucket("race-bucket")
        orch = StorageMessenger(
            bucket_name="race-bucket",
            session_id="race-sess",
            task_index=0,
            is_worker=False,
            storage_client=race_client,
        )

        injected = {"steer": False}

        def inject_concurrent_steer(name: str, _data: str, _igm: int | None) -> None:
            if name.endswith("0001_steer.json") and not injected["steer"]:
                injected["steer"] = True
                race_bucket.blob(name).upload_from_string(
                    json.dumps(
                        {
                            "session_id": "race-sess",
                            "task_index": 0,
                            "seq": 1,
                            "msg_type": "steer",
                            "sender": "orchestrator-b",
                            "recipient": "worker-0",
                            "timestamp": 1.0,
                            "payload": {"instruction": "Concurrent steer 1"},
                            "status": "pending",
                        }
                    ),
                    if_generation_match=0,
                )

        race_bucket.before_upload = inject_concurrent_steer
        delivered = orch.send_steer(task_index=0, instruction="Caller steer after conflict", retry_delay=0.001)
        self.assertEqual(delivered.seq, 2)

        failed_attempts = [
            ev for ev in race_bucket.events if ev["op"] == "upload_precondition_failed"
        ]
        self.assertEqual(len(failed_attempts), 1)
        self.assertEqual(failed_attempts[0]["if_generation_match"], 0)

        steps = _events_to_tla_steps(race_bucket.events)
        self.assertEqual([s["action"] for s in steps], ["SendSteer(1)", "SendSteer(2)"])
        ok, out = validate_tla_trace(
            model_dir=MAILBOX_FORMAL_DIR,
            module_name="MailboxProtocol",
            constants=self.BASE_CONSTANTS,
            steps=steps,
        )
        self.assertTrue(ok, out)

        bad_double_write, _ = validate_tla_trace(
            model_dir=MAILBOX_FORMAL_DIR,
            module_name="MailboxProtocol",
            constants=self.BASE_CONSTANTS,
            steps=[
                {"action": "SendSteer(1)", "post": 'inboxSteer\'[1] = "pending"'},
                {"action": "SendSteer(1)", "post": "steerWrites'[1] = 2"},
            ],
        )
        self.assertFalse(bad_double_write, "UseSteerCAS=TRUE must reject duplicate SendSteer(1)")

    def test_crash_redelivery_ack_no_redelivery_and_question_cas_restart(self) -> None:
        # Scenario A: Unacked steer stays pending and redelivers after restart; acked steer does not redeliver.
        client_ack = FakeGcsClient()
        bucket_ack = client_ack.bucket("ack-bucket")
        orch = StorageMessenger(
            bucket_name="ack-bucket",
            session_id="ack-sess",
            task_index=0,
            is_worker=False,
            storage_client=client_ack,
        )
        worker_a = StorageMessenger(
            bucket_name="ack-bucket",
            session_id="ack-sess",
            task_index=0,
            is_worker=True,
            storage_client=client_ack,
        )
        orch.send_steer(task_index=0, instruction="Critical steer")
        polled_a = worker_a.check_steer_instructions()
        self.assertEqual([s.seq for s in polled_a], [1])
        bucket_ack.events.append({"op": "poll_steer", "seq": 1})
        self.assertEqual(worker_a.check_steer_instructions(), [])

        stored_before_crash = json.loads(
            bucket_ack.objects["swarms/ack-sess/tasks/task-0/inbox/0001_steer.json"]["data"]
        )
        self.assertEqual(stored_before_crash["status"], "pending")

        # Crash before apply; restarted worker redelivers pending steer, applies it, then acks it.
        bucket_ack.events.append({"op": "worker_restart"})
        worker_b = StorageMessenger(
            bucket_name="ack-bucket",
            session_id="ack-sess",
            task_index=0,
            is_worker=True,
            storage_client=client_ack,
        )
        polled_b = worker_b.check_steer_instructions()
        self.assertEqual([s.seq for s in polled_b], [1])
        bucket_ack.events.append({"op": "poll_steer", "seq": 1})
        bucket_ack.events.append({"op": "apply_steer", "seq": 1})
        self.assertTrue(worker_b.ack_steer_instruction(1))

        stored_after_ack = json.loads(
            bucket_ack.objects["swarms/ack-sess/tasks/task-0/inbox/0001_steer.json"]["data"]
        )
        self.assertEqual(stored_after_ack["status"], "acknowledged")

        # Restart after ack must NOT redeliver steer 1.
        worker_c = StorageMessenger(
            bucket_name="ack-bucket",
            session_id="ack-sess",
            task_index=0,
            is_worker=True,
            storage_client=client_ack,
        )
        self.assertEqual(worker_c.check_steer_instructions(), [])

        ack_steps = _events_to_tla_steps(bucket_ack.events)
        ack_ok, ack_out = validate_tla_trace(
            model_dir=MAILBOX_FORMAL_DIR,
            module_name="MailboxProtocol",
            constants=self.BASE_CONSTANTS,
            steps=ack_steps,
        )
        self.assertTrue(ack_ok, ack_out)

        early_ack_rejected, _ = validate_tla_trace(
            model_dir=MAILBOX_FORMAL_DIR,
            module_name="MailboxProtocol",
            constants=dict(self.BASE_CONSTANTS, EarlyAckBeforeApply=True),
            steps=ack_steps,
        )
        self.assertFalse(early_ack_rejected, "EarlyAckBeforeApply=TRUE must reject read-only poll trace")

        # Scenario B: Restart with failing outbox list_blobs advances via CAS retry to seq 2 without overwriting seq 1.
        client_q = FakeGcsClient()
        bucket_q = client_q.bucket("q-bucket")
        w1 = StorageMessenger(
            bucket_name="q-bucket",
            session_id="q-sess",
            task_index=0,
            is_worker=True,
            storage_client=client_q,
        )
        q_first = w1.send_question("Original question", retry_delay=0.001)
        self.assertEqual(q_first.seq, 1)

        def fail_list_blobs(_prefix: str) -> None:
            raise RuntimeError("transient GCS list failure on restart")

        bucket_q.on_list_blobs = fail_list_blobs
        bucket_q.events.append({"op": "worker_restart"})
        w2 = StorageMessenger(
            bucket_name="q-bucket",
            session_id="q-sess",
            task_index=0,
            is_worker=True,
            storage_client=client_q,
        )
        q_second = w2.send_question("Second question", retry_delay=0.001)
        self.assertEqual(q_second.seq, 2)

        q1_stored = json.loads(
            bucket_q.objects["swarms/q-sess/tasks/task-0/outbox/0001_question.json"]["data"]
        )
        q2_stored = json.loads(
            bucket_q.objects["swarms/q-sess/tasks/task-0/outbox/0002_question.json"]["data"]
        )
        self.assertEqual(q1_stored["payload"]["question"], "Original question")
        self.assertEqual(q2_stored["payload"]["question"], "Second question")

        q_conflicts = [
            ev for ev in bucket_q.events if ev["op"] == "upload_precondition_failed"
        ]
        self.assertEqual(len(q_conflicts), 1)
        self.assertEqual(q_conflicts[0]["if_generation_match"], 0)

        q_steps = _events_to_tla_steps(bucket_q.events)
        q_ok, q_out = validate_tla_trace(
            model_dir=MAILBOX_FORMAL_DIR,
            module_name="MailboxProtocol",
            constants=self.BASE_CONSTANTS,
            steps=q_steps,
        )
        self.assertTrue(q_ok, q_out)

        overwrite_rejected, _ = validate_tla_trace(
            model_dir=MAILBOX_FORMAL_DIR,
            module_name="MailboxProtocol",
            constants=self.BASE_CONSTANTS,
            steps=[
                {"action": "SendQuestion", "post": 'workerQSeq\' = 1 /\\ outboxQ\'[1] = "pending"'},
                {"action": "WorkerRestart", "post": "seenSteers' = {} /\\ workerQSeq' = 0"},
                {"action": "SendQuestion", "post": "workerQSeq' = 1 /\\ qWrites'[1] = 2"},
            ],
        )
        self.assertFalse(overwrite_rejected, "UseQuestionCAS=TRUE must reject question overwrite")

    def test_empty_trace_rejected_non_vacuously(self) -> None:
        with self.assertRaisesRegex(ValueError, "non-empty"):
            validate_tla_trace(
                model_dir=MAILBOX_FORMAL_DIR,
                module_name="MailboxProtocol",
                constants=self.BASE_CONSTANTS,
                steps=[],
            )


if __name__ == "__main__":
    unittest.main()
