#!/usr/bin/env python3
"""
Storage messenger for bidirectional orchestrator-to-cloud-agent communication.
Provides mailbox envelope domain models, atomic outbox/inbox object routing over GCS,
and a local directory adapter for unit testing.
"""

from dataclasses import dataclass
from enum import Enum
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Dict, List, Optional, Set, Union
import urllib.error
import urllib.parse
import urllib.request

_REPO_ROOT = Path(__file__).resolve().parents[3]
if (_REPO_ROOT / "tools" / "guardrails" / "http_safe.py").is_file() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    from tools.guardrails.http_safe import urlopen_no_redirect as _urlopen_no_redirect
except ImportError:
    class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise urllib.error.HTTPError(req.full_url, code, f"refusing HTTP {code} redirect to {newurl}", headers, fp)

        def _reject_redirect(self, req, fp, code, msg, headers):
            loc = headers.get("Location", "") if hasattr(headers, "get") else ""
            raise urllib.error.HTTPError(req.full_url, code, f"refusing HTTP {code} redirect to {loc}", headers, fp)

        http_error_301 = _reject_redirect
        http_error_302 = _reject_redirect
        http_error_303 = _reject_redirect
        http_error_307 = _reject_redirect
        http_error_308 = _reject_redirect

    def _urlopen_no_redirect(req, *, timeout: float = 30.0):
        return urllib.request.build_opener(_NoRedirectHandler()).open(req, timeout=timeout)



try:
    from google.api_core.exceptions import PreconditionFailed
except ImportError:
    class PreconditionFailed(Exception):
        """Fallback PreconditionFailed exception matching Google Cloud storage exceptions."""
        pass


def _is_precondition_or_collision_error(exc: Exception) -> bool:
    """Checks whether an exception indicates a GCS generation precondition failure or file collision."""
    if isinstance(exc, (FileExistsError, PreconditionFailed)):
        return True
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 412:
        return True
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code == 412:
        return True
    exc_type_name = type(exc).__name__
    if exc_type_name in ("PreconditionFailed", "Conflict", "FileExistsError"):
        return True
    exc_str = str(exc).lower()
    if "precondition" in exc_str or "412" in exc_str or "already exists" in exc_str:
        return True
    return False

class MessageType(str, Enum):
    QUESTION = "question"
    REPLY = "reply"
    STEER = "steer"
    STATUS = "status"


class MessageStatus(str, Enum):
    PENDING = "pending"
    DELIVERED = "delivered"
    ACKNOWLEDGED = "acknowledged"
    TIMED_OUT = "timed_out"


@dataclass
class MailboxEnvelope:
    session_id: str
    task_index: int
    seq: int
    msg_type: MessageType
    sender: str
    recipient: str
    timestamp: float
    payload: Dict[str, Any]
    status: MessageStatus = MessageStatus.PENDING
    reply_to_seq: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "task_index": self.task_index,
            "seq": self.seq,
            "msg_type": self.msg_type.value if isinstance(self.msg_type, Enum) else str(self.msg_type),
            "sender": self.sender,
            "recipient": self.recipient,
            "timestamp": self.timestamp,
            "payload": self.payload,
            "status": self.status.value if isinstance(self.status, Enum) else str(self.status),
            "reply_to_seq": self.reply_to_seq,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MailboxEnvelope":
        raw_type = data.get("msg_type", MessageType.QUESTION)
        msg_type = MessageType(raw_type) if isinstance(raw_type, str) else raw_type
        raw_status = data.get("status", MessageStatus.PENDING)
        status = MessageStatus(raw_status) if isinstance(raw_status, str) else raw_status

        return cls(
            session_id=str(data.get("session_id", "")),
            task_index=int(data.get("task_index", 0)),
            seq=int(data.get("seq", 0)),
            msg_type=msg_type,
            sender=str(data.get("sender", "")),
            recipient=str(data.get("recipient", "")),
            timestamp=float(data.get("timestamp", time.time())),
            payload=dict(data.get("payload", {})),
            status=status,
            reply_to_seq=data.get("reply_to_seq"),
        )

    @classmethod
    def from_json(cls, json_str: str) -> "MailboxEnvelope":
        return cls.from_dict(json.loads(json_str))


