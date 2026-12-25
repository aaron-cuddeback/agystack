#!/usr/bin/env python3
import asyncio
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills" / "cloud-swarm" / "scripts"))

from storage_messenger import (
    MailboxEnvelope,
    MessageStatus,
    MessageType,
    StorageMessenger,
)
from cloud_worker import create_ask_orchestrator_tool
from cloud_dispatch import (
    handle_mailbox_list,
    handle_mailbox_reply,
    handle_mailbox_steer,
)


class TestStorageMessenger(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.storage_root = Path(self.temp_dir.name)
        self.bucket_name = "test-swarm-bucket"
        self.session_id = "test-session-001"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_envelope_serialization_and_deserialization(self):
        envelope = MailboxEnvelope(
            session_id="session-xyz",
            task_index=3,
            seq=7,
            msg_type=MessageType.QUESTION,
            sender="worker-3",
            recipient="orchestrator",
            timestamp=1725500000.0,
            payload={"question": "Should I refactor auth v1?", "context": "14 callers"},
            status=MessageStatus.PENDING,
            reply_to_seq=None,
        )

        d = envelope.to_dict()
        self.assertEqual(d["session_id"], "session-xyz")
        self.assertEqual(d["task_index"], 3)
        self.assertEqual(d["seq"], 7)
        self.assertEqual(d["msg_type"], "question")
        self.assertEqual(d["status"], "pending")
        self.assertEqual(d["payload"]["question"], "Should I refactor auth v1?")

        json_str = envelope.to_json()
        restored = MailboxEnvelope.from_json(json_str)
        self.assertEqual(restored.session_id, envelope.session_id)
        self.assertEqual(restored.task_index, envelope.task_index)
        self.assertEqual(restored.seq, envelope.seq)
        self.assertEqual(restored.msg_type, MessageType.QUESTION)
        self.assertEqual(restored.status, MessageStatus.PENDING)
        self.assertEqual(restored.payload, envelope.payload)

    def test_monotonic_sequence_numbers(self):
        worker_messenger = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=1,
            is_worker=True,
            local_dir=self.storage_root,
        )

        q1 = worker_messenger.send_question("Question 1")
        self.assertEqual(q1.seq, 1)

        q2 = worker_messenger.send_question("Question 2")
        self.assertEqual(q2.seq, 2)

        q3 = worker_messenger.send_question("Question 3")
        self.assertEqual(q3.seq, 3)

        expected_q1_path = (
            self.storage_root
            / self.bucket_name
            / "swarms"
            / self.session_id
            / "tasks"
            / "task-1"
            / "outbox"
            / "0001_question.json"
        )
        self.assertTrue(expected_q1_path.is_file())

    def test_question_send_and_wait_reply_success(self):
        worker_messenger = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=2,
            is_worker=True,
            local_dir=self.storage_root,
        )
        orchestrator_messenger = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            is_worker=False,
            local_dir=self.storage_root,
        )

        q_env = worker_messenger.send_question("Need approval to delete old API")
        self.assertEqual(q_env.seq, 1)

        # Orchestrator sends reply
        reply_env = orchestrator_messenger.send_reply(
            task_index=2,
            seq=q_env.seq,
            reply_text="Approved. Proceed with deletion.",
        )
        self.assertEqual(reply_env.reply_to_seq, 1)

        # Worker waits and gets reply
        received_reply = worker_messenger.wait_for_reply(seq=1, timeout_seconds=2.0, poll_interval=0.01)
        self.assertEqual(received_reply, "Approved. Proceed with deletion.")

    def test_wait_reply_timeout(self):
        worker_messenger = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=4,
            is_worker=True,
            local_dir=self.storage_root,
        )

        worker_messenger.send_question("Unanswered question")
        received_reply = worker_messenger.wait_for_reply(seq=1, timeout_seconds=0.05, poll_interval=0.01)
        self.assertIsNone(received_reply)

    def test_create_ask_orchestrator_tool_success(self):
        worker_messenger = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=0,
            is_worker=True,
            local_dir=self.storage_root,
        )
        orchestrator_messenger = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            is_worker=False,
            local_dir=self.storage_root,
        )

        tool = create_ask_orchestrator_tool(worker_messenger, task_index=0, timeout_seconds=2.0)

        # Simulate async reply
        orchestrator_messenger.send_reply(task_index=0, seq=1, reply_text="Use schema v2.")

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            ans = asyncio.run(tool("Which schema should I use?"))
            self.assertEqual(ans, "Use schema v2.")
            output = mock_out.getvalue()
            self.assertIn("WAITING_FOR_ORCHESTRATOR", output)
            self.assertIn("ORCHESTRATOR_REPLY_RECEIVED", output)

    def test_create_ask_orchestrator_tool_timeout(self):
        worker_messenger = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=0,
            is_worker=True,
            local_dir=self.storage_root,
        )

        tool = create_ask_orchestrator_tool(worker_messenger, task_index=0, timeout_seconds=0.05)

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            ans = asyncio.run(tool("Is anyone there?"))
            self.assertIn("Orchestrator did not respond within timeout", ans)
            output = mock_out.getvalue()
            self.assertIn("ORCHESTRATOR_TIMEOUT", output)

    def test_steer_queuing_and_retrieval(self):
        worker_messenger = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=3,
            is_worker=True,
            local_dir=self.storage_root,
        )
        orchestrator_messenger = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            is_worker=False,
            local_dir=self.storage_root,
        )

        # Send two steering instructions
        orchestrator_messenger.send_steer(task_index=3, instruction="Fix unit tests first.")
        orchestrator_messenger.send_steer(task_index=3, instruction="Do not modify Cargo.lock.")

        # Worker retrieves steer instructions (read-only on storage)
        steer_msgs = worker_messenger.check_steer_instructions()
        self.assertEqual(len(steer_msgs), 2)
        self.assertEqual(steer_msgs[0].payload["instruction"], "Fix unit tests first.")
        self.assertEqual(steer_msgs[1].payload["instruction"], "Do not modify Cargo.lock.")

        inbox_dir = (
            self.storage_root
            / self.bucket_name
            / "swarms"
            / self.session_id
            / "tasks"
            / "task-3"
            / "inbox"
        )
        for seq_num in (1, 2):
            raw = json.loads((inbox_dir / f"{seq_num:04d}_steer.json").read_text(encoding="utf-8"))
            self.assertEqual(raw["status"], "pending")

        # Second check on the same live worker returns empty (in-memory deduplication)
        steer_msgs_2 = worker_messenger.check_steer_instructions()
        self.assertEqual(len(steer_msgs_2), 0)

        # Restarted worker before ack redelivers unacked pending steers
        restarted_unacked = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=3,
            is_worker=True,
            local_dir=self.storage_root,
        )
        redelivered = restarted_unacked.check_steer_instructions()
        self.assertEqual([m.seq for m in redelivered], [1, 2])

        # Acknowledge after apply persists acknowledged status and prevents redelivery across restarts
        self.assertTrue(restarted_unacked.ack_steer_instruction(1))
        self.assertTrue(restarted_unacked.ack_steer_instruction(2))
        self.assertTrue(restarted_unacked.ack_steer_instruction(2))
        self.assertFalse(restarted_unacked.ack_steer_instruction(999))
        for seq_num in (1, 2):
            raw = json.loads((inbox_dir / f"{seq_num:04d}_steer.json").read_text(encoding="utf-8"))
            self.assertEqual(raw["status"], "acknowledged")

        restarted_acked = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=3,
            is_worker=True,
            local_dir=self.storage_root,
        )
        self.assertEqual(restarted_acked.check_steer_instructions(), [])

        # Adding a third steer instruction returns only the third
        orchestrator_messenger.send_steer(task_index=3, instruction="Run integration tests.")
        steer_msgs_3 = restarted_acked.check_steer_instructions()
        self.assertEqual(len(steer_msgs_3), 1)
        self.assertEqual(steer_msgs_3[0].payload["instruction"], "Run integration tests.")

    def test_send_question_cas_retry_and_local_blob_precondition(self):
        from storage_messenger import PreconditionFailed

        local_worker = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=7,
            is_worker=True,
            local_dir=self.storage_root,
        )
        q1_local = local_worker.send_question("Original local question")
        self.assertEqual(q1_local.seq, 1)

        q1_blob = local_worker.bucket.blob(local_worker._outbox_question_path(7, 1))
        with self.assertRaises(FileExistsError):
            q1_blob.upload_from_string("{}", if_generation_match=0)

        with patch.object(
            local_worker.bucket,
            "list_blobs",
            side_effect=RuntimeError("list failure on restart"),
        ):
            restarted_local = StorageMessenger(
                bucket_name=self.bucket_name,
                session_id=self.session_id,
                task_index=7,
                is_worker=True,
                local_dir=self.storage_root,
            )
            with patch.object(
                restarted_local.bucket,
                "list_blobs",
                side_effect=RuntimeError("list failure on send"),
            ):
                q2_local = restarted_local.send_question("Second local question", retry_delay=0.001)

        self.assertEqual(q2_local.seq, 2)
        self.assertEqual(json.loads(q1_blob.download_as_text())["payload"]["question"], "Original local question")

        objects = {}
        upload_calls = []

        class CasBlob:
            def __init__(self, name: str):
                self.name = name

            def exists(self) -> bool:
                return self.name in objects

            def upload_from_string(
                self,
                data: str,
                content_type: str = "application/json",
                if_generation_match=None,
            ) -> None:
                upload_calls.append((self.name, if_generation_match))
                if if_generation_match == 0 and self.name in objects:
                    raise PreconditionFailed(f"412 exists: {self.name}")
                objects[self.name] = data

            def download_as_text(self) -> str:
                return objects[self.name]

        class CasBucket:
            def __init__(self):
                self.fail_list = False

            def blob(self, name: str) -> CasBlob:
                return CasBlob(name)

            def list_blobs(self, prefix: str = ""):
                if self.fail_list:
                    raise RuntimeError("transient list_blobs outage")
                return [CasBlob(k) for k in sorted(objects) if k.startswith(prefix)]

        cas_bucket = CasBucket()
        cas_client = MagicMock()
        cas_client.bucket.return_value = cas_bucket

        w1 = StorageMessenger(
            bucket_name="cas-bkt",
            session_id="cas-sess",
            task_index=0,
            is_worker=True,
            storage_client=cas_client,
        )
        first = w1.send_question("First question", retry_delay=0.001)
        self.assertEqual(first.seq, 1)

        cas_bucket.fail_list = True
        w2 = StorageMessenger(
            bucket_name="cas-bkt",
            session_id="cas-sess",
            task_index=0,
            is_worker=True,
            storage_client=cas_client,
        )
        second = w2.send_question("Second question after restart", retry_delay=0.001)
        self.assertEqual(second.seq, 2)
        self.assertTrue(all(igm == 0 for _, igm in upload_calls))
        q1_saved = json.loads(objects["swarms/cas-sess/tasks/task-0/outbox/0001_question.json"])
        q2_saved = json.loads(objects["swarms/cas-sess/tasks/task-0/outbox/0002_question.json"])
        self.assertEqual(q1_saved["payload"]["question"], "First question")
        self.assertEqual(q2_saved["payload"]["question"], "Second question after restart")

    def test_list_pending_questions(self):
        w0 = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=0,
            is_worker=True,
            local_dir=self.storage_root,
        )
        w1 = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=1,
            is_worker=True,
            local_dir=self.storage_root,
        )
        orchestrator = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            is_worker=False,
            local_dir=self.storage_root,
        )

        w0.send_question("Question from task 0")
        w1.send_question("Question from task 1")

        pending = orchestrator.list_pending_questions()
        self.assertEqual(len(pending), 2)

        # Answer task 0's question
        orchestrator.send_reply(task_index=0, seq=1, reply_text="Answer to task 0")

        # Now only task 1 is pending
        pending_after = orchestrator.list_pending_questions()
        self.assertEqual(len(pending_after), 1)
        self.assertEqual(pending_after[0].task_index, 1)

    def test_cli_handle_mailbox_list(self):
        worker = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=2,
            is_worker=True,
            local_dir=self.storage_root,
        )
        worker.send_question("Test question from task 2")

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            pending = handle_mailbox_list(
                session_id=self.session_id,
                bucket_name=self.bucket_name,
                messenger=StorageMessenger(
                    bucket_name=self.bucket_name,
                    session_id=self.session_id,
                    is_worker=False,
                    local_dir=self.storage_root,
                ),
            )
            self.assertEqual(len(pending), 1)
            self.assertIn("Test question from task 2", mock_out.getvalue())

    def test_cli_handle_mailbox_reply(self):
        worker = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=5,
            is_worker=True,
            local_dir=self.storage_root,
        )
        worker.send_question("Pending approval")

        orch_messenger = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            is_worker=False,
            local_dir=self.storage_root,
        )

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            env = handle_mailbox_reply(
                task_index=5,
                seq=1,
                text="Approved for merge",
                session_id=self.session_id,
                bucket_name=self.bucket_name,
                messenger=orch_messenger,
            )
            self.assertEqual(env.payload["reply"], "Approved for merge")
            self.assertIn("Reply sent to task 5", mock_out.getvalue())

        reply = worker.wait_for_reply(seq=1, timeout_seconds=1.0, poll_interval=0.01)
        self.assertEqual(reply, "Approved for merge")

    def test_cli_handle_mailbox_steer(self):
        worker = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=1,
            is_worker=True,
            local_dir=self.storage_root,
        )
        orch_messenger = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            is_worker=False,
            local_dir=self.storage_root,
        )

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            env = handle_mailbox_steer(
                task_index=1,
                text="Focus on latency reduction",
                session_id=self.session_id,
                bucket_name=self.bucket_name,
                messenger=orch_messenger,
            )
            self.assertEqual(env.payload["instruction"], "Focus on latency reduction")
            self.assertIn("Steer instruction sent to task 1", mock_out.getvalue())

        steers = worker.check_steer_instructions()
        self.assertEqual(len(steers), 1)
        self.assertEqual(steers[0].payload["instruction"], "Focus on latency reduction")

    def test_mock_gcs_storage_client(self):
        mock_client = MagicMock()
        mock_bucket = MagicMock()
        mock_blob = MagicMock()

        mock_client.bucket.return_value = mock_bucket
        mock_bucket.blob.return_value = mock_blob
        mock_blob.exists.return_value = True
        mock_blob.download_as_text.return_value = json.dumps({
            "session_id": "mock-sess",
            "task_index": 0,
            "seq": 1,
            "msg_type": "reply",
            "sender": "orchestrator",
            "recipient": "worker-0",
            "timestamp": time.time(),
            "payload": {"reply": "Mock reply"},
            "status": "pending",
        })

        messenger = StorageMessenger(
            bucket_name="gcp-bucket",
            session_id="mock-sess",
            task_index=0,
            is_worker=True,
            storage_client=mock_client,
        )

        reply = messenger.wait_for_reply(seq=1, timeout_seconds=1.0, poll_interval=0.01)
        self.assertEqual(reply, "Mock reply")
        mock_client.bucket.assert_called_with("gcp-bucket")

    def test_max_seq_in_dir_direct_children_only_and_cas_never_stripped(self):
        class FakeBlob:
            def __init__(self, name: str):
                self.name = name

        client = MagicMock()
        bucket = MagicMock()
        client.bucket.return_value = bucket
        worker = StorageMessenger(
            bucket_name="bkt",
            session_id="sess",
            task_index=0,
            is_worker=True,
            storage_client=client,
        )
        prefix = f"{worker._session_prefix()}/tasks/task-0/outbox/"
        bucket.list_blobs.return_value = [
            FakeBlob(f"{prefix}0002_question.json"),
            FakeBlob(f"{prefix}nested/0099_question.json"),
            FakeBlob(f"{prefix}0088_question.json.bak"),
            FakeBlob(f"{prefix}notes_0077_question.json"),
            FakeBlob("other/tasks/task-0/outbox/0066_question.json"),
        ]
        self.assertEqual(worker._max_seq_in_dir(0, "outbox", "_question.json"), 2)

        with self.assertRaises(ValueError):
            worker.send_question("bad retries", max_retries=-1)
        with self.assertRaises(ValueError):
            worker.send_steer(0, "bad retries", max_retries=-1)

        strict_blob = MagicMock()

        def upload_no_cas(data: str, content_type: str = "application/json") -> None:
            raise AssertionError("CAS must not be stripped")

        strict_blob.upload_from_string = upload_no_cas
        bucket.blob.return_value = strict_blob
        bucket.list_blobs.return_value = []
        with self.assertRaises(TypeError):
            worker.send_question("requires cas")
        with self.assertRaises(TypeError):
            worker.send_steer(0, "requires cas")

    def test_ack_retries_exists_and_download_and_pending_ack_recovers_on_poll(self):
        import io
        import urllib.error
        from storage_messenger import PreconditionFailed, _GcsRestBlob

        rest_blob = _GcsRestBlob("bkt", "swarms/s/tasks/task-0/inbox/0001_steer.json", "tok")

        def raise_404(*_args, **_kwargs):
            raise urllib.error.HTTPError("https://example.test", 404, "Not Found", {}, io.BytesIO(b""))

        with patch("storage_messenger._urlopen_no_redirect", side_effect=raise_404):
            self.assertFalse(rest_blob.exists())

        def raise_500(*_args, **_kwargs):
            raise urllib.error.HTTPError("https://example.test", 500, "Server Error", {}, io.BytesIO(b""))

        with patch("storage_messenger._urlopen_no_redirect", side_effect=raise_500):
            with self.assertRaises(urllib.error.HTTPError):
                rest_blob.exists()

        orch = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=2,
            is_worker=False,
            local_dir=self.storage_root,
        )
        orch.send_steer(task_index=2, instruction="Check edge case")
        worker = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=2,
            is_worker=True,
            local_dir=self.storage_root,
        )
        steers = worker.check_steer_instructions()
        self.assertEqual([s.seq for s in steers], [1])

        real_blob = worker.bucket.blob(worker._inbox_steer_path(2, 1))
        attempts = {"exists": 0, "download": 0}
        orig_exists = real_blob.exists
        orig_download = real_blob.download_as_text

        def flaky_exists() -> bool:
            attempts["exists"] += 1
            if attempts["exists"] == 1:
                raise TimeoutError("transient exists timeout")
            return orig_exists()

        def flaky_download() -> str:
            attempts["download"] += 1
            if attempts["download"] == 1:
                raise TimeoutError("transient download timeout")
            return orig_download()

        real_blob.exists = flaky_exists
        real_blob.download_as_text = flaky_download
        with patch.object(worker.bucket, "blob", return_value=real_blob):
            self.assertTrue(worker.ack_steer_instruction(1))
        self.assertEqual(attempts, {"exists": 3, "download": 2})

        orch.send_steer(task_index=2, instruction="Retry ack on poll")
        steers_2 = worker.check_steer_instructions()
        self.assertEqual([s.seq for s in steers_2], [2])

        with patch.object(worker.bucket, "blob") as mock_blob_fn:
            failing_blob = MagicMock()
            failing_blob.exists.side_effect = TimeoutError("persistent read outage")
            mock_blob_fn.return_value = failing_blob
            self.assertFalse(worker.ack_steer_instruction(2))
        self.assertEqual(worker._pending_ack_steer_seqs, {2})

        self.assertEqual(worker.check_steer_instructions(), [])
        self.assertEqual(worker._pending_ack_steer_seqs, set())
        steer2_disk = json.loads(
            worker.bucket.blob(worker._inbox_steer_path(2, 2)).download_as_text()
        )
        self.assertEqual(steer2_disk["status"], "acknowledged")

        orch.send_steer(task_index=2, instruction="Release unapplied")
        steers_3 = worker.check_steer_instructions()
        self.assertEqual([s.seq for s in steers_3], [3])
        worker.release_unapplied_steers([3])
        self.assertEqual([s.seq for s in worker.check_steer_instructions()], [3])

    def test_send_question_no_quadratic_list_blobs_retry_amplification(self):
        from storage_messenger import PreconditionFailed

        objects = {
            "swarms/amp-sess/tasks/task-0/outbox/0001_question.json": json.dumps(
                {"seq": 1, "status": "pending", "payload": {"question": "existing"}}
            )
        }
        list_calls = {"count": 0}

        class AmpBlob:
            def __init__(self, name: str):
                self.name = name

            def upload_from_string(
                self,
                data: str,
                content_type: str = "application/json",
                if_generation_match=None,
            ) -> None:
                if if_generation_match == 0 and self.name in objects:
                    raise PreconditionFailed("412 exists")
                objects[self.name] = data

        class AmpBucket:
            def blob(self, name: str) -> AmpBlob:
                return AmpBlob(name)

            def list_blobs(self, prefix: str = ""):
                list_calls["count"] += 1
                raise TimeoutError("persistent list timeout")

        client = MagicMock()
        client.bucket.return_value = AmpBucket()
        worker = StorageMessenger(
            bucket_name="amp-bkt",
            session_id="amp-sess",
            task_index=0,
            is_worker=True,
            storage_client=client,
        )
        list_calls["count"] = 0
        q2 = worker.send_question("Second question", max_retries=2, retry_delay=0.001)
        self.assertEqual(q2.seq, 2)
        self.assertEqual(list_calls["count"], 4)

    def test_send_question_retry_after_commit_is_idempotent_and_real_collision_advances(self):
        from storage_messenger import PreconditionFailed

        objects: dict[str, str] = {}
        state = {"drop_after_commit": True, "inject_concurrent": False}

        class CommitFailBlob:
            def __init__(self, name: str):
                self.name = name

            def exists(self) -> bool:
                return self.name in objects

            def upload_from_string(
                self,
                data: str,
                content_type: str = "application/json",
                if_generation_match=None,
            ) -> None:
                if state["inject_concurrent"] and self.name.endswith("0001_question.json"):
                    state["inject_concurrent"] = False
                    objects[self.name] = json.dumps(
                        {
                            "session_id": "idemp-q-sess-2",
                            "task_index": 0,
                            "seq": 1,
                            "msg_type": "question",
                            "sender": "worker-other",
                            "recipient": "orchestrator",
                            "timestamp": 100.0,
                            "payload": {"question": "Concurrent question", "context": ""},
                            "status": "pending",
                        }
                    )
                if if_generation_match == 0 and self.name in objects:
                    raise PreconditionFailed(f"412 exists: {self.name}")
                objects[self.name] = data
                if state["drop_after_commit"] and self.name.endswith("0001_question.json"):
                    state["drop_after_commit"] = False
                    raise TimeoutError("transport drop after server commit")

            def download_as_text(self) -> str:
                return objects[self.name]

        class CommitFailBucket:
            def blob(self, name: str) -> CommitFailBlob:
                return CommitFailBlob(name)

            def list_blobs(self, prefix: str = ""):
                return [CommitFailBlob(k) for k in sorted(objects) if k.startswith(prefix)]

        client = MagicMock()
        client.bucket.return_value = CommitFailBucket()
        worker = StorageMessenger(
            bucket_name="idemp-bkt",
            session_id="idemp-q-sess",
            task_index=0,
            is_worker=True,
            storage_client=client,
        )

        q1 = worker.send_question("Proceed with deploy?", context="prod", max_retries=3, retry_delay=0.001)
        self.assertEqual(q1.seq, 1)
        self.assertEqual(q1.payload, {"question": "Proceed with deploy?", "context": "prod"})
        self.assertEqual(worker._current_question_seq, 1)
        self.assertEqual(
            sorted(objects),
            ["swarms/idemp-q-sess/tasks/task-0/outbox/0001_question.json"],
        )

        q2 = worker.send_question("Follow-up question", max_retries=3, retry_delay=0.001)
        self.assertEqual(q2.seq, 2)

        objects.clear()
        state["drop_after_commit"] = False
        state["inject_concurrent"] = True
        worker_race = StorageMessenger(
            bucket_name="idemp-bkt",
            session_id="idemp-q-sess-2",
            task_index=0,
            is_worker=True,
            storage_client=client,
        )
        raced = worker_race.send_question("Caller question", max_retries=3, retry_delay=0.001)
        self.assertEqual(raced.seq, 2)
        self.assertEqual(
            json.loads(objects["swarms/idemp-q-sess-2/tasks/task-0/outbox/0001_question.json"])["payload"][
                "question"
            ],
            "Concurrent question",
        )
        self.assertEqual(
            json.loads(objects["swarms/idemp-q-sess-2/tasks/task-0/outbox/0002_question.json"])["payload"][
                "question"
            ],
            "Caller question",
        )

    def test_send_steer_retry_after_commit_is_idempotent_and_real_collision_advances(self):
        from storage_messenger import PreconditionFailed

        objects: dict[str, str] = {}
        state = {"drop_after_commit": True, "inject_concurrent": False}

        class SteerCommitFailBlob:
            def __init__(self, name: str):
                self.name = name

            def exists(self) -> bool:
                return self.name in objects

            def upload_from_string(
                self,
                data: str,
                content_type: str = "application/json",
                if_generation_match=None,
            ) -> None:
                if state["inject_concurrent"] and self.name.endswith("0001_steer.json"):
                    state["inject_concurrent"] = False
                    objects[self.name] = json.dumps(
                        {
                            "session_id": "idemp-s-sess-2",
                            "task_index": 0,
                            "seq": 1,
                            "msg_type": "steer",
                            "sender": "orchestrator-other",
                            "recipient": "worker-0",
                            "timestamp": 100.0,
                            "payload": {"instruction": "Concurrent steer", "text": "Concurrent steer"},
                            "status": "pending",
                        }
                    )
                if if_generation_match == 0 and self.name in objects:
                    raise PreconditionFailed(f"412 exists: {self.name}")
                objects[self.name] = data
                if state["drop_after_commit"] and self.name.endswith("0001_steer.json"):
                    state["drop_after_commit"] = False
                    raise TimeoutError("transport drop after steer commit")

            def download_as_text(self) -> str:
                return objects[self.name]

        class SteerCommitFailBucket:
            def blob(self, name: str) -> SteerCommitFailBlob:
                return SteerCommitFailBlob(name)

            def list_blobs(self, prefix: str = ""):
                return [SteerCommitFailBlob(k) for k in sorted(objects) if k.startswith(prefix)]

        client = MagicMock()
        client.bucket.return_value = SteerCommitFailBucket()
        orch = StorageMessenger(
            bucket_name="idemp-s-bkt",
            session_id="idemp-s-sess",
            task_index=0,
            is_worker=False,
            storage_client=client,
        )

        s1 = orch.send_steer(0, "Hold deploy", max_retries=3, retry_delay=0.001)
        self.assertEqual(s1.seq, 1)
        self.assertEqual(s1.payload, {"instruction": "Hold deploy", "text": "Hold deploy"})
        self.assertEqual(
            sorted(objects),
            ["swarms/idemp-s-sess/tasks/task-0/inbox/0001_steer.json"],
        )

        objects.clear()
        state["drop_after_commit"] = False
        state["inject_concurrent"] = True
        orch_race = StorageMessenger(
            bucket_name="idemp-s-bkt",
            session_id="idemp-s-sess-2",
            task_index=0,
            is_worker=False,
            storage_client=client,
        )
        raced = orch_race.send_steer(0, "Caller steer", max_retries=3, retry_delay=0.001)
        self.assertEqual(raced.seq, 2)
        self.assertEqual(
            json.loads(objects["swarms/idemp-s-sess-2/tasks/task-0/inbox/0001_steer.json"])["payload"][
                "instruction"
            ],
            "Concurrent steer",
        )
        self.assertEqual(
            json.loads(objects["swarms/idemp-s-sess-2/tasks/task-0/inbox/0002_steer.json"])["payload"][
                "instruction"
            ],
            "Caller steer",
        )

    def test_list_pending_questions_retries_transient_exists_and_download_errors(self):
        import urllib.error
        from storage_messenger import _GcsRestBlob

        worker = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            task_index=0,
            is_worker=True,
            local_dir=self.storage_root,
        )
        orch = StorageMessenger(
            bucket_name=self.bucket_name,
            session_id=self.session_id,
            is_worker=False,
            local_dir=self.storage_root,
        )
        q1 = worker.send_question("Need retry resilience")

        q_path = worker._outbox_question_path(0, q1.seq)
        reply_path = worker._inbox_reply_path(0, q1.seq)
        real_q_blob = orch.bucket.blob(q_path)
        real_reply_blob = orch.bucket.blob(reply_path)

        attempts = {"q_download": 0, "reply_exists": 0}
        orig_q_download = real_q_blob.download_as_text
        orig_reply_exists = real_reply_blob.exists

        def flaky_q_download() -> str:
            attempts["q_download"] += 1
            if attempts["q_download"] == 1:
                raise TimeoutError("transient question download timeout")
            return orig_q_download()

        def flaky_reply_exists() -> bool:
            attempts["reply_exists"] += 1
            if attempts["reply_exists"] == 1:
                raise TimeoutError("transient reply exists timeout")
            return orig_reply_exists()

        real_q_blob.download_as_text = flaky_q_download
        real_reply_blob.exists = flaky_reply_exists

        with (
            patch.object(orch.bucket, "list_blobs", return_value=[real_q_blob]),
            patch.object(orch.bucket, "blob", return_value=real_reply_blob),
        ):
            pending = orch.list_pending_questions()

        self.assertEqual([q.seq for q in pending], [1])
        self.assertEqual(pending[0].payload["question"], "Need retry resilience")
        self.assertEqual(attempts, {"q_download": 2, "reply_exists": 2})

        rest_reply_blob = _GcsRestBlob(self.bucket_name, reply_path, "tok")
        http_calls = {"count": 0}

        def flaky_rest_exists(*_args, **_kwargs):
            http_calls["count"] += 1
            if http_calls["count"] <= 2:
                raise urllib.error.HTTPError(
                    "https://example.test", 503, "Service Unavailable", {}, io.BytesIO(b"")
                )
            raise urllib.error.HTTPError(
                "https://example.test", 404, "Not Found", {}, io.BytesIO(b"")
            )

        with (
            patch("storage_messenger._urlopen_no_redirect", side_effect=flaky_rest_exists),
            patch.object(orch.bucket, "blob", return_value=rest_reply_blob),
        ):
            pending_rest = orch.list_pending_questions()

        self.assertEqual([q.seq for q in pending_rest], [1])
        self.assertEqual(http_calls["count"], 3)

        iter_calls = {"count": 0}

        def flaky_lazy_list_blobs(*_args, **_kwargs):
            iter_calls["count"] += 1
            call_num = iter_calls["count"]

            def _gen():
                if call_num == 1:
                    raise TimeoutError("transient lazy pagination timeout")
                yield real_q_blob

            return _gen()

        real_q_blob.download_as_text = orig_q_download
        real_reply_blob.exists = orig_reply_exists
        with (
            patch.object(orch.bucket, "list_blobs", side_effect=flaky_lazy_list_blobs),
            patch.object(orch.bucket, "blob", return_value=real_reply_blob),
        ):
            pending_lazy = orch.list_pending_questions()

        self.assertEqual([q.seq for q in pending_lazy], [1])
        self.assertEqual(iter_calls["count"], 2)

        def always_failing_lazy_list_blobs(*_args, **_kwargs):
            def _gen():
                raise TimeoutError("persistent pagination timeout")
                yield real_q_blob  # pragma: no cover

            return _gen()

        with patch.object(orch.bucket, "list_blobs", side_effect=always_failing_lazy_list_blobs):
            self.assertEqual(orch.list_pending_questions(), [])

    def test_gcs_rest_list_blobs_pagination_and_wait_for_reply_cas_and_ack_warning(self):
        from storage_messenger import _GcsRestClient

        requested_urls: list[str] = []

        def fake_urlopen(req, timeout=15):
            requested_urls.append(req.full_url)
            resp = MagicMock()
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            resp.status = 200
            if "pageToken=tok-page-2" in req.full_url:
                resp.read.return_value = json.dumps(
                    {
                        "items": [
                            {"name": "swarms/s1/tasks/task-0/outbox/0002_question.json", "generation": "22"}
                        ]
                    }
                ).encode("utf-8")
            else:
                resp.read.return_value = json.dumps(
                    {
                        "items": [
                            {"name": "swarms/s1/tasks/task-0/outbox/0001_question.json", "generation": "11"}
                        ],
                        "nextPageToken": "tok-page-2",
                    }
                ).encode("utf-8")
            return resp

        with patch("storage_messenger._urlopen_no_redirect", side_effect=fake_urlopen):
            client = _GcsRestClient("tok-123")
            blobs = client.bucket("bkt").list_blobs("swarms/s1/")

        self.assertEqual(len(requested_urls), 2)
        self.assertIn("pageToken=tok-page-2", requested_urls[1])
        self.assertEqual(
            [b.name for b in blobs],
            [
                "swarms/s1/tasks/task-0/outbox/0001_question.json",
                "swarms/s1/tasks/task-0/outbox/0002_question.json",
            ],
        )
        self.assertEqual([b.generation for b in blobs], [11, 22])

        # wait_for_reply passes if_generation_match when generation is present and logs stderr warning on ACK failure
        reply_payload = json.dumps(
            {
                "session_id": "cas-reply-sess",
                "task_index": 0,
                "seq": 1,
                "msg_type": "reply",
                "sender": "orchestrator",
                "recipient": "worker-0",
                "timestamp": time.time(),
                "payload": {"reply": "Proceed safely"},
                "status": "pending",
            }
        )
        ack_calls = []

        cas_blob = MagicMock()
        cas_blob.generation = 77
        cas_blob.exists.return_value = True
        cas_blob.download_as_text.return_value = reply_payload
        cas_blob.upload_from_string.side_effect = lambda data, **kw: ack_calls.append(kw)

        cas_bucket = MagicMock()
        cas_bucket.blob.return_value = cas_blob
        cas_client = MagicMock()
        cas_client.bucket.return_value = cas_bucket

        worker = StorageMessenger(
            bucket_name="bkt",
            session_id="cas-reply-sess",
            task_index=0,
            is_worker=True,
            storage_client=cas_client,
        )
        self.assertEqual(
            worker.wait_for_reply(seq=1, timeout_seconds=1.0, poll_interval=0.01),
            "Proceed safely",
        )
        self.assertEqual(ack_calls, [{"content_type": "application/json", "if_generation_match": 77}])

        cas_blob.upload_from_string.side_effect = RuntimeError("412 precondition failed")
        err_buf = io.StringIO()
        with patch("sys.stderr", err_buf):
            self.assertEqual(
                worker.wait_for_reply(seq=1, timeout_seconds=1.0, poll_interval=0.01),
                "Proceed safely",
            )
        self.assertIn("Warning: Failed to acknowledge reply", err_buf.getvalue())
        self.assertIn("412 precondition failed", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
