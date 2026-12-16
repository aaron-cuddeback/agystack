#!/usr/bin/env python3
"""TLC trace conformance tests binding real StorageMessenger behavior to MailboxProtocol.tla."""

from __future__ import annotations

import atexit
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
FORMAL_LIB = REPO_ROOT / "formal" / "lib"
for _path in (SWARM_SCRIPTS, FORMAL_LIB):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import tlc_worker_client
from storage_messenger import PreconditionFailed, StorageMessenger  # noqa: E402

EXPECTED_TLA_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
MAILBOX_FORMAL_DIR = Path(__file__).resolve().parent

_STANDALONE_WORKER: tlc_worker_client.TlcWorkerClient | None = None
_VERIFIED_JAR_FINGERPRINTS: set[tuple[Path, int, int]] = set()


def _shutdown_standalone_worker() -> None:
    global _STANDALONE_WORKER
    if _STANDALONE_WORKER is not None:
        worker = _STANDALONE_WORKER
        _STANDALONE_WORKER = None
        worker.close()


atexit.register(_shutdown_standalone_worker)


def tearDownModule() -> None:
    _shutdown_standalone_worker()


def _get_standalone_worker(jar: Path) -> tlc_worker_client.TlcWorkerClient:
    global _STANDALONE_WORKER
    if _STANDALONE_WORKER is not None and _STANDALONE_WORKER.jar_path != jar:
        _shutdown_standalone_worker()
    if _STANDALONE_WORKER is None:
        _STANDALONE_WORKER = tlc_worker_client.TlcWorkerClient(
            jar_path=jar,
            auto_start=True,
        )
    return _STANDALONE_WORKER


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
            resolved = cand.resolve()
            st = resolved.stat()
            fp = (resolved, st.st_size, st.st_mtime_ns)
            if fp in _VERIFIED_JAR_FINGERPRINTS:
                return cand
            digest = hashlib.sha256(cand.read_bytes()).hexdigest()
            if digest == EXPECTED_TLA_SHA256:
                _VERIFIED_JAR_FINGERPRINTS.add(fp)
                return cand
    raise RuntimeError(
        "tla2tools-1.7.4.jar matching expected SHA-256 not found; run formal/lib/tlc.sh --ensure-jar"
    )


def _try_run_via_worker(
    *,
    jar: Path,
    tmp_path: Path,
    model_dir: Path,
    tlc_args: list[str],
) -> str | None:
    if not tlc_worker_client.is_worker_enabled():
        return None
    env_sock = os.environ.get("AGYSTACK_TLC_WORKER_SOCKET", "").strip()
    try:
        if env_sock:
            managed = os.environ.get("AGYSTACK_TLC_WORKER_MANAGED", "").strip() == "1"
            raw_pf = os.environ.get("AGYSTACK_TLC_WORKER_PID_FILE", "").strip()
            pid_file = Path(raw_pf) if raw_pf else None
            raw_ppid = os.environ.get("AGYSTACK_TLC_WORKER_PARENT_PID", "").strip()
            parent_pid = int(raw_ppid) if raw_ppid.isdigit() else None
            res = tlc_worker_client.run_tlc_via_worker(
                socket_path=Path(env_sock),
                jar_path=jar,
                cwd=tmp_path,
                tmpdir=tmp_path,
                tlc_args=tlc_args,
                tla_lib=model_dir,
                auto_start=managed,
                pid_file=pid_file,
                parent_pid=parent_pid,
            )
            return res.output
        worker = _get_standalone_worker(jar)
        res = worker.run_tlc(
            cwd=tmp_path,
            tmpdir=tmp_path,
            tlc_args=tlc_args,
            tla_lib=model_dir,
            fallback_to_cold=False,
        )
        return res.output
    except tlc_worker_client.WorkerUnavailableError:
        return None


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

        tlc_args = [
            "-workers",
            "1",
            "-metadir",
            str(tmp_path / "states"),
            "-config",
            str(cfg_path),
            str(tla_path),
        ]
        worker_output = _try_run_via_worker(
            jar=jar,
            tmp_path=tmp_path,
            model_dir=model_dir,
            tlc_args=tlc_args,
        )
        if worker_output is not None:
            output = worker_output
        else:
            res = subprocess.run(
                [
                    java_bin,
                    "-XX:+UseParallelGC",
                    f"-Djava.io.tmpdir={tmp_path}",
                    f"-DTLA-Library={model_dir}",
                    "-cp",
                    str(jar),
                    "tlc2.TLC",
                    *tlc_args,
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
    def __init__(self, name: str, *, require_cas_for_pending_steer: bool = True) -> None:
        self.name = name
        self.objects: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.require_cas_for_pending_steer = require_cas_for_pending_steer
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
    def __init__(self, *, require_cas_for_pending_steer: bool = True) -> None:
        self._buckets: dict[str, FakeGcsBucket] = {}
        self._require_cas = require_cas_for_pending_steer

    def bucket(self, name: str) -> FakeGcsBucket:
        if name not in self._buckets:
            self._buckets[name] = FakeGcsBucket(
                name, require_cas_for_pending_steer=self._require_cas
            )
        return self._buckets[name]


def _events_to_tla_steps(events: list[dict[str, Any]]) -> list[dict[str, str]]:
    steps: list[dict[str, str]] = []
    for ev in events:
        op = ev["op"]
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
                        "action": f"PollAndAckSteer({seq})",
                        "post": f'{seq} \\in seenSteers\' /\\ inboxSteer\'[{seq}] = "acked"',
                    }
                )
    return steps


