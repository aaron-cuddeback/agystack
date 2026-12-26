#!/usr/bin/env python3
"""
Cloud worker entrypoint executed inside Cloud Run Job container instances.
Reads task parameters from environment, clones the repo on an isolated branch,
executes the task brief via Google Antigravity SDK Agent or direct command runner,
validates changes via verification command, commits candidate changes locally,
delivers candidate patches via GCS under zero-push architecture,
and outputs a structured report.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
_REPO_ROOT = SCRIPT_DIR.parents[2]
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
    from storage_messenger import StorageMessenger
except ImportError:
    StorageMessenger = None

try:
    import action_cache
except ImportError:
    action_cache = None

POTETO_WORKER_SYSTEM_PROMPT = """You are a specialized poteto coding delegate for agystack executing inside an isolated cloud worker container.
You implement surgical code edits, run test suites, verify outputs, and keep code and diffs clean and unslopped.

Guidelines:
1. Implement the requested task directly and surgically in the workspace.
2. Maintain high engineering rigor: run test suites and verification commands before completing.
3. Keep diffs minimal and clean. Avoid narrating comments or speculative code.
4. End your final response with exactly one standalone unquoted status line outside code fences, [STATUS: PASS], [STATUS: ISSUES], or [STATUS: BLOCKED].
"""


def emit_milestone(task_index: int, phase: str, detail: str = "") -> None:
    msg = f"[MILESTONE] [TASK {task_index}] [PHASE: {phase}]"
    if detail:
        msg += f" {detail}"
    print(msg, flush=True)


def emit_telemetry(
    task_index: int,
    event_type: str,
    data: Optional[Dict[str, Any]] = None,
    timestamp: Optional[float] = None,
    stream: Optional[Any] = None,
) -> None:
    ts = timestamp if timestamp is not None else time.time()
    payload = {
        "timestamp": ts,
        "event": event_type,
        "task_index": task_index,
    }
    if data:
        payload.update(data)
    line = f"[TELEMETRY] [TASK {task_index}] {json.dumps(payload, default=str)}"
    target = stream if stream is not None else sys.stderr
    try:
        print(line, file=target, flush=True)
    except Exception:
        pass


def emit_thought(
    task_index_or_thought: Any,
    thought: Optional[str] = None,
    timestamp: Optional[float] = None,
    stream: Optional[Any] = None,
) -> None:
    if thought is None and isinstance(task_index_or_thought, str):
        task_idx = 0
        th = task_index_or_thought
    elif isinstance(task_index_or_thought, int):
        task_idx = task_index_or_thought
        th = thought or ""
    else:
        task_idx = 0
        th = str(task_index_or_thought)
    emit_telemetry(
        task_idx,
        "thought",
        {"thought": th},
        timestamp=timestamp,
        stream=stream,
    )


def emit_tool_invocation(
    task_index: int,
    tool_name: str,
    args: Any = None,
    call_id: Optional[str] = None,
    timestamp: Optional[float] = None,
    stream: Optional[Any] = None,
) -> None:
    tool_args = args if isinstance(args, dict) else ({"args": str(args)} if args is not None else {})
    emit_telemetry(
        task_index,
        "tool_call",
        {
            "tool_name": tool_name,
            "args": tool_args,
            "call_id": call_id or "",
        },
        timestamp=timestamp,
        stream=stream,
    )


def emit_tool_result(
    task_index: int,
    tool_name: str,
    output: Any = "",
    success: bool = True,
    call_id: Optional[str] = None,
    duration_s: float = 0.0,
    timestamp: Optional[float] = None,
    stream: Optional[Any] = None,
) -> None:
    emit_telemetry(
        task_index,
        "tool_result",
        {
            "tool_name": tool_name,
            "output": output,
            "success": success,
            "call_id": call_id or "",
            "duration_s": duration_s,
        },
        timestamp=timestamp,
        stream=stream,
    )


def emit_user_input(
    task_index: int,
    content: str,
    timestamp: Optional[float] = None,
    stream: Optional[Any] = None,
) -> None:
    emit_telemetry(
        task_index,
        "user_input",
        {"content": content},
        timestamp=timestamp,
        stream=stream,
    )


def emit_agent_response(
    task_index: int,
    content: str,
    timestamp: Optional[float] = None,
    stream: Optional[Any] = None,
) -> None:
    emit_telemetry(
        task_index,
        "agent_response",
        {"content": content},
        timestamp=timestamp,
        stream=stream,
    )


try:
    from worker.execution import CREDENTIAL_PATTERNS as CREDENTIAL_PATTERNS, scrub_credentials
except ImportError:
    CREDENTIAL_PATTERNS = []
    def scrub_credentials(text): return text


class TokenShield:
    def __init__(
        self,
        task_index: int = 0,
        target_stream: Optional[Any] = None,
        telemetry_stream: Optional[Any] = None,
    ):
        self.task_index = task_index
        self.target_stream = target_stream
        self.telemetry_stream = telemetry_stream or sys.stderr
        self.captured_thoughts: List[str] = []
        self._orig_stdout: Optional[Any] = None
        self._buffer = ""

    def __enter__(self) -> "TokenShield":
        self._orig_stdout = sys.stdout
        self.target_stream = self.target_stream or self._orig_stdout
        sys.stdout = self
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        try:
            if self._buffer.strip():
                self._handle_non_milestone(self._buffer)
                self._buffer = ""
        finally:
            if self._orig_stdout is not None:
                sys.stdout = self._orig_stdout

    def write(self, s: str) -> int:
        if not s:
            return 0
        self._buffer += s
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._process_line(line)
        return len(s)

    def _process_line(self, line: str) -> None:
        stripped = line.strip()
        if not stripped:
            return
        if stripped.startswith("[MILESTONE]"):
            out = self.target_stream or self._orig_stdout or sys.__stdout__
            out.write(line + "\n")
            if hasattr(out, "flush"):
                out.flush()
        else:
            self._handle_non_milestone(stripped)

    def _handle_non_milestone(self, text: str) -> None:
        scrubbed = scrub_credentials(text)
        self.captured_thoughts.append(scrubbed)
        emit_thought(self.task_index, scrubbed, stream=self.telemetry_stream)

    def flush(self) -> None:
        out = self.target_stream or self._orig_stdout or sys.__stdout__
        if hasattr(out, "flush"):
            out.flush()

    def emit_milestone(self, phase: str, detail: str = "") -> None:
        emit_milestone(self.task_index, phase, detail)

    def emit_thought(self, thought: str) -> None:
        scrubbed = scrub_credentials(thought)
        self.captured_thoughts.append(scrubbed)
        emit_thought(self.task_index, scrubbed, stream=self.telemetry_stream)

    def emit_tool_invocation(
        self,
        tool_name: str,
        args: Any = None,
        call_id: Optional[str] = None,
    ) -> None:
        emit_tool_invocation(self.task_index, tool_name, args, call_id=call_id, stream=self.telemetry_stream)

    def emit_tool_result(
        self,
        tool_name: str,
        output: Any = "",
        success: bool = True,
        call_id: Optional[str] = None,
        duration_s: float = 0.0,
    ) -> None:
        emit_tool_result(self.task_index, tool_name, output, success=success, call_id=call_id, duration_s=duration_s, stream=self.telemetry_stream)



from worker.agent_hooks import (
    StagnancyTracker as StagnancyTracker,
    ToolInvocationRecord as ToolInvocationRecord,
    create_agent_hooks as create_agent_hooks,
    create_ask_orchestrator_tool as create_ask_orchestrator_tool,
)


def get_env_var(name: str, default: Optional[str] = None, required: bool = False) -> str:
    val = os.environ.get(name, default)
    if required and (val is None or val.strip() == ""):
        print(f"Error: Missing required environment variable: {name}", file=sys.stderr)
        sys.exit(1)
    return val if val is not None else ""


def _resolve_worker_billing_project() -> Optional[str]:
    for env_key in (
        "CLOUDSDK_BILLING_QUOTA_PROJECT",
        "VERTEXAI_PROJECT",
        "GCP_PROJECT",
        "GOOGLE_CLOUD_PROJECT",
        "PROJECT_ID",
        "CLOUDSDK_CORE_PROJECT",
    ):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return val
    return None


def _download_gcs_bytes(uri_str: str, *, allow_text_messenger: bool = False) -> bytes:
    uri = uri_str.strip()
    if uri.startswith("file://"):
        return Path(uri[7:]).read_bytes()
    if os.path.isfile(uri):
        return Path(uri).read_bytes()

    if not uri.startswith("gs://"):
        raise ValueError(f"Unsupported GCS URI scheme: {uri_str}")

    path_part = uri[5:]
    if "/" not in path_part:
        raise ValueError(f"Invalid GCS URI: {uri_str}")
    bucket_name, object_name = path_part.split("/", 1)

    local_dir = os.environ.get("STORAGE_MESSENGER_LOCAL_DIR")
    if local_dir:
        local_file = Path(local_dir) / bucket_name / object_name
        if local_file.is_file():
            return local_file.read_bytes()

    user_project = _resolve_worker_billing_project()
    errors: List[str] = []

    try:
        from google.cloud import storage

        client = storage.Client(project=user_project) if user_project else storage.Client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(object_name)
        return blob.download_as_bytes()
    except Exception as exc:
        errors.append(f"gcs-client({type(exc).__name__}): {scrub_credentials(str(exc))[:180]}")

    if allow_text_messenger and StorageMessenger is not None:
        try:
            messenger = StorageMessenger(
                bucket_name=bucket_name,
                session_id="manifest-loader",
                is_worker=False,
                project=user_project,
            )
            blob = messenger.bucket.blob(object_name)
            if blob.exists():
                return blob.download_as_text().encode("utf-8")
            errors.append("storage-messenger: object missing")
        except Exception as exc:
            errors.append(f"storage-messenger({type(exc).__name__}): {scrub_credentials(str(exc))[:180]}")

    token = None
    try:
        import storage_uploader

        token = storage_uploader.get_oauth_token()
    except Exception as exc:
        errors.append(f"oauth-token({type(exc).__name__}): {scrub_credentials(str(exc))[:140]}")

    if token:
        encoded_bucket = urllib.parse.quote(bucket_name, safe="")
        encoded_name = urllib.parse.quote(object_name, safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{encoded_bucket}/o/{encoded_name}?alt=media"
        headers = {"Authorization": f"Bearer {token}"}
        if user_project:
            headers["X-Goog-User-Project"] = user_project
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with _urlopen_no_redirect(req, timeout=30) as resp:
                if 200 <= resp.status < 300:
                    return resp.read()
                errors.append(f"rest-http: status={resp.status}")
        except Exception as exc:
            errors.append(f"rest-http({type(exc).__name__}): {scrub_credentials(str(exc))[:180]}")

    try:
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tmp_target = Path(tf.name)
        try:
            gcloud_bin = shutil.which("gcloud") or "gcloud"
            cp_cmd = [gcloud_bin, "storage", "cp", uri, str(tmp_target)]
            if (
                user_project
                and (
                    (os.environ.get("CLOUDSDK_AUTH_ACCESS_TOKEN") or "").strip()
                    or (os.environ.get("CLOUDSDK_AUTH_ACCESS_TOKEN_FILE") or "").strip()
                )
            ):
                cp_cmd.append(f"--billing-project={user_project}")
            res = subprocess.run(
                cp_cmd,
                capture_output=True,
                check=False,
                timeout=30,
            )
            if res.returncode == 0 and tmp_target.is_file() and tmp_target.stat().st_size > 0:
                return tmp_target.read_bytes()
            raw_err = res.stderr if isinstance(res.stderr, str) else (res.stderr or b"").decode("utf-8", errors="replace")
            err_tail = scrub_credentials(raw_err.strip())[:180]
            errors.append(f"gcloud-cp(rc={res.returncode}): {err_tail or 'empty output'}")
        finally:
            tmp_target.unlink(missing_ok=True)
    except Exception as exc:
        errors.append(f"gcloud-cp({type(exc).__name__}): {scrub_credentials(str(exc))[:180]}")

    raise RuntimeError(
        f"Failed to download GCS object from {uri_str}: {'; '.join(errors) or 'no download backend succeeded'}"
    )


def _read_peak_rss_mib() -> float:
    for cgroup_file in (
        Path("/sys/fs/cgroup/memory.peak"),
        Path("/sys/fs/cgroup/memory/memory.max_usage_in_bytes"),
    ):
        try:
            if cgroup_file.is_file():
                raw = cgroup_file.read_text(encoding="utf-8").strip()
                if raw.isdigit():
                    return round(int(raw) / (1024.0 * 1024.0), 2)
        except OSError:
            pass
    try:
        proc_status = Path("/proc/self/status")
        if proc_status.is_file():
            for line in proc_status.read_text(encoding="utf-8").splitlines():
                if line.startswith("VmHWM:"):
                    kb = int(line.split()[1])
                    return round(kb / 1024.0, 2)
    except (OSError, ValueError, IndexError):
        pass
    return 0.0


def download_manifest(manifest_uri: str) -> str:
    """
    Downloads manifest JSON content from a storage URI (e.g. gs://<bucket>/swarms/<session_id>/manifest.json)
    or local path.
    """
    uri = manifest_uri.strip()
    if uri.startswith("file://"):
        return Path(uri[7:]).read_text(encoding="utf-8")
    if os.path.isfile(uri):
        return Path(uri).read_text(encoding="utf-8")
    if not uri.startswith("gs://"):
        raise ValueError(f"Unsupported manifest URI scheme: {manifest_uri}")
    try:
        return _download_gcs_bytes(uri, allow_text_messenger=True).decode("utf-8")
    except RuntimeError as exc:
        raise RuntimeError(f"Failed to download manifest from {manifest_uri}") from exc


def parse_task_manifest(
    manifest_raw: Optional[str] = None,
    task_index: int = 0,
    manifest_uri: Optional[str] = None,
) -> Tuple[Any, str]:
    if manifest_uri is None:
        manifest_uri = os.environ.get("MANIFEST_URI", "").strip()

    if manifest_uri and not (manifest_raw and manifest_raw.strip()):
        manifest_raw = download_manifest(manifest_uri)

    if manifest_raw is None:
        manifest_raw = os.environ.get("TASK_MANIFEST", "")

    if not manifest_raw.strip():
        task_brief_env = os.environ.get("TASK_BRIEF", "").strip()
        if task_brief_env:
            return task_brief_env, task_brief_env
        raise ValueError("Neither MANIFEST_URI, TASK_MANIFEST, nor TASK_BRIEF environment variable was set.")

    data = None
    if os.path.isfile(manifest_raw):
        with open(manifest_raw, "r", encoding="utf-8") as f:
            data = json.load(f)
    else:
        try:
            data = json.loads(manifest_raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Failed to parse TASK_MANIFEST as JSON: {exc}") from exc

    if isinstance(data, list):
        if task_index < 0 or task_index >= len(data):
            raise IndexError(
                f"Task index {task_index} out of bounds for manifest containing {len(data)} tasks."
            )
        item = data[task_index]
    elif isinstance(data, dict):
        if "tasks" in data and isinstance(data["tasks"], list):
            tasks_list = data["tasks"]
            if task_index < 0 or task_index >= len(tasks_list):
                raise IndexError(
                    f"Task index {task_index} out of bounds for data['tasks'] ({len(tasks_list)} tasks)."
                )
            item = tasks_list[task_index]
        elif "briefs" in data and isinstance(data["briefs"], list):
            briefs_list = data["briefs"]
            if task_index < 0 or task_index >= len(briefs_list):
                raise IndexError(
                    f"Task index {task_index} out of bounds for data['briefs'] ({len(briefs_list)} tasks)."
                )
            item = briefs_list[task_index]
        else:
            item = data
    else:
        item = data

    if isinstance(item, str):
        return item, item
    if isinstance(item, dict):
        brief = item.get("brief") or item.get("prompt") or item.get("command") or json.dumps(item, indent=2)
        return item, brief
    return item, str(item)


def clean_repo_url(url: str) -> str:
    """Removes any embedded username:password or token credentials from a repository URL."""
    if not url:
        return ""
    url_clean = url.strip()
    if url_clean.startswith("git@"):
        return url_clean
    if "://" in url_clean:
        parsed = urllib.parse.urlsplit(url_clean)
        netloc = parsed.netloc
        if "@" in netloc:
            netloc = netloc.split("@")[-1]
        return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    return url_clean


def resolve_worker_branch(
    task_item: Any,
    task_index: int,
    session_id: Optional[str] = None,
) -> str:
    explicit_branch = task_item.get("branch") if isinstance(task_item, dict) else None
    if explicit_branch and str(explicit_branch).strip():
        return str(explicit_branch).strip()

    if session_id is None:
        session_id = (
            os.environ.get("SWARM_SESSION_ID")
            or os.environ.get("SESSION_ID")
            or ""
        ).strip()
    else:
        session_id = str(session_id).strip()

    if session_id:
        return f"agystack/{session_id}/worker-{task_index}"
    return f"worker-{task_index}"


def build_authenticated_git_url(repo_url: str, gh_token: str) -> str:
    repo_clean = repo_url.strip()
    if repo_clean.startswith("git@github.com:"):
        path = repo_clean[len("git@github.com:") :]
        return f"https://x-access-token:{gh_token}@github.com/{path}"
    if repo_clean.startswith("https://"):
        parsed = urllib.parse.urlsplit(repo_clean)
        netloc = parsed.netloc
        if "@" in netloc:
            netloc = netloc.split("@")[-1]
        return f"https://x-access-token:{gh_token}@{netloc}{parsed.path}"
    if repo_clean.startswith("http://"):
        parsed = urllib.parse.urlsplit(repo_clean)
        netloc = parsed.netloc
        if "@" in netloc:
            netloc = netloc.split("@")[-1]
        return f"http://x-access-token:{gh_token}@{netloc}{parsed.path}"
    if "/" in repo_clean and not repo_clean.startswith("/"):
        return f"https://x-access-token:{gh_token}@github.com/{repo_clean.rstrip('.git')}.git"
    return repo_clean


def clone_and_checkout_task(
    repo_url: str,
    gh_token: str,
    branch_name: str,
    repo_dir: Path,
    depth: int = 50,
    base_branch: Optional[str] = None,
) -> None:
    """
    Clones the repository using authenticated credentials, scrubs credentials from remote.origin.url
    so tokens are not retained in plaintext in .git/config, configures git identity, and checks out the task branch.
    """
    repo_path = Path(repo_dir)
    clean_url = clean_repo_url(repo_url)
    git_env = os.environ.copy()
    if gh_token:
        git_env["GH_TOKEN"] = gh_token
        cred_helper = '!f() { echo "username=x-access-token"; echo "password=$GH_TOKEN"; }; f'
        cmd = [
            "git",
            "-c", f"credential.helper={cred_helper}",
            "clone",
            f"--depth={depth}",
        ]
    else:
        cmd = ["git", "clone", f"--depth={depth}"]
    if base_branch:
        cmd.extend(["--branch", base_branch])
    cmd.extend([clean_url, str(repo_path)])
    run_command(cmd, env=git_env, check=True)
    run_command(["git", "remote", "set-url", "origin", clean_url], cwd=repo_path, check=True)
    run_command(["git", "config", "user.name", "Antigravity Cloud Worker"], cwd=repo_path, check=False)
    run_command(["git", "config", "user.email", "bot@antigravity.google"], cwd=repo_path, check=False)
    run_command(["git", "checkout", "-B", branch_name], cwd=repo_path, check=True)


def clone_from_source_bundle(
    source_bundle_uri: str,
    branch_name: str,
    repo_dir: Path,
    base_branch: Optional[str] = None,
    clean_origin_url: Optional[str] = None,
) -> None:
    """Clones from a staged git bundle in GCS without requiring GH_TOKEN."""
    repo_path = Path(repo_dir)
    bundle_bytes = _download_gcs_bytes(source_bundle_uri)
    with tempfile.NamedTemporaryFile(suffix=".bundle", delete=False) as tf:
        tf.write(bundle_bytes)
        bundle_path = Path(tf.name)
    try:
        clone_cmd = ["git", "clone"]
        if base_branch:
            heads_res = run_command(["git", "bundle", "list-heads", str(bundle_path)], check=False)
            target_ref = f"refs/heads/{base_branch}"
            has_target_ref = False
            if heads_res.returncode == 0:
                for line in (heads_res.stdout or "").splitlines():
                    parts = line.strip().split()
                    if len(parts) >= 2 and parts[1] == target_ref:
                        has_target_ref = True
                        break
            if has_target_ref:
                clone_cmd.extend(["--branch", base_branch])
        clone_cmd.extend([str(bundle_path), str(repo_path)])
        run_command(clone_cmd, check=True)
        if clean_origin_url and clean_origin_url != "gcs-source-bundle":
            run_command(["git", "remote", "set-url", "origin", clean_origin_url], cwd=repo_path, check=False)
        else:
            run_command(["git", "remote", "remove", "origin"], cwd=repo_path, check=False)
        run_command(["git", "config", "user.name", "Antigravity Cloud Worker"], cwd=repo_path, check=False)
        run_command(["git", "config", "user.email", "bot@antigravity.google"], cwd=repo_path, check=False)
        run_command(["git", "checkout", "-B", branch_name], cwd=repo_path, check=True)
    finally:
        bundle_path.unlink(missing_ok=True)


def run_command(
    cmd: List[str],
    cwd: Optional[Path] = None,
    check: bool = True,
    env: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=check,
        env=env,
    )


class ScoreMetricsResult(tuple):
    def __new__(cls, score: Optional[float], accuracy: Optional[float], latency_ms: Optional[float]):
        return super().__new__(cls, (score, accuracy, latency_ms))

    @property
    def score(self) -> Optional[float]:
        return self[0]

    @property
    def accuracy(self) -> Optional[float]:
        return self[1]

    @property
    def latency_ms(self) -> Optional[float]:
        return self[2]

    def get(self, key: str, default: Any = None) -> Any:
        if key == "score":
            return self[0] if self[0] is not None else default
        elif key == "accuracy":
            return self[1] if self[1] is not None else default
        elif key == "latency_ms":
            return self[2] if self[2] is not None else default
        return default


def parse_score_metrics(
    repo_dir: Path,
) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    score_file = repo_dir / "score.json"
    if not score_file.is_file():
        return ScoreMetricsResult(None, None, None)
    try:
        with open(score_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        score = data.get("score")
        metrics = data.get("metrics", {}) if isinstance(data.get("metrics"), dict) else {}
        if score is None and "score" in metrics:
            score = metrics.get("score")
        accuracy = (
            data.get("accuracy")
            if data.get("accuracy") is not None
            else metrics.get("accuracy")
        )
        latency_ms = (
            data.get("latency_ms")
            if data.get("latency_ms") is not None
            else metrics.get("latency_ms")
        )
        return ScoreMetricsResult(score, accuracy, latency_ms)
    except Exception:
        return ScoreMetricsResult(None, None, None)


DEFAULT_EXCLUDED_EXACT = {
    ".git",
    ".agystack",
    ".agents",
}

DEFAULT_EXCLUDED_DIRS = (
    ".git",
    ".agents",
    ".agystack",
    "node_modules",
    "target",
    "vendor",
    ".cargo",
    "dist",
    "build",
    ".venv",
    "__pycache__",
)


def is_candidate_file(
    path: str,
    explicit_candidates: Optional[List[str]] = None,
    explicit_excludes: Optional[List[str]] = None,
) -> bool:
    clean = path.strip().strip('"').replace("\\", "/")
    if clean.startswith("./"):
        clean = clean[2:]

    # Check explicit excludes first if provided
    if explicit_excludes:
        for ex in explicit_excludes:
            clean_ex = ex.strip().strip('"').replace("\\", "/")
            if clean_ex.startswith("./"):
                clean_ex = clean_ex[2:]
            clean_ex = clean_ex.rstrip("/")
            if clean == clean_ex or clean.startswith(f"{clean_ex}/"):
                return False

    # Check explicit candidates if provided
    if explicit_candidates is not None:
        matched = False
        for cand in explicit_candidates:
            clean_cand = cand.strip().strip('"').replace("\\", "/")
            if clean_cand.startswith("./"):
                clean_cand = clean_cand[2:]
            clean_cand = clean_cand.rstrip("/")
            if clean == clean_cand or clean.startswith(f"{clean_cand}/"):
                matched = True
                break
        if not matched:
            return False

    # Check default exact excluded files
    if clean in DEFAULT_EXCLUDED_EXACT:
        return False

    # Check default excluded directory prefixes
    for d in DEFAULT_EXCLUDED_DIRS:
        if clean == d or clean.startswith(f"{d}/"):
            return False

    return True


def parse_porcelain_status(stdout: str) -> List[str]:
    modified_files: List[str] = []
    if not stdout or not stdout.strip():
        return modified_files
    for line in stdout.splitlines():
        if len(line) > 3:
            raw_path = line[3:].strip()
            if " -> " in raw_path:
                raw_path = raw_path.split(" -> ")[-1].strip()
            if raw_path:
                modified_files.append(raw_path)
    return modified_files


from worker.execution import ExecutionLimits, evaluate_agent_status, limits_for_task, run_bounded_shell, write_diagnostic

from worker.partner_engine import (
    PARTNER_MODEL_ALIASES as PARTNER_MODEL_ALIASES,
    PARTNER_MODELS as PARTNER_MODELS,
    WORKSPACE_TOOLS as WORKSPACE_TOOLS,
    call_with_rate_limit_retry as call_with_rate_limit_retry,
    execute_claude_model_agent as execute_claude_model_agent,
    execute_deepseek_model_agent as execute_deepseek_model_agent,
    execute_fable_model_agent as execute_fable_model_agent,
    execute_openai_compat_agent as execute_openai_compat_agent,
    execute_partner_model_agent as execute_partner_model_agent,
    execute_workspace_tool as execute_workspace_tool,
    is_deepseek_model as is_deepseek_model,
    is_fable_model as is_fable_model,
    is_openai_compat_model as is_openai_compat_model,
    is_partner_model as is_partner_model,
    measure_partner_client_startup as measure_partner_client_startup,
)
def _strip_effort_suffix(model_str: str) -> str:
    if not model_str:
        return ""
    cleaned = model_str.strip()
    norm = cleaned.lower().replace("_", "-")
    for suffix in ("-xhigh", "-high", "-medium", "-low"):
        if norm.endswith(suffix) and len(cleaned) > len(suffix):
            return cleaned[: -len(suffix)]
    return cleaned


def resolve_worker_model(raw_model: Optional[str] = None, task_item: Any = None) -> str:
    """
    Resolves the worker model for a task, respecting per-task overrides in task_item,
    explicit raw_model / MODEL_OVERRIDE, and resolving tier aliases ('auto', 'inherit',
    'inherit-parent', 'flash', 'flash_lite', 'flash-lite', 'pro', and partner models).
    """
    candidate = ""
    if (
        isinstance(task_item, dict)
        and task_item.get("model")
        and isinstance(task_item["model"], str)
        and task_item["model"].strip()
    ):
        candidate = task_item["model"].strip()
    elif raw_model and raw_model.strip():
        candidate = raw_model.strip()
    else:
        candidate = os.environ.get("MODEL_OVERRIDE", "").strip()

    raw_default = (
        os.environ.get("DEFAULT_SWARM_MODEL", "").strip()
        or os.environ.get("DEFAULT_MODEL", "").strip()
    )
    stripped_default = _strip_effort_suffix(raw_default)
    inherit_tokens = {
        "inherit",
        "auto",
        "inherit-parent",
        "inherit_parent",
        "orchestrator",
        "gemini-pro-orchestrator",
        "gemini-pro-orchestrator-g1-pro",
        "gemini-pro-orchestrator-neon",
        "gemini-pro-orchestrator-carbon",
        "",
    }
    concrete_aliases = {
        "neon": "gemini-4-neon",
        "gemini-neon": "gemini-4-neon",
        "gemini-4-neon": "gemini-4-neon",
        "carbon": "gemini-4-carbon",
        "gemini-carbon": "gemini-4-carbon",
        "gemini-4-carbon": "gemini-4-carbon",
        "helium": "gemini-helium",
        "gemini-helium": "gemini-helium",
        "gemini-4-helium": "gemini-helium",
        "argon": "gemini-4-argon",
        "gemini-argon": "gemini-4-argon",
        "gemini-4-argon": "gemini-4-argon",
        "gemini-4": "gemini-4-argon",
        "hydrogen": "gemini-4-hydrogen",
        "gemini-hydrogen": "gemini-4-hydrogen",
        "gemini-4-hydrogen": "gemini-4-hydrogen",
        "flash": "gemini-helium",
        "pro": "gemini-3.1-pro",
        "flash_lite": "gemini-3.1-flash-lite",
        "flash-lite": "gemini-3.1-flash-lite",
        "gemini": "gemini-helium",
        "deepseek": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
        "deepseek-flash": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
        "deepseek-4.1": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
        "deepseek-v4.1": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
        "deepseek-4.1-flash": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
        "deepseek-v4.1-flash": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
        "deepseek-v4.1-flash-maas": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
        "deepseek-v4.1-flash-maas@001": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    }
    concrete_aliases.update(PARTNER_MODEL_ALIASES)

    norm_default = stripped_default.lower()
    if norm_default.replace("_", "-") in inherit_tokens:
        default_model = "gemini-helium"
    elif norm_default in concrete_aliases:
        default_model = concrete_aliases[norm_default]
    elif norm_default.replace("_", "-") in concrete_aliases:
        default_model = concrete_aliases[norm_default.replace("_", "-")]
    else:
        default_model = stripped_default

    alias_map = dict(concrete_aliases)
    for tok in inherit_tokens:
        alias_map[tok] = default_model

    stripped_candidate = _strip_effort_suffix(candidate)
    norm = stripped_candidate.lower()
    if norm in alias_map:
        return alias_map[norm]
    norm_hyphen = norm.replace("_", "-")
    if norm_hyphen in alias_map:
        return alias_map[norm_hyphen]
    return stripped_candidate


def _non_global_region(default: str) -> str:
    for env_key in ("GCP_REGION", "REGION"):
        val = os.environ.get(env_key, "").strip()
        if val and val != "global":
            return val
    return default


def _is_explicit_vertex_location() -> bool:
    return os.environ.get("VERTEXAI_LOCATION_EXPLICIT", "").strip().lower() in ("1", "true", "yes")


def _resolve_regional_partner_location(location: Optional[str]) -> Optional[str]:
    candidate = (location or "").strip()
    if candidate and candidate != "global":
        return candidate
    env_vloc = os.environ.get("VERTEXAI_LOCATION", "").strip()
    if not candidate and env_vloc and env_vloc != "global":
        return env_vloc
    if candidate == "global" or env_vloc == "global":
        return _non_global_region("us-east5")
    for env_key in ("GCP_REGION", "REGION"):
        val = os.environ.get(env_key, "").strip()
        if val == "global":
            return "us-east5"
        if val:
            return val
    return None


def _resolve_worker_vertex_location(resolved_model: str, location: Optional[str]) -> Optional[str]:
    if is_partner_model(resolved_model):
        return _resolve_regional_partner_location(location)

    explicit = _is_explicit_vertex_location()
    candidate = (location or os.environ.get("VERTEXAI_LOCATION") or "").strip()

    if is_deepseek_model(resolved_model) or resolved_model.lower().startswith(
        ("gemini-2.5", "gemini-3", "gemini-4", "gemini-helium", "gemini-neon", "gemini-carbon", "gemini-hydrogen")
    ):
        if explicit and candidate:
            return candidate
        return "global"

    if explicit and candidate:
        return candidate
    if candidate and candidate != "global":
        return candidate
    return _non_global_region("us-central1")


def execute_task(
    task_item: Any,
    task_brief: str,
    repo_dir: Path,
    model_override: str,
    api_key: str,
    use_vertex: bool = False,
    project: Optional[str] = None,
    location: Optional[str] = None,
    task_index: int = 0,
    messenger: Optional[Any] = None,
    orchestrator_timeout: float = 600.0,
    *,
    limits: Optional[ExecutionLimits] = None,
) -> Tuple[str, str]:
    task_type = "agent"
    if isinstance(task_item, dict):
        task_type = task_item.get("type", "agent")

    limits = limits or limits_for_task(task_item, command_default=900 if task_type == "command" else 300)

    # Command execution runner
    if task_type == "command":
        cmd_str = ""
        if isinstance(task_item, dict):
            cmd_str = task_item.get("command", "")
        if not cmd_str:
            cmd_str = task_brief

        cache_bucket = ""
        disable_cache = False
        input_paths: Any = (".",)
        if isinstance(task_item, dict):
            cache_bucket = str(task_item.get("action_cache_bucket") or "").strip()
            disable_cache = bool(task_item.get("disable_action_cache"))
            if task_item.get("cache_input_paths"):
                input_paths = tuple(str(p) for p in task_item["cache_input_paths"])
        if not cache_bucket:
            cache_bucket = (os.environ.get("AGYSTACK_ACTION_CACHE_BUCKET") or "").strip()

        cache_client = None
        cache_key = None
        if action_cache is not None and cache_bucket and not disable_cache:
            try:
                action_cache.enforce_inner_loop_only(environ=os.environ)
                key_spec = action_cache.build_action_key(
                    [cmd_str],
                    root=repo_dir,
                    input_paths=input_paths,
                )
                cache_key = key_spec.digest()
                cache_client = action_cache.GCSActionCache(
                    cache_bucket,
                    project_id=project or os.environ.get("VERTEXAI_PROJECT") or None,
                )
                cached = cache_client.get(cache_key, environ=os.environ)
                if cached is not None:
                    cached_out = cached.stdout + cached.stderr
                    emit_milestone(task_index, "CACHE_HIT", f"key={cache_key[:12]}")
                    emit_tool_result(task_index, "run_command", cached_out, success=cached.returncode == 0)
                    return ("PASS" if cached.returncode == 0 else "ISSUES"), cached_out
            except action_cache.CacheTrustBoundaryError as exc:
                emit_milestone(task_index, "CACHE_BYPASS", str(exc))
                cache_client = None
                cache_key = None
            except Exception as exc:
                print(f"Warning: action_cache read failed; running uncached: {exc}", flush=True)
                cache_client = None
                cache_key = None

        emit_user_input(task_index, cmd_str)
        emit_tool_invocation(task_index, "run_command", {"command": cmd_str})
        emit_milestone(task_index, "RUNNING_COMMAND", cmd_str)
        print(f"Executing command task: {cmd_str}", flush=True)
        t_start = time.monotonic()
        res, output = run_bounded_shell(cmd_str, repo_dir, limits.command_timeout_s)
        duration_s = max(0.0, time.monotonic() - t_start)
        if cache_client is not None and cache_key is not None and action_cache is not None:
            try:
                cache_client.put(
                    action_cache.make_result(cache_key, res.returncode, output, "", duration_s),
                    environ=os.environ,
                )
            except Exception as exc:
                print(f"Warning: action_cache put failed (non-fatal): {exc}", flush=True)
        emit_tool_result(task_index, "run_command", output, success=res.returncode == 0)
        return ("PASS" if res.returncode == 0 else "ISSUES"), output

    resolved_model = resolve_worker_model(raw_model=model_override, task_item=task_item)
    if is_openai_compat_model(resolved_model):
        emit_milestone(task_index, "RUNNING_AGENT", f"OpenAI-compatible agent ({resolved_model})")
        return execute_openai_compat_agent(
            model=resolved_model,
            task_brief=task_brief,
            repo_dir=repo_dir,
            task_item=task_item,
            task_index=task_index,
            limits=limits,
        )

    if is_deepseek_model(resolved_model):
        location_override = _resolve_worker_vertex_location(resolved_model, location) or "global"
        emit_milestone(task_index, "RUNNING_AGENT", f"Vertex Model Garden agent ({resolved_model})")
        prev_vertex_loc = os.environ.get("VERTEXAI_LOCATION")
        os.environ["VERTEXAI_LOCATION"] = location_override
        try:
            return execute_deepseek_model_agent(
                model=resolved_model,
                task_brief=task_brief,
                repo_dir=repo_dir,
                task_item=task_item,
                task_index=task_index,
                project=project,
                location=location_override,
                messenger=messenger,
                limits=limits,
            )
        finally:
            if prev_vertex_loc is None:
                os.environ.pop("VERTEXAI_LOCATION", None)
            else:
                os.environ["VERTEXAI_LOCATION"] = prev_vertex_loc

    if is_partner_model(resolved_model):
        partner_location = _resolve_worker_vertex_location(resolved_model, location)
        emit_milestone(task_index, "RUNNING_AGENT", f"Vertex Model Garden agent ({resolved_model})")
        return execute_partner_model_agent(
            model=resolved_model,
            task_brief=task_brief,
            repo_dir=repo_dir,
            task_item=task_item,
            task_index=task_index,
            project=project,
            location=partner_location,
            messenger=messenger,
            limits=limits,
        )

    # General Agent Execution using Google Antigravity SDK
    emit_milestone(task_index, "RUNNING_AGENT", f"Antigravity SDK agent ({resolved_model})")
    try:
        import asyncio
        from google.antigravity import Agent, LocalAgentConfig, CapabilitiesConfig, policy
        try:
            from google.antigravity.hooks import hooks
            from google.antigravity import types
        except (ImportError, AttributeError):
            hooks = None
            types = None

        capabilities = CapabilitiesConfig(
            allow_file_write=True,
            allow_shell_commands=True,
            allow_subagents=False,
        )
        policies = [policy.allow_all()]

        tracker = StagnancyTracker()
        custom_tools = []
        if messenger:
            ask_tool = create_ask_orchestrator_tool(
                messenger=messenger,
                task_index=task_index,
                timeout_seconds=orchestrator_timeout,
            )
            custom_tools.append(ask_tool)

        def _build_local_agent_config(target_model: str) -> Any:
            cfg_kwargs: Dict[str, Any] = {
                "model": target_model,
                "capabilities": capabilities,
                "workspace_dir": str(repo_dir),
                "policies": policies,
                "system_prompt": os.environ.get("AGYSTACK_WORKER_SYSTEM_PROMPT") or POTETO_WORKER_SYSTEM_PROMPT,
            }
            if custom_tools:
                cfg_kwargs["custom_tools"] = custom_tools

            if hooks is not None and types is not None:
                agent_hooks = create_agent_hooks(
                    messenger=messenger,
                    task_index=task_index,
                    tracker=tracker,
                    hooks_module=hooks,
                    types_module=types,
                )
                if agent_hooks:
                    cfg_kwargs["hooks"] = agent_hooks

            if use_vertex:
                resolved_project = (
                    project
                    or os.environ.get("VERTEXAI_PROJECT")
                    or os.environ.get("GCP_PROJECT")
                    or os.environ.get("PROJECT_ID")
                )
                resolved_location = _resolve_worker_vertex_location(target_model, location) or "us-central1"
                cfg_kwargs["vertex"] = True
                cfg_kwargs["project"] = resolved_project
                cfg_kwargs["location"] = resolved_location
                if api_key:
                    cfg_kwargs["api_key"] = api_key
            else:
                cfg_kwargs["api_key"] = api_key

            try:
                return LocalAgentConfig(**cfg_kwargs)
            except TypeError as exc:
                emit_milestone(task_index, "AGENT_FALLBACK", f"Dropped optional capabilities: {exc}")
                print(
                    f"Warning: LocalAgentConfig initialization failed with TypeError ({exc}). "
                    "Dropping custom_tools, system_prompt, and hooks for fallback compatibility.",
                    file=sys.stderr,
                )
                cfg_kwargs.pop("custom_tools", None)
                cfg_kwargs.pop("system_prompt", None)
                cfg_kwargs.pop("hooks", None)
                return LocalAgentConfig(**cfg_kwargs)

        emit_user_input(task_index, task_brief)

        def _invoke_antigravity(target_model: str) -> str:
            cfg = _build_local_agent_config(target_model)

            async def _run_agent_turn() -> str:
                async with Agent(config=cfg) as agent:
                    resp = await agent.chat(task_brief)
                    if hasattr(resp, "thinking") and resp.thinking:
                        emit_thought(task_index, str(resp.thinking))
                    elif hasattr(resp, "thoughts") and resp.thoughts:
                        emit_thought(task_index, str(resp.thoughts))
                    if hasattr(resp, "text"):
                        res = resp.text() if callable(resp.text) else resp.text
                        text = await res if asyncio.iscoroutine(res) else str(res)
                    else:
                        text = str(resp)
                    emit_agent_response(task_index, text)
                    return text

            return asyncio.run(_run_agent_turn())

        with TokenShield(task_index=task_index):
            agent_text, _effective_model = call_with_rate_limit_retry(
                _invoke_antigravity,
                primary_model=resolved_model,
                on_retry=lambda msg: emit_milestone(task_index, "RETRY", msg),
            )
        return evaluate_agent_status(agent_text)
    except ImportError:
        return "BLOCKED", "Missing dependency: google.antigravity Python package is not installed."
    except Exception as exc:
        return "ISSUES", f"Agent execution exception: {exc}"


def resolve_use_vertex(task_model: str, environ: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    if is_openai_compat_model(task_model):
        return False
    raw_flag = env.get("USE_VERTEX_AI", "").strip().lower()
    is_vertex_only = is_partner_model(task_model) or is_deepseek_model(task_model)
    if raw_flag in ("0", "false", "no"):
        if is_vertex_only:
            raise ValueError(
                f"--no-vertex / USE_VERTEX_AI=0 is incompatible with Vertex-only model '{task_model}'."
            )
        return False
    if is_vertex_only:
        return True
    return (
        raw_flag in ("1", "true", "yes")
        or bool(env.get("VERTEXAI_PROJECT", "").strip())
        or bool(env.get("GCP_PROJECT", "").strip())
    )


def _sanitize_run_token(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (raw or "").strip()).strip(".-")
    return cleaned[:48] or uuid.uuid4().hex[:12]


def _assert_safe_rmtree_target(target: Path, *, cwd: Optional[Path] = None) -> None:
    resolved_target = target.resolve()
    resolved_cwd = (cwd if cwd is not None else Path.cwd()).resolve()
    forbidden = {Path("/").resolve(), Path("/workspace").resolve()}
    try:
        forbidden.add(Path.home().resolve())
    except RuntimeError:
        pass
    if resolved_target in forbidden:
        raise RuntimeError(f"Refusing to delete protected workspace directory: {resolved_target}")
    if resolved_target == resolved_cwd or resolved_target in resolved_cwd.parents:
        raise RuntimeError(
            f"Refusing to delete active working directory or ancestor: {resolved_target} (cwd={resolved_cwd})"
        )


def _safe_cleanup_repo_dir(repo_dir: Path, *, cwd: Optional[Path] = None) -> None:
    if not repo_dir.exists():
        return
    _assert_safe_rmtree_target(repo_dir, cwd=cwd)
    import stat as _stat

    def _handle_rm_readonly(func, path_str, _exc):
        try:
            os.chmod(path_str, _stat.S_IWRITE | _stat.S_IREAD)
        except OSError:
            pass
        try:
            func(path_str)
        except OSError:
            pass

    try:
        shutil.rmtree(repo_dir, onexc=_handle_rm_readonly)
    except TypeError:
        shutil.rmtree(repo_dir, onerror=_handle_rm_readonly)


def allocate_worker_repo_dir(
    task_index: int,
    *,
    session_id: Optional[str] = None,
    work_base: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Path:
    env = os.environ if environ is None else environ
    if work_base is not None:
        base = Path(work_base)
    else:
        explicit_base = (env.get("AGYSTACK_WORK_BASE") or "").strip()
        if explicit_base:
            base = Path(explicit_base)
        elif Path("/workspace").exists() and not env.get("PYTEST_CURRENT_TEST"):
            base = Path("/workspace")
        else:
            base = Path(tempfile.gettempdir())
    raw_run_id = session_id or env.get("SWARM_SESSION_ID") or env.get("CLOUD_RUN_EXECUTION") or ""
    run_token = _sanitize_run_token(raw_run_id)
    return base / f"run-{run_token}-{os.getpid()}" / f"repo-task-{task_index}"


def main() -> None:
    task_index_str = os.environ.get("CLOUD_RUN_TASK_INDEX", "0")
    try:
        task_index = int(task_index_str)
    except ValueError:
        task_index = 0

    import logging

    logging.basicConfig(
        level=logging.INFO,
        format=f"[MILESTONE] [TASK {task_index}] [PHASE: %(levelname)s] %(name)s: %(message)s",
        force=True,
    )

    emit_milestone(task_index, "BOOTING")

    manifest_uri = os.environ.get("MANIFEST_URI", "").strip()
    manifest_raw = os.environ.get("TASK_MANIFEST", "")
    source_bundle_uri = os.environ.get("SOURCE_BUNDLE_URI", "").strip()
    repo_url = get_env_var("REPO_URL", default="", required=not bool(source_bundle_uri))
    gh_token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not gh_token and not source_bundle_uri:
        print("Warning: Missing GH_TOKEN. Proceeding with unauthenticated git operations.", file=sys.stderr)

    project = os.environ.get("VERTEXAI_PROJECT") or os.environ.get("GCP_PROJECT") or os.environ.get("PROJECT_ID")
    location = os.environ.get("VERTEXAI_LOCATION") or os.environ.get("GCP_REGION") or os.environ.get("REGION")
    model_override = os.environ.get("MODEL_OVERRIDE", "")

    try:
        task_item, task_brief = parse_task_manifest(
            manifest_raw=manifest_raw,
            task_index=task_index,
            manifest_uri=manifest_uri,
        )
    except Exception as exc:
        emit_milestone(task_index, "COMPLETE", "BLOCKED")
        print(
            f"[STATUS: BLOCKED]\nEvidence: Failed to parse task brief for index {task_index}: {exc}\nSummary: Manifest resolution failure.",
            flush=True,
        )
        sys.exit(1)

    limits = limits_for_task(task_item, command_default=900 if isinstance(task_item, dict) and task_item.get("type") == "command" else 300)

    task_model = resolve_worker_model(raw_model=model_override, task_item=task_item)
    try:
        use_vertex = resolve_use_vertex(task_model)
    except ValueError as exc:
        emit_milestone(task_index, "COMPLETE", "BLOCKED")
        print(
            f"[STATUS: BLOCKED]\nEvidence: {exc}\nSummary: Authentication configuration error.",
            flush=True,
        )
        sys.exit(1)
    gemini_api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    openai_compat_base_url = (
        os.environ.get("OPENAI_COMPAT_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or ""
    ).strip()
    if is_openai_compat_model(task_model):
        if not openai_compat_base_url:
            emit_milestone(task_index, "COMPLETE", "BLOCKED")
            print(
                "[STATUS: BLOCKED]\nEvidence: Missing OPENAI_COMPAT_BASE_URL (or OPENAI_BASE_URL) for openai-compat model.\nSummary: Authentication configuration error.",
                flush=True,
            )
            sys.exit(1)
    elif not use_vertex and not gemini_api_key:
        emit_milestone(task_index, "COMPLETE", "BLOCKED")
        print(
            "[STATUS: BLOCKED]\nEvidence: Missing authentication. Neither USE_VERTEX_AI nor GEMINI_API_KEY is provided.\nSummary: Authentication configuration error.",
            flush=True,
        )
        sys.exit(1)

    branch_name = resolve_worker_branch(task_item, task_index)

    base_branch = os.environ.get("BASE_BRANCH", "").strip() or None

    repo_dir = allocate_worker_repo_dir(task_index)
    _safe_cleanup_repo_dir(repo_dir)
    repo_dir.mkdir(parents=True, exist_ok=True)
    telemetry_log_path = Path(tempfile.gettempdir()) / f"agystack_telemetry_{task_index}_{os.getpid()}.json"
    os.environ.setdefault("AGYSTACK_TELEMETRY_LOG", str(telemetry_log_path))
    t_worker_start = time.monotonic()

    emit_milestone(task_index, "CLONING_REPO")
    try:
        if source_bundle_uri:
            clone_from_source_bundle(
                source_bundle_uri=source_bundle_uri,
                branch_name=branch_name,
                repo_dir=repo_dir,
                base_branch=base_branch,
                clean_origin_url=clean_repo_url(repo_url) if repo_url else None,
            )
        else:
            clone_and_checkout_task(
                repo_url=repo_url,
                gh_token=gh_token,
                branch_name=branch_name,
                repo_dir=repo_dir,
                base_branch=base_branch,
            )
    except (subprocess.CalledProcessError, RuntimeError, OSError) as exc:
        emit_milestone(task_index, "COMPLETE", "BLOCKED")
        raw_err = exc.stderr if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        err_msg = scrub_credentials(raw_err.replace(gh_token, "REDACTED") if gh_token and gh_token in raw_err else raw_err)
        rc_info = f"with code {exc.returncode}: " if isinstance(exc, subprocess.CalledProcessError) else ": "
        print(
            f"[STATUS: BLOCKED]\nEvidence: git clone failed {rc_info}{err_msg.strip()}\nSummary: Failed to clone repository.",
            flush=True,
        )
        sys.exit(1)

    os.chdir(repo_dir)
    t_repo_ready = time.monotonic()
    emit_milestone(task_index, "REPO_READY")

    # Scrub credentials from environment before running bootstrap hooks or agent commands
    for tok_var in ("GH_TOKEN", "GITHUB_TOKEN"):
        if tok_var in os.environ:
            del os.environ[tok_var]

    # Repository bootstrap hook: check for .agystack/setup.sh or .agents/scripts/bootstrap-worker.sh
    bootstrap_hooks = [
        repo_dir / ".agystack" / "setup.sh",
        repo_dir / ".agents" / "scripts" / "bootstrap-worker.sh",
    ]
    for hook in bootstrap_hooks:
        if hook.is_file():
            emit_milestone(task_index, "BOOTSTRAP_HOOK", str(hook.relative_to(repo_dir)))
            print(f"Executing repository bootstrap hook: {hook}", flush=True)
            hook_proc = subprocess.run(
                ["bash", str(hook)],
                cwd=repo_dir,
                capture_output=True,
                text=True,
            )
            if hook_proc.returncode != 0:
                print(f"Warning: Bootstrap hook {hook.name} exited with code {hook_proc.returncode}:\n{hook_proc.stderr}", file=sys.stderr)
            else:
                print(f"Bootstrap hook {hook.name} completed successfully.", flush=True)
            break

    gcs_bucket = (
        os.environ.get("GCS_BUCKET", "").strip()
        or os.environ.get("GCS_RESULTS_BUCKET", "").strip()
    )
    session_id = (
        os.environ.get("SWARM_SESSION_ID", "").strip()
        or os.environ.get("SESSION_ID", "").strip()
        or "default"
    )
    timeout_str = os.environ.get("ORCHESTRATOR_TIMEOUT", "").strip()
    try:
        orchestrator_timeout = float(timeout_str) if timeout_str else 600.0
    except ValueError:
        orchestrator_timeout = 600.0

    messenger = None
    if gcs_bucket and StorageMessenger is not None:
        try:
            messenger = StorageMessenger(
                bucket_name=gcs_bucket,
                session_id=session_id,
                task_index=task_index,
                is_worker=True,
            )
        except Exception as exc:
            print(f"Warning: Failed to initialize StorageMessenger: {exc}", file=sys.stderr)

    agent_status, agent_summary = execute_task(
        task_item=task_item,
        task_brief=task_brief,
        repo_dir=repo_dir,
        model_override=model_override,
        api_key=gemini_api_key,
        use_vertex=use_vertex,
        project=project,
        location=location,
        task_index=task_index,
        messenger=messenger,
        orchestrator_timeout=orchestrator_timeout,
        limits=limits,
    )

    agent_summary = scrub_credentials(agent_summary)
    write_diagnostic(repo_dir, "agent-result", agent_summary)

    score, accuracy, latency_ms = parse_score_metrics(repo_dir)
    gcs_bucket = os.environ.get("GCS_RESULTS_BUCKET", "").strip()
    gcs_prefix = os.environ.get("GCS_PREFIX", "").strip()
    gcs_uris: Dict[str, str] = {}

    commit_sha = ""
    diff_stat = ""
    changes_pushed = False

    # Inspect git modifications
    status_res = run_command(["git", "status", "--porcelain"], cwd=repo_dir, check=False)
    modified_files = parse_porcelain_status(status_res.stdout) if status_res.returncode == 0 else []

    explicit_candidates = None
    explicit_excludes = None
    if isinstance(task_item, dict):
        explicit_candidates = task_item.get("candidate_files")
        explicit_excludes = task_item.get("exclude_files")

    candidate_files = [
        f for f in modified_files
        if is_candidate_file(f, explicit_candidates=explicit_candidates, explicit_excludes=explicit_excludes)
    ]

    verify_cmd_str = None
    if isinstance(task_item, dict):
        verify_cmd_str = task_item.get("verify_command")
    if not verify_cmd_str:
        verify_cmd_str = os.environ.get("DEFAULT_VERIFY_COMMAND", "").strip() or None

    post_task_aborts: List[Tuple[str, Optional[int]]] = []
    late_steer_messages: List[str] = []
    late_steer_seqs: List[int] = []
    if messenger:
        try:
            steer_envelopes = messenger.check_steer_instructions() or []
            for s_env in steer_envelopes:
                instruction = ""
                if isinstance(s_env, str):
                    instruction = s_env
                elif isinstance(s_env, dict):
                    instruction = s_env.get("instruction") or s_env.get("text") or ""
                elif hasattr(s_env, "payload") and isinstance(s_env.payload, dict):
                    instruction = s_env.payload.get("instruction") or s_env.payload.get("text") or ""
                if not instruction:
                    continue
                raw_seq = s_env.get("seq") if isinstance(s_env, dict) else getattr(s_env, "seq", None)
                seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None
                trimmed = instruction.strip()
                if trimmed.startswith("ABORT") or trimmed.startswith("CANCEL"):
                    post_task_aborts.append((instruction, seq))
                else:
                    late_steer_messages.append(instruction)
                    if seq is not None:
                        late_steer_seqs.append(seq)
        except Exception as exc:
            print(f"Warning: Failed to check steer instructions: {exc}", file=sys.stderr)

    if post_task_aborts:
        for abort_inst, _ in post_task_aborts:
            emit_milestone(task_index, "ABORT_REQUESTED", abort_inst)
        abort_summary = "; ".join(inst for inst, _ in post_task_aborts)
        agent_status = "BLOCKED"
        agent_summary += f"\n[Execution Aborted After Agent Exit]: {abort_summary}"
        candidate_files = []
        if late_steer_seqs and hasattr(messenger, "release_unapplied_steers"):
            messenger.release_unapplied_steers(late_steer_seqs)
        if hasattr(messenger, "ack_steer_instruction"):
            for _, abort_seq in post_task_aborts:
                if abort_seq is not None:
                    messenger.ack_steer_instruction(abort_seq)
    elif late_steer_messages:
        if late_steer_seqs and hasattr(messenger, "release_unapplied_steers"):
            messenger.release_unapplied_steers(late_steer_seqs)
        for late_inst in late_steer_messages:
            emit_milestone(task_index, "LATE_STEER_UNAPPLIED", late_inst[:80])
        print(
            f"Notice: {len(late_steer_messages)} late steering instruction(s) arrived after execute_task exited and were not applied.",
            flush=True,
        )

    if agent_status == "PASS" and verify_cmd_str:
        emit_milestone(task_index, "VALIDATING_CANDIDATE")
        test_check, verify_output = run_bounded_shell(
            verify_cmd_str, repo_dir, limits.verify_timeout_s, label="verification",
        )
        agent_summary += f"\nVerification:\n{verify_output}"
        if test_check.returncode != 0:
            agent_status = "ISSUES"
            diff_stat = f"Commit rejected: Candidate failed verification command (exit code {test_check.returncode})."

    if agent_status == "PASS" and candidate_files:
        try:
            for cand_file in candidate_files:
                run_command(["git", "add", "--", cand_file], cwd=repo_dir, check=True)
            cached_diff = run_command(["git", "diff", "--cached", "--name-only"], cwd=repo_dir, check=False)
            if not cached_diff.stdout.strip():
                diff_stat = "Commit skipped: No candidate changes staged."
                print("Notice: No candidate changes staged; skipping git commit.", file=sys.stderr)
            else:
                commit_msg = f"worker-{task_index}: execute swarm brief"
                run_command(["git", "commit", "-m", commit_msg], cwd=repo_dir, check=True)
                commit_res = run_command(["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True)
                commit_sha = commit_res.stdout.strip()
                diff_res = run_command(["git", "diff", "--stat", "HEAD~1", "HEAD"], cwd=repo_dir, check=False)
                diff_stat = diff_res.stdout.strip()
        except subprocess.CalledProcessError as exc:
            agent_status = "ISSUES"
            commit_sha = None
            err_text = (exc.stderr or str(exc)).strip()
            diff_stat = f"Commit failed: {err_text}"
            err_msg = exc.stderr.replace(gh_token, "REDACTED") if gh_token and gh_token in exc.stderr else err_text
            print(f"Warning: Git commit preparation failed: {err_msg}", file=sys.stderr)
    elif agent_status != "PASS":
        diff_stat = f"Commit skipped: worker status is {agent_status} (PASS required; ghost commits prohibited)."
        print(f"Notice: Agent status is {agent_status}. Skipping git commit.", file=sys.stderr)
    else:
        diff_stat = "Commit skipped: No candidate files modified outside bootstrap scaffolding."
        print("Notice: No candidate modifications outside bootstrap files; skipping git commit.", file=sys.stderr)

    final_status = agent_status
    now_mono = time.monotonic()
    tok_metrics: Dict[str, Any] = {}
    tlog_env = (os.environ.get("AGYSTACK_TELEMETRY_LOG") or os.environ.get("ARENA_TELEMETRY_LOG") or "").strip()
    if tlog_env:
        tlog_file = Path(tlog_env)
        if tlog_file.is_file():
            try:
                loaded_metrics = json.loads(tlog_file.read_text(encoding="utf-8"))
                if isinstance(loaded_metrics, dict):
                    tok_metrics = loaded_metrics
            except (OSError, ValueError):
                pass
            finally:
                try:
                    tlog_file.unlink(missing_ok=True)
                except OSError:
                    pass
    telemetry_metrics: Dict[str, Any] = {
        "clone_or_stage_s": round(t_repo_ready - t_worker_start, 4),
        "exec_s": round(now_mono - t_repo_ready, 4),
        "total_worker_s": round(now_mono - t_worker_start, 4),
        "peak_rss_mib": _read_peak_rss_mib(),
        **tok_metrics,
    }
    status_payload = {
        "task_index": task_index,
        "status": final_status,
        "summary": agent_summary.strip(),
        "score": score,
        "candidate_files": candidate_files,
        "session_id": session_id,
        "telemetry_metrics": telemetry_metrics,
    }
    status_file = repo_dir / "status.json"
    status_file.write_text(json.dumps(status_payload, indent=2), encoding="utf-8")

    effective_bucket = gcs_bucket or os.environ.get("GCS_BUCKET", "").strip()
    is_cloud = bool(os.environ.get("CLOUD_RUN_TASK_INDEX") or os.environ.get("SWARM_SESSION_ID") or os.environ.get("K_SERVICE"))

    if is_cloud and candidate_files and not effective_bucket:
        final_status = "ISSUES"
        fail_evidence = "Fail-closed: No GCS bucket configured for cloud swarm worker. Candidate patch cannot be delivered under zero-push architecture."
        agent_summary += f"\n{fail_evidence}"
        print(f"Warning: {fail_evidence}", file=sys.stderr)
        status_payload["status"] = final_status
        status_payload["summary"] = agent_summary.strip()
        status_payload["evidence"] = fail_evidence
        status_file.write_text(json.dumps(status_payload, indent=2), encoding="utf-8")

    upload_failed = False
    gcs_uris = {}
    if effective_bucket:
        try:
            sys.path.insert(0, str(Path(__file__).parent))
            import storage_uploader

            gcs_uris = storage_uploader.upload_run_artifacts(
                bucket_name=effective_bucket,
                prefix=gcs_prefix,
                repo_dir=repo_dir,
                task_index=task_index,
                status=final_status,
                candidate_files=candidate_files,
                commit_sha=commit_sha,
                evidence_files=task_item.get("evidence_files", []) if isinstance(task_item, dict) else [],
            )
            if gcs_uris:
                emit_milestone(task_index, "ARTIFACTS_UPLOADED")
                print("[MILESTONE] ARTIFACTS_UPLOADED", flush=True)
        except Exception as exc:
            print(f"Warning: GCS upload failed: {exc}", file=sys.stderr)
            upload_failed = True

        # Synchronize local status if storage_uploader overrode it
        if status_file.is_file():
            try:
                disk_status = json.loads(status_file.read_text(encoding="utf-8"))
                if disk_status.get("status") and disk_status.get("status") != final_status:
                    final_status = disk_status.get("status")
            except Exception:
                pass

        if final_status == "PASS":
            if upload_failed or "status.json" not in gcs_uris or (candidate_files and "patch.diff" not in gcs_uris):
                final_status = "ISSUES"
                fail_evidence = "Artifact upload to GCS failed; candidate patch could not be preserved."
                agent_summary += f"\n{fail_evidence}"
                print(f"Warning: {fail_evidence}", file=sys.stderr)
                status_payload["status"] = final_status
                status_payload["summary"] = agent_summary.strip()
                status_payload["evidence"] = fail_evidence
                status_file.write_text(json.dumps(status_payload, indent=2), encoding="utf-8")

    # Zero-push container architecture: cloud workers never push candidate branches to git remote.
    changes_pushed = False

    emit_milestone(task_index, "COMPLETE", final_status)
    print("=" * 80)
    print("Evidence:")
    print(f"- Task Index: {task_index}")
    print(f"- Branch: {branch_name}")
    print(f"- Commit SHA: {commit_sha or 'N/A'}")
    print(f"- Changes Pushed: {changes_pushed}")
    if score is not None:
        print(f"- Score: {score}")
    if accuracy is not None:
        print(f"- Accuracy: {accuracy}")
    if latency_ms is not None:
        print(f"- Latency: {latency_ms}ms")
    score_file = repo_dir / "score.json"
    if score_file.is_file():
        try:
            score_data = score_file.read_text(encoding="utf-8").strip()
            print(f"- Slice JSON: {json.dumps(json.loads(score_data))}")
        except Exception:
            pass
    if gcs_uris:
        print(f"- GCS Artifacts: {json.dumps(gcs_uris)}")
    if "status.json" in gcs_uris:
        print(f"- GCS Status: {gcs_uris['status.json']}")
    if "patch.diff" in gcs_uris:
        print(f"- GCS Patch: {gcs_uris['patch.diff']}")
    if "score.json" in gcs_uris:
        print(f"- GCS Score: {gcs_uris['score.json']}")
    print(f"- Diff Stat:\n{diff_stat}")
    print("Summary:")
    for summary_line in agent_summary.strip().splitlines():
        print(f"> {summary_line}")
    print("=" * 80)
    print(f"[STATUS: {final_status}]", flush=True)
    if final_status != "PASS":
        sys.exit(1)


if __name__ == "__main__":
    main()