def retry_gcs_operation(
    func: Any,
    max_retries: int = 3,
    initial_delay: float = 0.05,
    backoff_factor: float = 1.5,
) -> Any:
    """Executes a callable with retries on network timeouts or transient errors."""
    delay = initial_delay
    last_exc = None
    for attempt in range(max_retries + 1):
        try:
            return func()
        except (TimeoutError, urllib.error.URLError, ConnectionError, OSError) as exc:
            if _is_precondition_or_collision_error(exc):
                raise
            last_exc = exc
            if attempt >= max_retries:
                raise
            time.sleep(delay)
            delay *= backoff_factor
        except Exception as exc:
            if _is_precondition_or_collision_error(exc):
                raise
            exc_str = str(exc).lower()
            if "timeout" in exc_str or "timed out" in exc_str or "connection" in exc_str:
                last_exc = exc
                if attempt >= max_retries:
                    raise
                time.sleep(delay)
                delay *= backoff_factor
            else:
                raise
    if last_exc:
        raise last_exc


def _resolve_user_project(project: Optional[str] = None) -> Optional[str]:
    if project and str(project).strip():
        return str(project).strip()
    for env_key in (
        "CLOUDSDK_BILLING_QUOTA_PROJECT",
        "GOOGLE_CLOUD_PROJECT",
        "GCP_PROJECT",
        "VERTEXAI_PROJECT",
        "PROJECT_ID",
        "CLOUDSDK_CORE_PROJECT",
    ):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return val
    return None