class TestMailboxTraceConformance(unittest.TestCase):
    BASE_CONSTANTS: dict[str, int | bool] = {
        "MaxQ": 2,
        "MaxS": 2,
        "MaxRestarts": 1,
        "UseSteerCAS": True,
        "EarlyAckBeforeApply": True,
        "UseQuestionCAS": False,
    }

    def test_real_storage_messenger_trace_conforms_to_tla_and_mutations_fail(self) -> None:
        client = FakeGcsClient(require_cas_for_pending_steer=True)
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
        # StorageMessenger acks during poll before caller applies the steer.
        acked_obj = json.loads(
            bucket.objects["swarms/trace-sess-1/tasks/task-0/inbox/0001_steer.json"]["data"]
        )
        self.assertEqual(acked_obj["status"], "acknowledged")
        bucket.events.append({"op": "apply_steer", "seq": 1})

        s2 = orch.send_steer(task_index=0, instruction="Second steer")
        self.assertEqual(s2.seq, 2)
        steers_2 = worker.check_steer_instructions()
        self.assertEqual([s.seq for s in steers_2], [2])
        bucket.events.append({"op": "apply_steer", "seq": 2})

        steer_pending_uploads = [
            ev
            for ev in bucket.events
            if ev["op"] == "upload"
            and ev["name"].endswith("_steer.json")
            and ev["envelope"]["status"] == "pending"
        ]
        self.assertEqual(len(steer_pending_uploads), 2)
        self.assertTrue(all(ev["if_generation_match"] == 0 for ev in steer_pending_uploads))

        steps = _events_to_tla_steps(bucket.events)
        self.assertEqual(len(steps), 9)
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

        # Negative trace 2: ApplySteer before PollAndAckSteer must be rejected.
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
        self.assertFalse(bad_apply, "ApplySteer before PollAndAckSteer unexpectedly accepted")

    def test_send_steer_requires_cas_precondition_and_retries_on_conflict(self) -> None:
        # 1. Verify FakeGcsBlob rejects colliding if_generation_match=0 with PreconditionFailed.
        raw_client = FakeGcsClient(require_cas_for_pending_steer=True)
        raw_bucket = raw_client.bucket("cas-bucket")
        blob = raw_bucket.blob("swarms/cas-sess/tasks/task-0/inbox/0001_steer.json")
        blob.upload_from_string('{"seq": 1, "status": "pending"}', if_generation_match=0)
        with self.assertRaises(PreconditionFailed):
            blob.upload_from_string('{"seq": 1, "status": "pending"}', if_generation_match=0)

        # 2. Verify CAS guard fails loudly if a pending steer write omits if_generation_match=0.
        with self.assertRaises(AssertionError):
            blob.upload_from_string('{"seq": 1, "status": "pending"}')

        # 3. Inject a concurrent send_steer race between list_blobs and upload_from_string.
        race_client = FakeGcsClient(require_cas_for_pending_steer=True)
        race_bucket = race_client.bucket("race-bucket")
        orch = StorageMessenger(
            bucket_name="race-bucket",
            session_id="race-sess",
            task_index=0,
            is_worker=False,
            storage_client=race_client,
        )

        injected = {"done": False}

        def inject_concurrent_writer(name: str, _data: str, _igm: int | None) -> None:
            if name.endswith("0001_steer.json") and not injected["done"]:
                injected["done"] = True
                # Concurrent orchestrator wins the CAS write to seq=1 first.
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

        race_bucket.before_upload = inject_concurrent_writer
        delivered = orch.send_steer(task_index=0, instruction="Caller steer after conflict")
        self.assertEqual(delivered.seq, 2)

        failed_attempts = [
            ev for ev in race_bucket.events if ev["op"] == "upload_precondition_failed"
        ]
        self.assertEqual(len(failed_attempts), 1)
        self.assertEqual(failed_attempts[0]["if_generation_match"], 0)

        seq1 = json.loads(
            race_bucket.objects["swarms/race-sess/tasks/task-0/inbox/0001_steer.json"]["data"]
        )
        seq2 = json.loads(
            race_bucket.objects["swarms/race-sess/tasks/task-0/inbox/0002_steer.json"]["data"]
        )
        self.assertEqual(seq1["payload"]["instruction"], "Concurrent steer 1")
        self.assertEqual(seq2["payload"]["instruction"], "Caller steer after conflict")

        steps = _events_to_tla_steps(race_bucket.events)
        self.assertEqual([s["action"] for s in steps], ["SendSteer(1)", "SendSteer(2)"])
        ok, out = validate_tla_trace(
            model_dir=MAILBOX_FORMAL_DIR,
            module_name="MailboxProtocol",
            constants=self.BASE_CONSTANTS,
            steps=steps,
        )
        self.assertTrue(ok, out)

        # Without CAS, writing SendSteer(1) twice would violate UseSteerCAS=TRUE.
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

    def test_open_bug_early_ack_and_question_overwrite_traces_match_model(self) -> None:
        # Open bug 1: PollAndAckSteer acks in GCS before apply; worker restart drops steer.
        client_ack = FakeGcsClient(require_cas_for_pending_steer=True)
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
        polled = worker_a.check_steer_instructions()
        self.assertEqual(len(polled), 1)
        # Crash happens before ApplySteer; restarted worker sees status=="acknowledged" and misses it.
        bucket_ack.events.append({"op": "worker_restart"})
        worker_b = StorageMessenger(
            bucket_name="ack-bucket",
            session_id="ack-sess",
            task_index=0,
            is_worker=True,
            storage_client=client_ack,
        )
        self.assertEqual(worker_b.check_steer_instructions(), [])

        ack_steps = _events_to_tla_steps(bucket_ack.events)
        ack_ok, ack_out = validate_tla_trace(
            model_dir=MAILBOX_FORMAL_DIR,
            module_name="MailboxProtocol",
            constants=self.BASE_CONSTANTS,
            steps=ack_steps,
        )
        self.assertTrue(ack_ok, ack_out)

        # Open bug 2: Restart with failing outbox list_blobs resets seq and overwrites 0001_question.json.
        client_q = FakeGcsClient(require_cas_for_pending_steer=True)
        bucket_q = client_q.bucket("q-bucket")
        w1 = StorageMessenger(
            bucket_name="q-bucket",
            session_id="q-sess",
            task_index=0,
            is_worker=True,
            storage_client=client_q,
        )
        q_first = w1.send_question("Original question")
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
        q_second = w2.send_question("Overwrite question")
        self.assertEqual(q_second.seq, 1)

        q_steps = _events_to_tla_steps(bucket_q.events)
        q_ok, q_out = validate_tla_trace(
            model_dir=MAILBOX_FORMAL_DIR,
            module_name="MailboxProtocol",
            constants=self.BASE_CONSTANTS,
            steps=q_steps,
        )
        self.assertTrue(q_ok, q_out)

        q_cas_constants = dict(self.BASE_CONSTANTS, UseQuestionCAS=True)
        q_rejected, _ = validate_tla_trace(
            model_dir=MAILBOX_FORMAL_DIR,
            module_name="MailboxProtocol",
            constants=q_cas_constants,
            steps=q_steps,
        )
        self.assertFalse(q_rejected, "UseQuestionCAS=TRUE must reject question overwrite")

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