class _GcsRestBlob:
    def __init__(
        self,
        bucket_name: str,
        name: str,
        token: str,
        user_project: Optional[str] = None,
        generation: Optional[int] = None,
    ):
        self.bucket_name = bucket_name
        self.name = name.replace("\\", "/")
        self.token = token
        self.user_project = user_project
        self.generation: Optional[int] = generation

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {"Authorization": f"Bearer {self.token}"}
        proj = _resolve_user_project(self.user_project)
        if proj:
            headers["X-Goog-User-Project"] = proj
        if extra:
            headers.update(extra)
        return headers

    def exists(self) -> bool:
        encoded_bkt = urllib.parse.quote(self.bucket_name, safe="")
        encoded_name = urllib.parse.quote(self.name, safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{encoded_bkt}/o/{encoded_name}"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            with _urlopen_no_redirect(req, timeout=10) as resp:
                if resp.status == 200:
                    try:
                        meta = json.loads(resp.read().decode("utf-8"))
                        if isinstance(meta, dict) and meta.get("generation") is not None:
                            raw_gen = str(meta["generation"]).strip()
                            if raw_gen.isdigit():
                                self.generation = int(raw_gen)
                    except Exception:
                        pass
                    return True
                return False
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False
            raise

    def upload_from_string(
        self,
        data: str,
        content_type: str = "application/json",
        if_generation_match: Optional[int] = None,
        **kwargs: Any,
    ) -> None:
        encoded_bkt = urllib.parse.quote(self.bucket_name, safe="")
        encoded_name = urllib.parse.quote(self.name, safe="")
        url = f"https://storage.googleapis.com/upload/storage/v1/b/{encoded_bkt}/o?uploadType=media&name={encoded_name}"
        if if_generation_match is not None:
            url += f"&ifGenerationMatch={if_generation_match}"
        extra_headers = {"Content-Type": content_type}
        if if_generation_match is not None:
            extra_headers["if-generation-match"] = str(if_generation_match)
        req = urllib.request.Request(
            url,
            data=data.encode("utf-8"),
            headers=self._headers(extra_headers),
            method="POST",
        )
        with _urlopen_no_redirect(req, timeout=15) as resp:
            if resp.status not in (200, 201):
                raise RuntimeError(f"GCS upload failed with status {resp.status}")

    def download_as_text(self) -> str:
        encoded_bkt = urllib.parse.quote(self.bucket_name, safe="")
        encoded_name = urllib.parse.quote(self.name, safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{encoded_bkt}/o/{encoded_name}?alt=media"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        with _urlopen_no_redirect(req, timeout=15) as resp:
            return resp.read().decode("utf-8")

    def delete(self) -> None:
        encoded_bkt = urllib.parse.quote(self.bucket_name, safe="")
        encoded_name = urllib.parse.quote(self.name, safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{encoded_bkt}/o/{encoded_name}"
        req = urllib.request.Request(url, headers=self._headers(), method="DELETE")
        try:
            with _urlopen_no_redirect(req, timeout=15):
                pass
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return
            raise
        except Exception:
            pass


class _GcsRestBucket:
    def __init__(self, name: str, token: str, user_project: Optional[str] = None):
        self.name = name
        self.token = token
        self.user_project = user_project

    def blob(self, name: str) -> _GcsRestBlob:
        return _GcsRestBlob(self.name, name, self.token, user_project=self.user_project)

    def list_blobs(self, prefix: str = "") -> List[_GcsRestBlob]:
        encoded_bkt = urllib.parse.quote(self.name, safe="")
        base_url = f"https://storage.googleapis.com/storage/v1/b/{encoded_bkt}/o"
        headers = {"Authorization": f"Bearer {self.token}"}
        proj = _resolve_user_project(self.user_project)
        if proj:
            headers["X-Goog-User-Project"] = proj

        blobs: List[_GcsRestBlob] = []
        page_token: Optional[str] = None
        seen_tokens: Set[str] = set()
        while True:
            query_parts: List[str] = []
            if prefix:
                query_parts.append(f"prefix={urllib.parse.quote(prefix, safe='')}")
            if page_token:
                query_parts.append(f"pageToken={urllib.parse.quote(page_token, safe='')}")
            url = f"{base_url}?{'&'.join(query_parts)}" if query_parts else base_url
            req = urllib.request.Request(url, headers=headers, method="GET")
            with _urlopen_no_redirect(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for it in data.get("items", []):
                name = it.get("name", "")
                raw_gen = it.get("generation")
                gen_val = int(str(raw_gen).strip()) if raw_gen is not None and str(raw_gen).strip().isdigit() else None
                blobs.append(
                    _GcsRestBlob(
                        self.name,
                        name,
                        self.token,
                        user_project=self.user_project,
                        generation=gen_val,
                    )
                )
            next_token = data.get("nextPageToken")
            if not next_token:
                break
            next_token_str = str(next_token)
            if next_token_str in seen_tokens:
                break
            seen_tokens.add(next_token_str)
            page_token = next_token_str
        return sorted(blobs, key=lambda b: b.name)


class _GcsRestClient:
    def __init__(self, token: str, user_project: Optional[str] = None):
        self.token = token
        self.user_project = user_project

    def bucket(self, name: str) -> _GcsRestBucket:
        return _GcsRestBucket(name, self.token, user_project=self.user_project)


class _LocalBlob:
    def __init__(self, root: Path, name: str):
        self.root = root
        self.name = name.replace("\\", "/")
        self.path = root / self.name

    def exists(self) -> bool:
        return self.path.is_file()

    def upload_from_string(
        self,
        data: str,
        content_type: str = "application/json",
        if_generation_match: Optional[int] = None,
        **kwargs: Any,
    ) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if if_generation_match == 0:
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            try:
                fd = os.open(str(self.path), flags, 0o666)
            except FileExistsError as err:
                raise FileExistsError(f"Target object already exists: {self.path}") from err
            with open(fd, "w", encoding="utf-8") as f:
                f.write(data)
        else:
            self.path.write_text(data, encoding="utf-8")

    def download_as_text(self) -> str:
        return self.path.read_text(encoding="utf-8")

    def delete(self) -> None:
        if self.path.is_file():
            try:
                self.path.unlink()
            except OSError:
                pass


class _LocalBucket:
    def __init__(self, root: Path):
        self.root = root

    def blob(self, name: str) -> _LocalBlob:
        return _LocalBlob(self.root, name)

    def list_blobs(self, prefix: str = "") -> List[_LocalBlob]:
        if not self.root.exists():
            return []
        clean_prefix = prefix.strip("/")
        blobs: List[_LocalBlob] = []
        pattern = f"{clean_prefix}*" if clean_prefix else "*"
        for p in self.root.glob(pattern):
            if p.is_file():
                rel = str(p.relative_to(self.root)).replace("\\", "/")
                blobs.append(_LocalBlob(self.root, rel))
        recursive_pattern = f"{clean_prefix}/**/*" if clean_prefix else "**/*"
        for p in self.root.glob(recursive_pattern):
            if p.is_file():
                rel = str(p.relative_to(self.root)).replace("\\", "/")
                if not any(b.name == rel for b in blobs):
                    blobs.append(_LocalBlob(self.root, rel))
        return sorted(blobs, key=lambda b: b.name)


class _LocalClient:
    def __init__(self, local_dir: Union[str, Path]):
        self.root = Path(local_dir)

    def bucket(self, name: str) -> _LocalBucket:
        return _LocalBucket(self.root / name)


class StorageMessenger:
    def __init__(
        self,
        bucket_name: str,
        session_id: str,
        task_index: int = 0,
        is_worker: bool = True,
        storage_client: Optional[Any] = None,
        local_dir: Optional[Union[str, Path]] = None,
        project: Optional[str] = None,
    ):
        self.bucket_name = bucket_name.strip()
        self.session_id = session_id.strip() or "default"
        self.task_index = task_index
        self.is_worker = is_worker
        self._seen_steer_seqs: set = set()
        self._pending_ack_steer_seqs: set = set()
        self._current_question_seq = 0
        user_project = _resolve_user_project(project)

        # Setup client: require explicit local_dir or STORAGE_MESSENGER_LOCAL_DIR for local fallback
        env_local = os.environ.get("STORAGE_MESSENGER_LOCAL_DIR")
        if local_dir:
            self.client = _LocalClient(local_dir)
        elif storage_client is not None:
            self.client = storage_client
        elif env_local and env_local.strip():
            self.client = _LocalClient(env_local.strip())
        else:
            try:
                from google.cloud import storage
                self.client = storage.Client(project=user_project) if user_project else storage.Client()
            except Exception as err:
                token = None
                try:
                    import storage_uploader
                    token = storage_uploader.get_oauth_token()
                except Exception:
                    pass
                if token:
                    self.client = _GcsRestClient(token, user_project=user_project)
                else:
                    if bool(os.environ.get("K_SERVICE") or os.environ.get("CLOUD_RUN_TASK_INDEX")):
                        raise RuntimeError("GCS credentials unavailable in Cloud Run environment; cannot use local fallback") from err
                    raise RuntimeError(
                        "GCS credentials unavailable; pass local_dir=... or set STORAGE_MESSENGER_LOCAL_DIR for explicit local/test storage."
                    ) from err

        self.bucket = self.client.bucket(self.bucket_name)

        if self.is_worker:
            self._sync_existing_question_seq()

    def _session_prefix(self) -> str:
        clean_id = self.session_id.strip()
        if clean_id.startswith("swarms/"):
            clean_id = clean_id[len("swarms/"):]
        elif clean_id.startswith("swarm-"):
            clean_id = clean_id[len("swarm-"):]
        return f"swarms/{clean_id}"

    def _outbox_question_path(self, task_index: int, seq: int) -> str:
        return f"{self._session_prefix()}/tasks/task-{task_index}/outbox/{seq:04d}_question.json"

    def _inbox_reply_path(self, task_index: int, seq: int) -> str:
        return f"{self._session_prefix()}/tasks/task-{task_index}/inbox/{seq:04d}_reply.json"

    def _inbox_steer_path(self, task_index: int, seq: int) -> str:
        return f"{self._session_prefix()}/tasks/task-{task_index}/inbox/{seq:04d}_steer.json"

    def _max_seq_in_dir(self, task_index: int, subdir: str, suffix: str) -> int:
        prefix = f"{self._session_prefix()}/tasks/task-{task_index}/{subdir}/"
        blobs = self.bucket.list_blobs(prefix=prefix)
        max_seq = 0
        for b in blobs:
            name = getattr(b, "name", "")
            if not name.startswith(prefix) or not name.endswith(suffix):
                continue
            rel = name[len(prefix):]
            if "/" in rel:
                continue
            stem_prefix = rel[:-len(suffix)]
            if re.fullmatch(r"[0-9]+", stem_prefix):
                seq_val = int(stem_prefix)
                if seq_val > max_seq:
                    max_seq = seq_val
        return max_seq

    def _sync_existing_question_seq(self) -> None:
        try:
            self._current_question_seq = max(
                self._current_question_seq,
                self._max_seq_in_dir(self.task_index, "outbox", "_question.json"),
            )
        except Exception:
            pass

    def send_question(
        self,
        question: str,
        context: str = "",
        max_retries: int = 3,
        retry_delay: float = 0.05,
    ) -> MailboxEnvelope:
        if max_retries < 0:
            raise ValueError(f"max_retries must be >= 0, got {max_retries}")
        delay = retry_delay
        sender = f"worker-{self.task_index}"
        question_ts = time.time()
        payload = {"question": question, "context": context}

        for attempt in range(max_retries + 1):
            max_seq = 0

            def _resolve_max_seq() -> int:
                return self._max_seq_in_dir(self.task_index, "outbox", "_question.json")

            try:
                if attempt == 0:
                    max_seq = retry_gcs_operation(
                        _resolve_max_seq,
                        max_retries=max_retries,
                        initial_delay=retry_delay,
                    )
                else:
                    max_seq = _resolve_max_seq()
            except Exception:
                max_seq = 0

            seq = max(max_seq, self._current_question_seq) + 1
            envelope = MailboxEnvelope(
                session_id=self.session_id,
                task_index=self.task_index,
                seq=seq,
                msg_type=MessageType.QUESTION,
                sender=sender,
                recipient="orchestrator",
                timestamp=question_ts,
                payload=dict(payload),
                status=MessageStatus.PENDING,
            )

            obj_path = self._outbox_question_path(self.task_index, seq)
            blob = self.bucket.blob(obj_path)

            def _upload_blob(target_blob=blob, target_envelope=envelope):
                target_blob.upload_from_string(
                    target_envelope.to_json(),
                    content_type="application/json",
                    if_generation_match=0,
                )

            try:
                retry_gcs_operation(
                    _upload_blob,
                    max_retries=max(0, max_retries - attempt),
                    initial_delay=retry_delay,
                )
                self._current_question_seq = seq
                return envelope
            except Exception as exc:
                if _is_precondition_or_collision_error(exc):
                    try:
                        existing_text = retry_gcs_operation(
                            blob.download_as_text,
                            max_retries=max_retries,
                            initial_delay=retry_delay,
                        )
                        existing = MailboxEnvelope.from_json(existing_text)
                    except Exception:
                        existing = None
                    if (
                        existing is not None
                        and existing.msg_type == MessageType.QUESTION
                        and existing.sender == sender
                        and existing.timestamp == question_ts
                        and existing.payload == payload
                    ):
                        self._current_question_seq = seq
                        return existing
                    self._current_question_seq = max(self._current_question_seq, seq)
                    if attempt >= max_retries:
                        raise
                    time.sleep(delay)
                    delay *= 1.5
                    continue
                raise

    def wait_for_reply(
        self,
        seq: int,
        timeout_seconds: float = 600.0,
        poll_interval: float = 1.0,
    ) -> Optional[str]:
        obj_path = self._inbox_reply_path(self.task_index, seq)
        start_time = time.time()

        while (time.time() - start_time) < timeout_seconds:
            blob = self.bucket.blob(obj_path)
            try:
                if blob.exists():
                    content = blob.download_as_text()
                    envelope = MailboxEnvelope.from_json(content)
                    reply_text = (
                        envelope.payload.get("reply")
                        or envelope.payload.get("text")
                        or envelope.payload.get("answer")
                        or ""
                    )
                    try:
                        ack_env = MailboxEnvelope(
                            session_id=envelope.session_id,
                            task_index=envelope.task_index,
                            seq=envelope.seq,
                            msg_type=envelope.msg_type,
                            sender=envelope.sender,
                            recipient=envelope.recipient,
                            timestamp=envelope.timestamp,
                            payload=envelope.payload,
                            status=MessageStatus.ACKNOWLEDGED,
                            reply_to_seq=envelope.reply_to_seq,
                        )
                        ack_kwargs: Dict[str, Any] = {"content_type": "application/json"}
                        raw_gen = getattr(blob, "generation", None)
                        if isinstance(raw_gen, int) and not isinstance(raw_gen, bool):
                            ack_kwargs["if_generation_match"] = raw_gen
                        elif isinstance(raw_gen, str) and raw_gen.strip().isdigit():
                            ack_kwargs["if_generation_match"] = int(raw_gen.strip())
                        blob.upload_from_string(ack_env.to_json(), **ack_kwargs)
                    except Exception as exc:
                        print(
                            f"Warning: Failed to acknowledge reply {obj_path}: {exc}",
                            file=sys.stderr,
                        )
                    return str(reply_text)
            except Exception:
                pass
            time.sleep(poll_interval)

        return None

    def check_steer_instructions(self) -> List[MailboxEnvelope]:
        for pending_seq in sorted(self._pending_ack_steer_seqs):
            self.ack_steer_instruction(pending_seq)

        prefix = f"{self._session_prefix()}/tasks/task-{self.task_index}/inbox/"
        try:
            blobs = self.bucket.list_blobs(prefix=prefix)
        except Exception:
            return []

        steer_envelopes: List[MailboxEnvelope] = []
        for b in blobs:
            name = getattr(b, "name", "")
            if not name.startswith(prefix) or not name.endswith("_steer.json"):
                continue
            if "/" in name[len(prefix):]:
                continue
            try:
                content = b.download_as_text()
                envelope = MailboxEnvelope.from_json(content)
                if envelope.status == MessageStatus.ACKNOWLEDGED:
                    self._seen_steer_seqs.add(envelope.seq)
                    self._pending_ack_steer_seqs.discard(envelope.seq)
                elif envelope.seq not in self._seen_steer_seqs:
                    self._seen_steer_seqs.add(envelope.seq)
                    steer_envelopes.append(envelope)
            except Exception:
                continue

        steer_envelopes.sort(key=lambda env: env.seq)
        return steer_envelopes

    def release_unapplied_steers(self, seqs: Any) -> None:
        for seq in seqs:
            if isinstance(seq, int) and not isinstance(seq, bool):
                self._seen_steer_seqs.discard(seq)
                self._pending_ack_steer_seqs.discard(seq)

    def ack_steer_instruction(self, seq: int) -> bool:
        obj_path = self._inbox_steer_path(self.task_index, seq)
        blob = self.bucket.blob(obj_path)

        def _read_envelope() -> Optional[MailboxEnvelope]:
            if not blob.exists():
                return None
            return MailboxEnvelope.from_json(blob.download_as_text())

        try:
            envelope = retry_gcs_operation(_read_envelope)
            if envelope is None:
                self._pending_ack_steer_seqs.discard(seq)
                return False
            if envelope.status == MessageStatus.ACKNOWLEDGED:
                self._seen_steer_seqs.add(seq)
                self._pending_ack_steer_seqs.discard(seq)
                return True
            ack_env = MailboxEnvelope(
                session_id=envelope.session_id,
                task_index=envelope.task_index,
                seq=envelope.seq,
                msg_type=envelope.msg_type,
                sender=envelope.sender,
                recipient=envelope.recipient,
                timestamp=envelope.timestamp,
                payload=envelope.payload,
                status=MessageStatus.ACKNOWLEDGED,
                reply_to_seq=envelope.reply_to_seq,
            )
            retry_gcs_operation(
                lambda: blob.upload_from_string(ack_env.to_json(), content_type="application/json"),
            )
            self._seen_steer_seqs.add(seq)
            self._pending_ack_steer_seqs.discard(seq)
            return True
        except Exception:
            self._pending_ack_steer_seqs.add(seq)
            return False

    def list_pending_questions(self) -> List[MailboxEnvelope]:
        prefix = f"{self._session_prefix()}/tasks/"
        try:
            blobs = retry_gcs_operation(lambda: list(self.bucket.list_blobs(prefix=prefix)))
        except Exception:
            return []

        question_blobs = [b for b in blobs if getattr(b, "name", "").endswith("_question.json")]
        pending_questions: List[MailboxEnvelope] = []

        for qb in question_blobs:
            try:
                content = retry_gcs_operation(qb.download_as_text)
                envelope = MailboxEnvelope.from_json(content)
                reply_path = self._inbox_reply_path(envelope.task_index, envelope.seq)
                reply_blob = self.bucket.blob(reply_path)
                if not retry_gcs_operation(reply_blob.exists) and envelope.status != MessageStatus.TIMED_OUT:
                    pending_questions.append(envelope)
            except Exception:
                continue

        pending_questions.sort(key=lambda env: (env.task_index, env.seq))
        return pending_questions

    def send_reply(self, task_index: int, seq: int, reply_text: str) -> MailboxEnvelope:
        envelope = MailboxEnvelope(
            session_id=self.session_id,
            task_index=task_index,
            seq=seq,
            msg_type=MessageType.REPLY,
            sender="orchestrator",
            recipient=f"worker-{task_index}",
            timestamp=time.time(),
            payload={"reply": reply_text, "text": reply_text},
            status=MessageStatus.PENDING,
            reply_to_seq=seq,
        )

        obj_path = self._inbox_reply_path(task_index, seq)
        blob = self.bucket.blob(obj_path)
        blob.upload_from_string(envelope.to_json(), content_type="application/json")
        return envelope

    def send_steer(
        self,
        task_index: int,
        instruction: str,
        max_retries: int = 3,
        retry_delay: float = 0.05,
    ) -> MailboxEnvelope:
        if max_retries < 0:
            raise ValueError(f"max_retries must be >= 0, got {max_retries}")
        delay = retry_delay
        sender = "orchestrator"
        steer_ts = time.time()
        payload = {"instruction": instruction, "text": instruction}

        for attempt in range(max_retries + 1):
            max_seq = 0

            def _resolve_max_seq():
                nonlocal max_seq
                max_seq = self._max_seq_in_dir(task_index, "inbox", "_steer.json")

            try:
                retry_gcs_operation(_resolve_max_seq, max_retries=max_retries, initial_delay=retry_delay)
            except Exception as exc:
                raise RuntimeError("GCS sequence resolution failed") from exc

            steer_seq = max_seq + 1
            envelope = MailboxEnvelope(
                session_id=self.session_id,
                task_index=task_index,
                seq=steer_seq,
                msg_type=MessageType.STEER,
                sender=sender,
                recipient=f"worker-{task_index}",
                timestamp=steer_ts,
                payload=dict(payload),
                status=MessageStatus.PENDING,
            )

            obj_path = self._inbox_steer_path(task_index, steer_seq)
            blob = self.bucket.blob(obj_path)

            def _upload_blob(target_blob=blob, target_envelope=envelope):
                target_blob.upload_from_string(
                    target_envelope.to_json(),
                    content_type="application/json",
                    if_generation_match=0,
                )

            try:
                retry_gcs_operation(
                    _upload_blob,
                    max_retries=max_retries,
                    initial_delay=retry_delay,
                )
                return envelope
            except Exception as exc:
                if _is_precondition_or_collision_error(exc):
                    try:
                        existing_text = retry_gcs_operation(
                            blob.download_as_text,
                            max_retries=max_retries,
                            initial_delay=retry_delay,
                        )
                        existing = MailboxEnvelope.from_json(existing_text)
                    except Exception:
                        existing = None
                    if (
                        existing is not None
                        and existing.msg_type == MessageType.STEER
                        and existing.sender == sender
                        and existing.timestamp == steer_ts
                        and existing.payload == payload
                    ):
                        return existing
                    if attempt >= max_retries:
                        raise
                    time.sleep(delay)
                    delay *= 1.5
                    continue
                raise

    def discover_tasks(self) -> List[int]:
        """Discovers active or existing task indices for this session from storage."""
        prefix = f"{self._session_prefix()}/tasks/"
        task_indices = set()
        try:
            blobs = self.bucket.list_blobs(prefix=prefix)
            for b in blobs:
                name = getattr(b, "name", "")
                match = re.search(r"/tasks/task-(\d+)/", name)
                if match:
                    task_indices.add(int(match.group(1)))
        except Exception:
            pass

        if not task_indices:
            for manifest_path in (f"{self._session_prefix()}/manifest.json", f"swarms/{self.session_id}/manifest.json"):
                try:
                    blob = self.bucket.blob(manifest_path)
                    if blob.exists():
                        data = json.loads(blob.download_as_text())
                        tasks = data.get("tasks", [])
                        if tasks:
                            return list(range(len(tasks)))
                except Exception:
                    pass

        return sorted(task_indices)

    def cleanup_mailboxes(self, task_index: Optional[int] = None) -> int:
        """Removes all outbox and inbox envelope objects for the session (or a specific task)."""
        if task_index is not None:
            prefix = f"{self._session_prefix()}/tasks/task-{task_index}/"
        else:
            prefix = f"{self._session_prefix()}/tasks/"

        cleaned = 0
        try:
            blobs = self.bucket.list_blobs(prefix=prefix)
            for b in blobs:
                name = getattr(b, "name", "")
                if "/inbox/" in name or "/outbox/" in name:
                    try:
                        if hasattr(b, "delete"):
                            b.delete()
                            cleaned += 1
                    except Exception:
                        pass
        except Exception:
            pass
        return cleaned
