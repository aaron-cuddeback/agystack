#!/usr/bin/env python3
"""
CLI dispatcher script called by /cloud-swarm or /orchestrate to launch Cloud Run Job
for parallel swarm agent execution.
Constructs and executes gcloud run jobs execute, streams status, and aggregates results.
"""

import argparse
import errno
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union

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
    from worker.partner_engine import PARTNER_MODEL_ALIASES, is_partner_model
except ImportError:
    is_partner_model = None
    PARTNER_MODEL_ALIASES = {}

try:
    from worker.execution import LIMIT_ENV, TERMINAL_STATES, resolve_execution_limits
except ImportError:
    LIMIT_ENV = {}
    TERMINAL_STATES = set()
    resolve_execution_limits = None

import action_cache
import exec_router
import spot_runner


TIER3_DEDICATED_MODELS = {
    "glm-5-3-flash",
    "glm-5.3-flash",
    "glm-5.3",
    "llama-3.3-70b",
    "llama-3.3-70b-instruct",
    "llama-3.3",
}
DEEPSEEK_CANONICAL_ALIASES = {
    "deepseek",
    "deepseek-flash",
    "deepseek-4.1",
    "deepseek-v4.1",
    "deepseek-4.1-flash",
    "deepseek-v4.1-flash",
    "deepseek-v4.1-flash-maas",
    "deepseek-v4.1-flash-maas@001",
}


DEFAULT_MAX_CLOUD_TASKS = 16
HARD_MAX_CLOUD_TASKS = 32
POLICY_ABS_MAX_CLOUD_TASKS = 64
CLOUD_POLICY_FILENAME = ".agystack-cloud-policy.json"
_CREDENTIAL_KEY_NAMES = frozenset({
    "gh_token",
    "github_token",
    "gemini_api_key",
    "cloudsdk_auth_access_token",
    "access_token",
    "api_key",
    "oauth_token",
    "gcs_oauth_token",
    "google_oauth_access_token",
})
_PLAINTEXT_SECRET_TOKEN_RE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[0-9A-Za-z_]{20,}|AIza[0-9A-Za-z_-]{20,}|ya29\.[0-9A-Za-z._-]+|Bearer\s+[A-Za-z0-9_.\-=+/]+)"
)
_SECRET_MANAGER_REF_RE = re.compile(
    r"^(?:projects/[A-Za-z0-9_-]+/secrets/[A-Za-z0-9_-]+(?:/versions/[A-Za-z0-9_-]+)?|[A-Za-z0-9_-]+(?::(?:latest|[0-9]+))?)$"
)
_BILLING_PROJECT_OMITTED_TOP_GROUPS = frozenset({
    "projects",
    "services",
    "organizations",
    "billing",
    "version",
    "help",
    "info",
    "init",
    "components",
    "config",
    "auth",
})
_GCLOUD_VALUE_FLAGS = frozenset({
    "--project",
    "--region",
    "--zone",
    "--format",
    "--filter",
    "--billing-project",
    "--limit",
    "--location",
    "--order",
})
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _is_truthy(val: Optional[str]) -> bool:
    return bool(val and val.strip().lower() in ("1", "true", "yes", "on"))


def _is_remote_env_auth_active(environ: Optional[Dict[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    return bool(
        (env.get("CLOUDSDK_AUTH_ACCESS_TOKEN") or "").strip()
        or (env.get("CLOUDSDK_AUTH_ACCESS_TOKEN_FILE") or "").strip()
    )


def _resolve_billing_project(
    project: Optional[str] = None,
    runtime_cfg: Optional[Dict[str, Any]] = None,
    environ: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    if project and str(project).strip():
        return str(project).strip()
    env = os.environ if environ is None else environ
    for env_key in (
        "CLOUDSDK_BILLING_QUOTA_PROJECT",
        "GOOGLE_CLOUD_PROJECT",
        "GCP_PROJECT",
        "VERTEXAI_PROJECT",
        "CLOUDSDK_CORE_PROJECT",
    ):
        val = (env.get(env_key) or "").strip()
        if val:
            return val
    if isinstance(runtime_cfg, dict):
        cfg_proj = str(runtime_cfg.get("project_id") or "").strip()
        if cfg_proj:
            return cfg_proj
    return None


def _gcloud_bin_for_subprocess(*, preserve_posix_name: bool = False) -> str:
    if preserve_posix_name and os.name != "nt":
        return "gcloud"
    return shutil.which("gcloud") or "gcloud"


def with_billing_project(
    cmd: Sequence[str],
    project: Optional[str] = None,
    environ: Optional[Dict[str, str]] = None,
    runtime_cfg: Optional[Dict[str, Any]] = None,
) -> List[str]:
    cmd_list = list(cmd)
    if not cmd_list or not cmd_list[0]:
        return cmd_list
    if Path(str(cmd_list[0]).replace("\\", "/")).stem.lower() != "gcloud":
        return cmd_list
    env = os.environ if environ is None else environ
    if not _is_remote_env_auth_active(env):
        return cmd_list
    if any(str(a) == "--billing-project" or str(a).startswith("--billing-project=") for a in cmd_list):
        return cmd_list

    subpath: List[str] = []
    skip_next = False
    for token in cmd_list[1:]:
        s = str(token)
        if skip_next:
            skip_next = False
            continue
        if s.startswith("--"):
            if "=" not in s and s in _GCLOUD_VALUE_FLAGS:
                skip_next = True
            continue
        if s.startswith("-"):
            continue
        if "://" in s or "/" in s:
            break
        subpath.append(s)
        if len(subpath) >= 4:
            break
    if not subpath or subpath[0] in _BILLING_PROJECT_OMITTED_TOP_GROUPS:
        return cmd_list
    if subpath[:2] in (["alpha", "express"], ["beta", "express"]):
        return cmd_list
    if subpath[:4] == ["resource-manager", "tags", "bindings", "list"]:
        return cmd_list

    cmd_project = None
    for idx, arg in enumerate(cmd_list):
        s_arg = str(arg)
        if s_arg.startswith("--project="):
            cmd_project = s_arg.split("=", 1)[1].strip()
            break
        if s_arg == "--project" and idx + 1 < len(cmd_list):
            cmd_project = str(cmd_list[idx + 1]).strip()
            break
    resolved = _resolve_billing_project(project=cmd_project or project, runtime_cfg=runtime_cfg, environ=env)
    if resolved:
        cmd_list.append(f"--billing-project={resolved}")
    return cmd_list


def get_gcp_access_token() -> str:
    token_file = (os.environ.get("CLOUDSDK_AUTH_ACCESS_TOKEN_FILE") or "").strip()
    if token_file:
        try:
            tf_path = Path(token_file)
            if tf_path.is_file():
                tok = tf_path.read_text(encoding="utf-8").strip()
                if tok:
                    return tok
        except Exception:
            pass
    env_tok = (os.environ.get("CLOUDSDK_AUTH_ACCESS_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    try:
        gcloud_bin = shutil.which("gcloud") or "gcloud"
        token_cmd = subprocess.run(
            [gcloud_bin, "auth", "print-access-token"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if token_cmd.returncode == 0 and token_cmd.stdout.strip():
            return token_cmd.stdout.strip()
    except Exception:
        pass
    return ""


def _validate_runtime_config_data(data: Any) -> List[str]:
    try:
        setup_rt = _import_setup_runtime()
        if hasattr(setup_rt, "validate_runtime_config"):
            return setup_rt.validate_runtime_config(data)
    except Exception:
        pass
    if not isinstance(data, dict):
        return ["agystack-runtime.json root must be a JSON object"]
    errors: List[str] = []
    for k, v in data.items():
        if str(k).strip().lower() in _CREDENTIAL_KEY_NAMES:
            errors.append(f"Plaintext credential field {k!r} is forbidden in agystack-runtime.json")
        elif isinstance(v, str) and _PLAINTEXT_SECRET_TOKEN_RE.search(v):
            errors.append(f"Plaintext token value detected in agystack-runtime.json field {k!r}")
    return errors


def find_runtime_config(*, raise_on_invalid: bool = False) -> Optional[Dict[str, Any]]:
    paths_to_check = [
        Path("agystack-runtime.json"),
        Path(".agents/plugins/agystack/agystack-runtime.json"),
        Path(os.path.expanduser("~/.gemini/config/plugins/agystack/agystack-runtime.json")),
        Path(os.path.expanduser("~/.gemini/skills/agystack/agystack-runtime.json")),
        Path(os.path.expanduser("~/.gemini/skills/agystack-runtime.json")),
    ]
    for path in paths_to_check:
        if path.is_file():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as exc:
                if raise_on_invalid:
                    raise ValueError(f"Invalid JSON in runtime config at {path}: {exc}") from exc
                print(f"Warning: Failed to parse runtime config at {path}: {exc}", file=sys.stderr)
                continue
            errors = _validate_runtime_config_data(data)
            if errors:
                if raise_on_invalid:
                    raise ValueError(f"Invalid runtime config at {path}: {'; '.join(errors)}")
                print(f"Warning: Invalid runtime config at {path}: {'; '.join(errors)}", file=sys.stderr)
                return None
            return data
    return None


def get_git_remote_url(repo_dir: Optional[Path] = None) -> str:
    try:
        cmd = ["git"]
        if repo_dir is not None:
            cmd.extend(["-C", str(repo_dir)])
        cmd.extend(["config", "--get", "remote.origin.url"])
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout.strip()
    except Exception:
        return ""


def get_gh_token() -> str:
    # VM GH_TOKEN forwarding and `gh auth token` harvesting are strictly prohibited.
    return ""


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


def load_manifest(manifest_path_or_str: str) -> List[Any]:
    if not manifest_path_or_str:
        return []
    p = Path(manifest_path_or_str)
    if p.is_file():
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = json.loads(manifest_path_or_str)

    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if "tasks" in data and isinstance(data["tasks"], list):
            return data["tasks"]
        if "briefs" in data and isinstance(data["briefs"], list):
            return data["briefs"]
        return [data]
    return [data]


def stage_manifest(
    manifest_data: Any,
    bucket_name: str,
    session_id: str,
    dry_run: bool = False,
    project: Optional[str] = None,
) -> Optional[str]:
    """
    Uploads serialized manifest JSON to gs://<bucket_name>/swarms/<session_id>/manifest.json.
    Returns the gs:// URI if successful, or None on failure (falling back to TASK_MANIFEST).
    """
    if not bucket_name:
        return None

    if isinstance(manifest_data, str):
        manifest_json = manifest_data
    else:
        manifest_json = json.dumps(manifest_data)

    if not manifest_json.strip():
        return None

    clean_bucket = bucket_name.strip()
    object_name = f"swarms/{session_id}/manifest.json"
    manifest_uri = f"gs://{clean_bucket}/{object_name}"

    if dry_run:
        return manifest_uri

    # 1. Local testing mock directory
    local_dir = os.environ.get("STORAGE_MESSENGER_LOCAL_DIR")
    if local_dir:
        local_path = Path(local_dir) / clean_bucket / object_name
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_text(manifest_json, encoding="utf-8")
        return manifest_uri

    user_project = _resolve_billing_project(project=project)

    # 2. Try storage_uploader.upload_artifact or upload_to_gcs
    try:
        import storage_uploader

        if hasattr(storage_uploader, "upload_artifact"):
            if storage_uploader.upload_artifact(
                clean_bucket, object_name, manifest_json, "application/json", project=user_project
            ):
                return manifest_uri
    except Exception:
        pass

    # 3. Try google.cloud.storage
    try:
        from google.cloud import storage

        client = storage.Client(project=user_project) if user_project else storage.Client()
        bucket = client.bucket(clean_bucket)
        blob = bucket.blob(object_name)
        blob.upload_from_string(manifest_json, content_type="application/json")
        return manifest_uri
    except Exception:
        pass

    # 4. Try storage_uploader.upload_to_gcs via tempfile
    try:
        import tempfile
        import storage_uploader

        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
            tf.write(manifest_json)
            temp_path = Path(tf.name)
        try:
            if storage_uploader.upload_to_gcs(clean_bucket, object_name, temp_path, project=user_project):
                return manifest_uri
        finally:
            temp_path.unlink(missing_ok=True)
    except Exception:
        pass

    # 5. Try gcloud storage cp
    try:
        import tempfile

        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
            tf.write(manifest_json)
            temp_path = Path(tf.name)
        try:
            gcloud_bin = _gcloud_bin_for_subprocess()
            cp_cmd = with_billing_project(
                [gcloud_bin, "storage", "cp", str(temp_path), manifest_uri],
                project=user_project,
            )
            res = subprocess.run(
                cp_cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            if res.returncode == 0:
                return manifest_uri
        finally:
            temp_path.unlink(missing_ok=True)
    except Exception:
        pass

    return None


def stage_source_bundle(
    repo_dir: Path,
    bucket_name: str,
    session_id: str,
    *,
    base_branch: Optional[str] = None,
    dry_run: bool = False,
    project: Optional[str] = None,
) -> str:
    """Create a clean git bundle (committed history only, no .git/config or untracked secrets) and stage to GCS."""
    if not bucket_name or not bucket_name.strip():
        raise RuntimeError("GCS bucket is required for --source-bundle-gcs staging.")

    clean_bucket = bucket_name.strip()
    object_name = f"swarms/{session_id}/source.bundle"
    bundle_uri = f"gs://{clean_bucket}/{object_name}"
    if dry_run:
        return bundle_uri

    import tempfile

    refs = ["HEAD"]
    if base_branch:
        ref_check = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--verify", f"refs/heads/{base_branch}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if ref_check.returncode == 0:
            refs.append(f"refs/heads/{base_branch}")

    with tempfile.NamedTemporaryFile(suffix=".bundle", delete=False) as tf:
        bundle_path = Path(tf.name)
    try:
        bundle_res = subprocess.run(
            ["git", "-C", str(repo_dir), "bundle", "create", str(bundle_path), *refs],
            capture_output=True,
            text=True,
            check=False,
        )
        if bundle_res.returncode != 0 or not bundle_path.is_file() or bundle_path.stat().st_size == 0:
            err = (bundle_res.stderr or bundle_res.stdout or "").strip()
            raise RuntimeError(f"Failed to create clean git bundle from {repo_dir}: {err}")

        local_dir = os.environ.get("STORAGE_MESSENGER_LOCAL_DIR")
        if local_dir:
            import shutil

            dest = Path(local_dir) / clean_bucket / object_name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bundle_path, dest)
            return bundle_uri

        user_project = _resolve_billing_project(project=project)
        try:
            import storage_uploader

            if storage_uploader.upload_to_gcs(clean_bucket, object_name, bundle_path, project=user_project):
                return bundle_uri
        except Exception:
            pass

        try:
            from google.cloud import storage

            client = storage.Client(project=user_project) if user_project else storage.Client()
            bucket = client.bucket(clean_bucket)
            blob = bucket.blob(object_name)
            blob.upload_from_filename(str(bundle_path))
            return bundle_uri
        except Exception:
            pass

        gcloud_bin = _gcloud_bin_for_subprocess()
        cp_cmd = with_billing_project(
            [gcloud_bin, "storage", "cp", str(bundle_path), bundle_uri],
            project=user_project,
        )
        res = subprocess.run(cp_cmd, capture_output=True, text=True, check=False, timeout=30)
        if res.returncode == 0:
            return bundle_uri

        raise RuntimeError(f"Failed to upload source bundle to {bundle_uri}")
    finally:
        bundle_path.unlink(missing_ok=True)


def extract_secret_keys(*secret_sources: Any) -> Set[str]:
    keys: Set[str] = set()
    for source in secret_sources:
        if not source:
            continue
        if isinstance(source, dict):
            for k in source.keys():
                if k:
                    keys.add(str(k).strip())
        elif isinstance(source, (list, tuple, set)):
            for item in source:
                if not item:
                    continue
                item_str = str(item).strip()
                if "=" in item_str:
                    keys.add(item_str.split("=", 1)[0].strip())
                elif ":" in item_str:
                    keys.add(item_str.split(":", 1)[0].strip())
                elif item_str:
                    keys.add(item_str)
        elif isinstance(source, str):
            for part in source.split(","):
                part = part.strip()
                if not part:
                    continue
                if "=" in part:
                    keys.add(part.split("=", 1)[0].strip())
                elif ":" in part:
                    keys.add(part.split(":", 1)[0].strip())
                elif part:
                    keys.add(part)
    return keys


def build_gcloud_command(
    job_name: str,
    tasks_count: int,
    parallelism: int,
    region: str,
    project: Optional[str],
    env_vars: Dict[str, str],
    wait: bool = True,
    max_retries: int = 0,
    secrets_mapping: Optional[Union[Dict[str, str], List[str], str]] = None,
    set_secrets: Optional[Union[Dict[str, str], List[str], str]] = None,
    auth_mode: Optional[str] = None,
    use_vertex: bool = False,
) -> List[str]:
    if env_vars is None:
        env_vars = {}
    cmd = ["gcloud", "run", "jobs", "execute", job_name]
    cmd.append(f"--tasks={tasks_count}")
    cmd.append(f"--region={region}")
    if project:
        cmd.append(f"--project={project}")
    if wait:
        cmd.append("--wait")
    else:
        cmd.append("--async")
    cmd.append("--format=json")

    explicit_use_vertex = str(env_vars.get("USE_VERTEX_AI", "")).strip().lower()
    if use_vertex or explicit_use_vertex in ("1", "true", "yes"):
        is_vertex = True
    elif explicit_use_vertex in ("0", "false", "no"):
        is_vertex = False
    else:
        is_vertex = bool(auth_mode and auth_mode.lower() == "vertex")
    clean_env_vars = dict(env_vars)
    if is_vertex:
        clean_env_vars.pop("GEMINI_API_KEY", None)
        clean_env_vars.pop("gemini_api_key", None)

    # Never forward GitHub tokens or Secret Manager keys in Cloud Run env vars.
    for forbidden_gh_key in ("GH_TOKEN", "gh_token", "GITHUB_TOKEN", "github_token"):
        clean_env_vars.pop(forbidden_gh_key, None)

    secret_keys = extract_secret_keys(secrets_mapping, set_secrets)
    for sec_key in secret_keys:
        clean_env_vars.pop(sec_key, None)
        clean_env_vars.pop(sec_key.upper(), None)
        clean_env_vars.pop(sec_key.lower(), None)

    env_pairs = []
    for k, v in clean_env_vars.items():
        if not isinstance(k, str) or not _ENV_KEY_RE.fullmatch(k):
            raise ValueError(f"Invalid Cloud Run environment variable name: {k!r}")
        v_str = str(v)
        if "\x00" in v_str:
            raise ValueError(f"Environment variable {k!r} must not contain NUL bytes")
        if k == "REPO_URL":
            if (
                "##" in v_str
                or "?" in v_str
                or "#" in v_str
                or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in v_str)
            ):
                raise ValueError("REPO_URL contains disallowed delimiter, query, fragment, whitespace, or control characters")
        env_pairs.append(f"{k}={v_str}")
    if env_pairs:
        delim = None
        if all("##" not in pair for pair in env_pairs) and "##".join(env_pairs).split("##") == env_pairs:
            delim = "##"
        else:
            candidates = ["~#AGY#~"]
            counter = 2
            while delim is None:
                cand = candidates.pop(0) if candidates else f"~#AGY{counter}#~"
                if not candidates and cand != "~#AGY#~":
                    counter += 1
                if all(cand not in pair for pair in env_pairs) and cand.join(env_pairs).split(cand) == env_pairs:
                    delim = cand
        cmd.append(f"--update-env-vars=^{delim}^{delim.join(env_pairs)}")

    return with_billing_project(cmd, project=project)


def parse_worker_logs(log_output: str) -> List[Dict[str, Any]]:
    results = []
    current_status = ""
    current_evidence: List[str] = []
    current_summary: List[str] = []
    mode = None

    def _flush():
        nonlocal current_status, current_evidence, current_summary
        if current_status:
            evidence_str = "\n".join(current_evidence)
            summary_str = "\n".join(current_summary)
            entry: Dict[str, Any] = {
                "status": current_status,
                "evidence": evidence_str,
                "summary": summary_str,
            }
            m = re.search(r"-\s*Task Index:\s*(\d+)", evidence_str, re.IGNORECASE)
            if m:
                entry["task_index"] = int(m.group(1))
            results.append(entry)

    for line in log_output.splitlines():
        trimmed = line.strip()
        if trimmed.startswith("[STATUS:"):
            if not current_status and current_evidence:
                current_status = trimmed.split("[STATUS:")[1].split("]")[0].strip()
                _flush()
                current_status = ""
                current_evidence = []
                current_summary = []
                mode = None
                continue
            _flush()
            current_status = trimmed.split("[STATUS:")[1].split("]")[0].strip()
            current_evidence = []
            current_summary = []
            mode = None
        elif trimmed == "Evidence:":
            mode = "evidence"
        elif trimmed == "Summary:":
            mode = "summary"
        elif trimmed.startswith("=" * 10):
            mode = None
        else:
            if mode == "evidence":
                current_evidence.append(line)
            elif mode == "summary":
                current_summary.append(line)

    _flush()
    return results


from transcript_projector import (
    TELEMETRY_REGEX,
    ShadowTranscriptProjector,
    cleanup_session,
    format_conversation_url,
    get_task_brain_dir,
    get_task_conversation_id,
    initialize_shadow_transcript,
    is_telemetry_line,
    parse_telemetry_line,
    resolve_app_data_dir,
)

from swarm_dashboard import (
    MILESTONE_REGEX,
    STATUS_BADGES,
    SwarmDashboardWriter,
    TaskDashboardState,
    colorize,
    format_cloud_logging_url,
    format_cloud_run_execution_url,
    format_cloud_run_url,
    format_elapsed_time,
    format_gcs_console_url,
    format_gcs_url,
    format_log_viewer_url,
    format_monitored_line,
    format_status_badge,
    format_tool_snippet,
    parse_milestone_log,
)

__all__ = [
    "TELEMETRY_REGEX",
    "ShadowTranscriptProjector",
    "cleanup_session",
    "format_conversation_url",
    "get_task_brain_dir",
    "get_task_conversation_id",
    "initialize_shadow_transcript",
    "is_telemetry_line",
    "parse_telemetry_line",
    "resolve_app_data_dir",
    "STATUS_BADGES",
    "MILESTONE_REGEX",
    "SwarmDashboardWriter",
    "TaskDashboardState",
    "colorize",
    "format_cloud_logging_url",
    "format_cloud_run_execution_url",
    "format_cloud_run_url",
    "format_elapsed_time",
    "format_gcs_console_url",
    "format_gcs_url",
    "format_log_viewer_url",
    "format_monitored_line",
    "format_status_badge",
    "format_tool_snippet",
    "parse_milestone_log",
]


class MonitorResult(tuple):
    def __new__(cls, data: Optional[Dict[str, Any]], succeeded: bool, error: Optional[str]):
        return tuple.__new__(cls, (data, succeeded, error))

    @property
    def data(self) -> Optional[Dict[str, Any]]:
        return self[0]

    @property
    def succeeded(self) -> bool:
        return self[1]

    @property
    def error(self) -> Optional[str]:
        return self[2]

    def __getitem__(self, item: Any) -> Any:
        if isinstance(item, str):
            if item in ("data", "desc_data"):
                return self[0]
            elif item in ("succeeded", "execution_succeeded"):
                return self[1]
            elif item in ("error", "failure_msg"):
                return self[2]
            raise KeyError(item)
        return tuple.__getitem__(self, item)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default


def recover_session_id_from_execution(
    execution_name: str,
    region: str,
    project: Optional[str] = None,
) -> Optional[str]:
    try:
        cmd = with_billing_project(
            [
                _gcloud_bin_for_subprocess(preserve_posix_name=True),
                "run",
                "jobs",
                "executions",
                "describe",
                execution_name,
                f"--region={region}",
                "--format=json",
            ],
            project=project,
        )
        if project:
            cmd.append(f"--project={project}")
            cmd = with_billing_project(cmd, project=project)
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0 or not res.stdout:
            return None
        data = json.loads(res.stdout)

        def find_env_val(obj: Any) -> Optional[str]:
            if isinstance(obj, dict):
                if obj.get("name") in ("SWARM_SESSION_ID", "SESSION_ID"):
                    val = obj.get("value")
                    if val:
                        return str(val).strip()
                for v in obj.values():
                    found = find_env_val(v)
                    if found:
                        return found
            elif isinstance(obj, list):
                for item in obj:
                    found = find_env_val(item)
                    if found:
                        return found
            return None

        return find_env_val(data)
    except Exception:
        return None


def _process_log_entries(
    stdout: str,
    seen_log_entries: Set[str],
    last_seen_timestamp: Optional[str],
    dashboard_writer: Optional[Any] = None,
    projector: Optional[Any] = None,
    print_lines: bool = True,
) -> Optional[str]:
    """Parse JSON or text log lines, update last_seen_timestamp, deduplicate, and dispatch."""
    if not stdout:
        return last_seen_timestamp

    entries = []
    try:
        parsed = json.loads(stdout)
        if isinstance(parsed, list):
            entries = parsed
        elif isinstance(parsed, dict):
            entries = [parsed]
    except Exception:
        for line in stdout.splitlines():
            if line.strip():
                entries.append({"textPayload": line.strip()})

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        ts = entry.get("timestamp")
        if ts and isinstance(ts, str):
            if last_seen_timestamp is None or ts > last_seen_timestamp:
                last_seen_timestamp = ts

        raw_payload = entry.get("textPayload") or ""
        insert_id = entry.get("insertId")
        dedup_key = insert_id if insert_id else f"{ts or ''}:{raw_payload.strip()}"
        if dedup_key in seen_log_entries:
            continue
        seen_log_entries.add(dedup_key)

        for line in raw_payload.splitlines():
            line_str = line.strip()
            if not line_str:
                continue
            if is_telemetry_line(line_str):
                if projector:
                    projector.process_log_line(line_str)
                if dashboard_writer:
                    dashboard_writer.process_log_line(line_str)
            else:
                if dashboard_writer:
                    dashboard_writer.process_log_line(line_str)
                if print_lines:
                    print(format_monitored_line(line_str), flush=True)

    return last_seen_timestamp


def monitor_execution(
    execution_name: str,
    project: Optional[str],
    region: str,
    task_count: int,
    poll_interval: float = 4,
    timeout: float = 2700.0,
    projector: Optional[Any] = None,
    session_id: Optional[str] = None,
    dashboard_writer: Optional["SwarmDashboardWriter"] = None,
) -> MonitorResult:
    seen_log_entries: Set[str] = set()
    last_seen_timestamp: Optional[str] = None
    last_counts = None
    desc_data: Optional[Dict[str, Any]] = None
    execution_succeeded = False
    failure_msg: Optional[str] = None
    start_time = time.time()

    while True:
        if timeout > 0 and (time.time() - start_time) > timeout:
            failure_msg = f"Cloud Run execution monitoring timed out after {timeout} seconds."
            print(f"Warning: {failure_msg}", file=sys.stderr)
            break
        try:
            describe_cmd = [
                _gcloud_bin_for_subprocess(preserve_posix_name=True),
                "run",
                "jobs",
                "executions",
                "describe",
                execution_name,
                f"--region={region}",
                "--format=json",
            ]
            if project:
                describe_cmd.append(f"--project={project}")
            describe_cmd = with_billing_project(describe_cmd, project=project)

            res = subprocess.run(
                describe_cmd,
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                print(f"Warning: Execution describe failed (code {res.returncode}): {res.stderr.strip()}", file=sys.stderr)
                time.sleep(poll_interval)
                continue

            desc_data = json.loads(res.stdout)
            status = desc_data.get("status", {}) if isinstance(desc_data, dict) else {}

            log_filter = f'resource.type="cloud_run_job" AND labels."run.googleapis.com/execution_name"="{execution_name}" AND (textPayload:"[MILESTONE]" OR textPayload:"[STATUS:" OR textPayload:"[ALARM]" OR textPayload:"[TELEMETRY]")'
            if last_seen_timestamp:
                log_filter += f' AND timestamp > "{last_seen_timestamp}"'
            log_cmd = [
                _gcloud_bin_for_subprocess(preserve_posix_name=True),
                "logging",
                "read",
                log_filter,
                "--limit=1000",
                "--format=json(textPayload,timestamp,insertId)",
                "--order=asc",
            ]
            if project:
                log_cmd.extend(["--project", project])
            log_cmd = with_billing_project(log_cmd, project=project)

            try:
                log_res = subprocess.run(
                    log_cmd,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if log_res.returncode == 0 and log_res.stdout:
                    last_seen_timestamp = _process_log_entries(
                        log_res.stdout,
                        seen_log_entries=seen_log_entries,
                        last_seen_timestamp=last_seen_timestamp,
                        dashboard_writer=dashboard_writer,
                        projector=projector,
                        print_lines=True,
                    )
            except Exception:
                pass

            succeeded = status.get("succeededCount", 0)
            running = status.get("runningCount", 0)
            failed = status.get("failedCount", 0)
            current_counts = (succeeded, running, failed)
            if current_counts != last_counts:
                last_counts = current_counts
                print(
                    f"[Cloud Swarm] Progress: {succeeded}/{task_count} succeeded, {running} running, {failed} failed.",
                    flush=True,
                )

            conditions = status.get("conditions", []) if isinstance(status, dict) else []
            is_completed = False
            for cond in conditions:
                if not isinstance(cond, dict):
                    continue
                c_type = cond.get("type")
                c_status = str(cond.get("status", "")).strip()
                c_msg = cond.get("message") or cond.get("reason") or ""
                if c_type == "Completed":
                    if c_status == "True":
                        is_completed = True
                        execution_succeeded = True
                        break
                    elif c_status == "False":
                        is_completed = True
                        execution_succeeded = False
                        failure_msg = c_msg or "Cloud Run execution condition Completed is False"
                        break
                elif c_type == "Failed" or "Fail" in str(c_type):
                    if c_status in ("True", "False"):
                        is_completed = True
                        execution_succeeded = False
                        failure_msg = c_msg or f"Cloud Run execution condition {c_type}={c_status}"
                        break

            if is_completed:
                if failed > 0 and execution_succeeded:
                    execution_succeeded = False
                    if not failure_msg:
                        failure_msg = f"{failed} task(s) failed in Cloud Run execution"

                log_filter = f'resource.type="cloud_run_job" AND labels."run.googleapis.com/execution_name"="{execution_name}" AND (textPayload:"[STATUS:" OR textPayload:"[MILESTONE]" OR textPayload:"Score:" OR textPayload:"PASS" OR textPayload:"[ALARM]")'
                if last_seen_timestamp:
                    log_filter += f' AND timestamp > "{last_seen_timestamp}"'
                log_cmd = [
                    _gcloud_bin_for_subprocess(preserve_posix_name=True),
                    "logging",
                    "read",
                    log_filter,
                    "--limit=2000",
                    "--format=json(textPayload,timestamp,insertId)",
                    "--order=asc",
                ]
                if project:
                    log_cmd.extend(["--project", project])
                log_cmd = with_billing_project(log_cmd, project=project)
                try:
                    log_res = subprocess.run(
                        log_cmd,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if log_res.returncode == 0 and log_res.stdout:
                        last_seen_timestamp = _process_log_entries(
                            log_res.stdout,
                            seen_log_entries=seen_log_entries,
                            last_seen_timestamp=last_seen_timestamp,
                            dashboard_writer=dashboard_writer,
                            projector=None,
                            print_lines=True,
                        )
                except Exception as exc:
                    print(f"Warning: Error reading completion logs: {exc}", file=sys.stderr)
                break

        except Exception as exc:
            print(f"Warning: Exception in monitor_execution: {exc}", file=sys.stderr)

        if dashboard_writer:
            try:
                dashboard_writer.write()
            except Exception:
                pass

        time.sleep(poll_interval)

    if not execution_succeeded and not failure_msg:
        failure_msg = "Execution did not complete successfully or condition was not met."

    if dashboard_writer:
        try:
            dashboard_writer.write()
        except Exception:
            pass

    return MonitorResult(desc_data, execution_succeeded, failure_msg)


wait_for_execution = monitor_execution


_RETRYABLE_HTTP_CODES = frozenset({429, 502, 503, 504})


def _parse_retry_after(headers: Any) -> Optional[float]:
    if not headers:
        return None
    raw_val = None
    if hasattr(headers, "items"):
        for k, v in headers.items():
            if str(k).lower() == "retry-after":
                raw_val = v
                break
    elif hasattr(headers, "get"):
        raw_val = headers.get("Retry-After") or headers.get("retry-after")
    if raw_val is None:
        return None
    try:
        delay = float(str(raw_val).strip())
    except (TypeError, ValueError):
        return None
    return delay if delay > 0 else None


def _is_transient_url_error(exc: urllib.error.URLError) -> bool:
    reason = getattr(exc, "reason", None)
    if isinstance(reason, (TimeoutError, socket.timeout, ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return True
    if isinstance(reason, OSError) and getattr(reason, "errno", None) in {
        errno.ETIMEDOUT,
        errno.ECONNRESET,
        errno.ECONNABORTED,
        errno.EAGAIN,
        getattr(errno, "EAI_AGAIN", -3),
    }:
        return True
    reason_text = str(reason or exc).lower()
    return any(
        token in reason_text
        for token in ("timed out", "timeout", "temporary", "try again", "connection reset", "eof")
    )


def _read_http_error_body(exc: urllib.error.HTTPError) -> str:
    cached = getattr(exc, "_preflight_err_body", None)
    if cached is not None:
        return cached
    body = exc.read().decode("utf-8", errors="replace")
    exc._preflight_err_body = body
    return body


_FREE_TIER_RPM_RE = re.compile(
    r"(?<![0-9.])5\s*(?:rpm|requests\s+per\s+minute)\b",
    re.IGNORECASE,
)

_FREE_TIER_INDICATORS: Tuple[Union[str, re.Pattern[str]], ...] = (
    "generativelanguage.googleapis.com/generate_content_free_tier_requests",
    "free_tier_requests",
    "freetier",
    "free_tier",
    "free-tier",
    _FREE_TIER_RPM_RE,
)


def _match_free_tier_indicator(
    text: str,
    indicators: Sequence[Union[str, re.Pattern[str]]],
) -> Optional[str]:
    lowered = text.lower()
    for ind in indicators:
        if isinstance(ind, re.Pattern):
            match = ind.search(text)
            if match:
                return match.group(0)
        elif ind.lower() in lowered:
            return ind
    return None


def _is_vertex_only_model(model: Optional[str]) -> bool:
    if not isinstance(model, str):
        return False
    cleaned = model.strip()
    return bool(cleaned and ((is_partner_model and is_partner_model(cleaned)) or "deepseek" in cleaned.lower()))


def _all_tasks_specify_concrete_model(tasks: Sequence[Any]) -> bool:
    if not tasks:
        return False
    for task in tasks:
        if not isinstance(task, dict):
            return False
        raw_tm = task.get("model")
        if not isinstance(raw_tm, str) or not raw_tm.strip():
            return False
        if raw_tm.strip().lower() in ("inherit", "auto", "inherit-parent"):
            return False
    return True


def validate_no_vertex_models(
    model: Optional[str] = None,
    tasks: Sequence[Any] = (),
) -> None:
    if not _all_tasks_specify_concrete_model(tasks) and _is_vertex_only_model(model):
        raise ValueError(
            f"Model '{model}' requires Vertex AI and cannot be run with --no-vertex."
        )
    for idx, task in enumerate(tasks):
        if isinstance(task, dict):
            raw_tm = task.get("model")
            effective_tm = (
                resolve_swarm_model(cli_model=raw_tm.strip(), parent_model=model)
                if isinstance(raw_tm, str) and raw_tm.strip()
                else raw_tm
            )
            if _is_vertex_only_model(effective_tm):
                display = (
                    raw_tm.strip()
                    if isinstance(raw_tm, str)
                    and raw_tm.strip()
                    and raw_tm.strip().lower() not in ("inherit", "auto", "inherit-parent")
                    else effective_tm
                )
                raise ValueError(
                    f"Task {idx} model '{display}' requires Vertex AI and cannot be run with --no-vertex."
                )


def _urlopen_with_backoff(
    req: urllib.request.Request,
    *,
    timeout: float,
    max_attempts: int = 4,
    base_delay: float = 1.0,
    max_delay: float = 8.0,
    fail_fast_pred: Optional[Callable[[urllib.error.HTTPError, str], bool]] = None,
    free_tier_indicators: Sequence[Union[str, re.Pattern[str]]] = (),
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> Tuple[str, Any]:
    sleep = time.sleep if sleep_fn is None else sleep_fn
    attempts_allowed = max(1, int(max_attempts))

    for attempt in range(attempts_allowed):
        try:
            with _urlopen_no_redirect(req, timeout=timeout) as resp:
                raw = resp.read()
                if isinstance(raw, (bytes, bytearray)):
                    body = raw.decode("utf-8", errors="replace")
                elif isinstance(raw, str):
                    body = raw
                else:
                    body = ""
                return body, getattr(resp, "headers", {})
        except urllib.error.HTTPError as exc:
            exc._preflight_attempts = attempt + 1
            if exc.code not in _RETRYABLE_HTTP_CODES:
                raise
            err_body = _read_http_error_body(exc)
            if free_tier_indicators:
                combined_err = err_body + " " + str(getattr(exc, "headers", "") or "")
                if _match_free_tier_indicator(combined_err, free_tier_indicators):
                    raise
            if fail_fast_pred is not None and fail_fast_pred(exc, err_body):
                raise
            if attempt + 1 >= attempts_allowed:
                raise
            retry_after = _parse_retry_after(getattr(exc, "headers", None))
            delay = min(retry_after, max_delay) if retry_after is not None else min(base_delay * (2 ** attempt), max_delay)
            sleep(delay)
        except (TimeoutError, socket.timeout, urllib.error.URLError) as exc:
            exc._preflight_attempts = attempt + 1
            is_transient = isinstance(exc, (TimeoutError, socket.timeout)) or _is_transient_url_error(exc)
            if not is_transient or attempt + 1 >= attempts_allowed:
                raise
            sleep(min(base_delay * (2 ** attempt), max_delay))

    raise AssertionError("unreachable")


_GLOBAL_GEMINI_PREFIXES = (
    "gemini-2.5",
    "gemini-3",
    "gemini-4",
    "gemini-helium",
    "gemini-neon",
    "gemini-carbon",
    "gemini-hydrogen",
)


def _default_location_for_model(model_name: Optional[str], region: str) -> str:
    cleaned = model_name.strip() if isinstance(model_name, str) else ""
    reg = region.strip() if isinstance(region, str) else ""
    non_global_region = reg if (reg and reg != "global") else ""
    if is_partner_model and is_partner_model(cleaned):
        return non_global_region or "us-east5"
    if cleaned and (cleaned.lower().startswith(_GLOBAL_GEMINI_PREFIXES) or "deepseek" in cleaned.lower()):
        return "global"
    return non_global_region or "us-central1"


def _resolve_vertex_target_location(
    model_name: Optional[str],
    region: str,
    vertex_location: Optional[str],
    explicit_vertex_location: bool,
) -> str:
    cleaned = model_name.strip() if isinstance(model_name, str) else ""
    vloc = vertex_location.strip() if isinstance(vertex_location, str) else ""
    reg = region.strip() if isinstance(region, str) else ""
    non_global_region = reg if (reg and reg != "global") else ""

    if is_partner_model and is_partner_model(cleaned):
        if vloc and vloc != "global":
            return vloc
        return non_global_region or "us-east5"

    if cleaned and (cleaned.lower().startswith(_GLOBAL_GEMINI_PREFIXES) or "deepseek" in cleaned.lower()):
        if explicit_vertex_location and vloc:
            return vloc
        return "global"

    if explicit_vertex_location and vloc:
        return vloc
    if vloc and vloc != "global":
        return vloc
    return non_global_region or "us-central1"


def _resolve_manifest_vertex_location(
    top_model: str,
    tasks_list: Sequence[Any],
    region: str,
    current_vertex_location: str,
) -> str:
    effective_models: List[str] = []
    for task in tasks_list:
        if isinstance(task, dict):
            if task.get("type", "agent") == "command" and not (
                isinstance(task.get("model"), str) and task["model"].strip()
            ):
                continue
            raw_tm = task.get("model")
            if isinstance(raw_tm, str) and raw_tm.strip():
                resolved_tm = resolve_swarm_model(cli_model=raw_tm.strip(), parent_model=top_model)
                if resolved_tm:
                    effective_models.append(resolved_tm)
            elif top_model:
                effective_models.append(top_model)
        elif top_model:
            effective_models.append(top_model)
    if not effective_models:
        return current_vertex_location
    desired_locs = {_default_location_for_model(m, region) for m in effective_models}
    if len(desired_locs) == 1:
        return next(iter(desired_locs))
    return current_vertex_location


def _build_vertex_probe_spec(
    probe_model: str,
    project: str,
    region: str,
    vertex_location: Optional[str],
    is_top_model: bool = True,
    explicit_vertex_location: bool = False,
) -> Dict[str, Any]:
    target_loc = _resolve_vertex_target_location(
        model_name=probe_model,
        region=region,
        vertex_location=vertex_location,
        explicit_vertex_location=explicit_vertex_location,
    )

    if is_partner_model and is_partner_model(probe_model) and "fable" not in probe_model.lower():
        resolved_model = PARTNER_MODEL_ALIASES.get(probe_model.lower(), probe_model)
        probe_url = f"https://{target_loc}-aiplatform.googleapis.com/v1/projects/{project}/locations/{target_loc}/publishers/anthropic/models/{resolved_model}:rawPredict"
        req_data = json.dumps({
            "anthropic_version": "vertex-2023-10-16",
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
        }).encode("utf-8")
        return {
            "kind": "partner_anthropic",
            "model": probe_model,
            "resolved_model": resolved_model,
            "target_loc": target_loc,
            "probe_url": probe_url,
            "req_data": req_data,
        }

    if is_partner_model and is_partner_model(probe_model):
        resolved_model = PARTNER_MODEL_ALIASES.get(probe_model.lower(), probe_model)
        probe_url = f"https://{target_loc}-aiplatform.googleapis.com/v1/projects/{project}/locations/{target_loc}/publishers/google/models/{resolved_model}:generateContent"
        req_data = json.dumps({
            "contents": [{"role": "user", "parts": [{"text": "ping"}]}],
            "generationConfig": {"maxOutputTokens": 1},
        }).encode("utf-8")
        return {
            "kind": "publisher",
            "model": probe_model,
            "resolved_model": resolved_model,
            "target_loc": target_loc,
            "probe_url": probe_url,
            "req_data": req_data,
        }

    if probe_model and "deepseek" in probe_model.lower():
        host_prefix = "" if target_loc == "global" else f"{target_loc}-"
        if probe_model.startswith("publishers/"):
            resolved_model = probe_model.split("/")[-1]
            probe_url = f"https://{host_prefix}aiplatform.googleapis.com/v1/projects/{project}/locations/{target_loc}/{probe_model}:generateContent"
        else:
            resolved_model = "deepseek-v4.1-flash-maas"
            probe_url = f"https://{host_prefix}aiplatform.googleapis.com/v1/projects/{project}/locations/{target_loc}/publishers/deepseek-ai/models/{resolved_model}:generateContent"
        req_data = json.dumps({
            "contents": [{"role": "user", "parts": [{"text": "ping"}]}],
            "generationConfig": {"maxOutputTokens": 1},
        }).encode("utf-8")
        return {
            "kind": "deepseek",
            "model": probe_model,
            "resolved_model": resolved_model,
            "target_loc": target_loc,
            "probe_url": probe_url,
            "req_data": req_data,
        }

    if target_loc == "global":
        probe_url = f"https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/publishers/google/models/{probe_model}:generateContent"
    else:
        probe_url = f"https://{target_loc}-aiplatform.googleapis.com/v1/projects/{project}/locations/{target_loc}/publishers/google/models/{probe_model}:generateContent"
    req_data = json.dumps({
        "contents": [{"role": "user", "parts": [{"text": "ping"}]}],
        "generationConfig": {"maxOutputTokens": 1},
    }).encode("utf-8")
    return {
        "kind": "publisher",
        "model": probe_model,
        "resolved_model": probe_model,
        "target_loc": target_loc,
        "probe_url": probe_url,
        "req_data": req_data,
    }


def run_preflight(
    repo_url: str,
    gh_token: str,
    use_vertex: bool,
    gemini_api_key: str,
    project: Optional[str],
    region: str,
    model: str,
    dry_run: bool = False,
    vertex_location: Optional[str] = None,
    base_branch: Optional[str] = None,
    gcs_bucket: Optional[str] = None,
    runtime: str = "cloud-run",
    no_vertex: bool = False,
    tasks: Sequence[Any] = (),
    explicit_vertex_location: Optional[bool] = None,
    secret_backed_api_key: bool = False,
    secret_backed_gh_token: bool = False,
    source_bundle_gcs: bool = False,
) -> None:
    print("[PRE-FLIGHT] Verifying cloud swarm credentials, quota tiers, repository access, and GCS bucket...", flush=True)

    explicit_loc_flag = (
        explicit_vertex_location
        if explicit_vertex_location is not None
        else bool(vertex_location and str(vertex_location).strip())
    )
    has_top_model = isinstance(model, str) and bool(model.strip())
    candidate_models: List[str] = []
    if has_top_model and not (no_vertex and _all_tasks_specify_concrete_model(tasks)):
        candidate_models.append(model.strip())
    for task in tasks:
        if isinstance(task, dict):
            raw_task_model = task.get("model")
            if isinstance(raw_task_model, str) and raw_task_model.strip():
                resolved_task_model = resolve_swarm_model(
                    cli_model=raw_task_model.strip(),
                    parent_model=model,
                )
                if resolved_task_model:
                    candidate_models.append(resolved_task_model)
    if not candidate_models and model is not None:
        candidate_models.append(model)

    # Tier 3 Dedicated Model Interception
    for cand_model in candidate_models:
        cand_norm = cand_model.lower().strip()
        if cand_norm in TIER3_DEDICATED_MODELS or cand_norm.replace(".", "-").replace("-instruct", "") in TIER3_DEDICATED_MODELS:
            raise RuntimeError(
                f"Model '{cand_model}' is a Tier 3 open-weights model requiring a dedicated GPU cluster endpoint.\n"
                "Serverless Cloud Run swarms cannot dispatch directly to deploy-only models without an active dedicated endpoint.\n"
                "Recommended Tier 1 zero-friction alternatives: gemini-4-neon, gemini-4-carbon, gemini-helium, gemini-4-hydrogen, deepseek-v4.1-flash."
            )

    if not dry_run and runtime == "cloud-run" and not gcs_bucket:
        raise RuntimeError(
            "Cloud Run swarms require a GCS bucket to store and deliver candidate patches under the zero-push architecture.\n"
            "Please specify --gcs-bucket <name> or configure 'gcs_bucket' in agystack-runtime.json."
        )

    if not vertex_location or not str(vertex_location).strip():
        vertex_location = _default_location_for_model(model, region)

    # 1. Git Authentication & Repository Accessibility Check
    if source_bundle_gcs:
        print("  [PASS] Zero-token GCS source bundle staging enabled; skipping remote GH_TOKEN git ls-remote probe.")
    elif secret_backed_gh_token and not gh_token:
        print("  GH_TOKEN configured via Secret Manager; skipping local git ls-remote token probe.")
    else:
        if not repo_url:
            raise RuntimeError("Git repo URL could not be determined.")

        if not gh_token:
            raise RuntimeError(
                "GH_TOKEN is required for remote git ls-remote preflight when not using Secret Manager GH_TOKEN or --source-bundle-gcs.\n"
                "VM `gh auth token` forwarding is prohibited; configure --set-secrets GH_TOKEN=agystack-gh-token:latest or --source-bundle-gcs."
            )

        clean_url = clean_repo_url(repo_url)
        cred_helper = (
            '!f() { test "$1" = get || exit 0; '
            "printf 'username=x-access-token\\npassword=%s\\n' \"$AGYSTACK_GIT_PREFLIGHT_TOKEN\"; }; f"
        )
        probe_target = [
            "git",
            "-c",
            "credential.helper=",
            "-c",
            f"credential.helper={cred_helper}",
            "ls-remote",
        ]
        if base_branch:
            probe_target.extend(["--heads", clean_url, base_branch])
        else:
            probe_target.extend([clean_url, "HEAD"])
        preflight_env = os.environ.copy()
        preflight_env["AGYSTACK_GIT_PREFLIGHT_TOKEN"] = gh_token
        preflight_env["GIT_TERMINAL_PROMPT"] = "0"
        try:
            ls_res = subprocess.run(
                probe_target,
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
                env=preflight_env,
            )
            if base_branch and not ls_res.stdout.strip():
                raise RuntimeError(
                    f"Base branch '{base_branch}' not found on remote origin '{clean_url}'.\n"
                    f"Please verify the branch name and push it to remote before dispatching cloud swarm workers."
                )
            target_desc = f"base branch '{base_branch}'" if base_branch else "HEAD"
            print(f"  [PASS] Git remote authentication & repository accessibility verified ({clean_url}, {target_desc}).")
        except subprocess.CalledProcessError as exc:
            err_msg = exc.stderr.replace(gh_token, "REDACTED") if gh_token in exc.stderr else exc.stderr
            raise RuntimeError(
                f"Git repository accessibility check failed for '{clean_url}'.\n"
                f"git ls-remote exited with code {exc.returncode}: {err_msg.strip()}\n"
                "Please verify GH_TOKEN permissions and repository URL."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Timed out connecting to git repository '{clean_url}'.") from exc
        except Exception as exc:
            raise RuntimeError(f"Git remote accessibility error: {exc}") from exc

    if no_vertex:
        try:
            validate_no_vertex_models(model=model, tasks=tasks)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        use_vertex = False
    elif _is_vertex_only_model(model) or any(
        isinstance(task, dict)
        and isinstance(task.get("model"), str)
        and task["model"].strip()
        and _is_vertex_only_model(resolve_swarm_model(cli_model=task["model"].strip(), parent_model=model))
        for task in tasks
    ):
        use_vertex = True

    if use_vertex:
        access_token = get_gcp_access_token()
        if not access_token:
            raise RuntimeError(
                "Failed to obtain Google Cloud access token for Vertex AI mode.\n"
                "Reconnect Google Cloud in Settings > Environment with your Antigravity account."
            )

        if not project:
            raise RuntimeError(
                "GCP project ID is required for Vertex AI mode (--project or agystack-runtime.json)."
            )

        seen_probes: Set[Tuple[str, str]] = set()
        probe_specs: List[Dict[str, Any]] = []
        for idx, cand_model in enumerate(candidate_models):
            spec = _build_vertex_probe_spec(
                probe_model=cand_model,
                project=project,
                region=region,
                vertex_location=vertex_location,
                is_top_model=(idx == 0 and has_top_model),
                explicit_vertex_location=explicit_loc_flag,
            )
            dedup_key = (spec["resolved_model"], spec["target_loc"])
            if dedup_key in seen_probes:
                continue
            seen_probes.add(dedup_key)
            probe_specs.append(spec)

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "X-Goog-User-Project": project,
        }
        for spec in probe_specs:
            probe_model = spec["model"]
            resolved_model = spec["resolved_model"]
            target_loc = spec["target_loc"]
            req = urllib.request.Request(
                spec["probe_url"],
                data=spec["req_data"],
                headers=headers,
                method="POST",
            )
            try:
                _urlopen_with_backoff(req, timeout=30)
                if spec["kind"] == "partner_anthropic":
                    print(f"  [PASS] Vertex AI credentials and Model Garden partner model '{probe_model}' ({resolved_model}) verified in {target_loc} (project: {project}).")
                elif spec["kind"] == "deepseek":
                    print(f"  [PASS] Vertex AI credentials and DeepSeek MaaS model '{resolved_model}' verified in {target_loc} (project: {project}).")
                else:
                    print(f"  [PASS] Vertex AI credentials and publisher model '{probe_model}' verified in {target_loc} (project: {project}).")
            except urllib.error.HTTPError as exc:
                err_body = _read_http_error_body(exc)
                attempts = getattr(exc, "_preflight_attempts", 1)
                attempt_note = f" after {attempts} attempt(s)" if attempts > 1 else ""
                if spec["kind"] == "partner_anthropic" and exc.code == 404:
                    raise RuntimeError(
                        f"Vertex AI Model Garden partner model '{probe_model}' (resolved to '{resolved_model}') not found or not enabled in location '{target_loc}' (404 Not Found).\n"
                        f"Server Response:\n{err_body}\n"
                        "Guidance to enable partner models in Vertex AI:\n"
                        "1. Open Google Cloud Console -> Vertex AI -> Model Garden.\n"
                        f"2. Search for the model ('{probe_model}' or '{resolved_model}').\n"
                        "3. Click 'Enable' to accept the Model Garden terms for this project.\n"
                        f"4. Verify availability in region/location '{target_loc}'."
                    ) from exc
                elif exc.code == 403:
                    raise RuntimeError(
                        f"Vertex AI probe returned 403 Forbidden for project '{project}' in location '{target_loc}'.\n"
                        f"Server Response:\n{err_body}\n"
                        "Required Permissions:\n"
                        "- Ensure active principal has the 'Vertex AI User' role (roles/aiplatform.user).\n"
                        f"- Ensure Vertex AI API (aiplatform.googleapis.com) is enabled on project '{project}'."
                    ) from exc
                elif exc.code == 404:
                    raise RuntimeError(
                        f"Vertex AI publisher model '{probe_model}' (resolved to '{resolved_model}') not found in location '{target_loc}' (404 Not Found).\n"
                        f"Server Response:\n{err_body}\n"
                        f"Verify that model '{probe_model}' is supported and published in location '{target_loc}'."
                    ) from exc
                else:
                    raise RuntimeError(
                        f"Vertex AI probe failed with HTTP {exc.code} for project '{project}' in location '{target_loc}'{attempt_note}:\n{err_body}"
                    ) from exc
            except Exception as exc:
                if isinstance(exc, RuntimeError):
                    raise
                attempts = getattr(exc, "_preflight_attempts", 1)
                attempt_note = f" after {attempts} attempt(s)" if attempts > 1 else ""
                raise RuntimeError(f"Vertex AI connection error{attempt_note}: {exc}") from exc
    else:
        if not gemini_api_key:
            if secret_backed_api_key:
                print("  GEMINI_API_KEY configured via Secret Manager; skipping local key ping.", flush=True)
                return
            if dry_run:
                print("  [DRY-RUN] GEMINI_API_KEY not set; skipping live quota ping during dry-run.")
                return
            raise RuntimeError(
                "GEMINI_API_KEY environment variable is required when not in Vertex AI mode."
            )

        unique_studio_models: List[str] = []
        for cand_model in candidate_models:
            if cand_model not in unique_studio_models:
                unique_studio_models.append(cand_model)

        for studio_model in unique_studio_models:
            probe_url = f"https://generativelanguage.googleapis.com/v1beta/models/{studio_model}:generateContent?key={gemini_api_key}"
            req_data = json.dumps({
                "contents": [{"parts": [{"text": "ping"}]}],
                "generationConfig": {"maxOutputTokens": 1},
            }).encode("utf-8")
            req = urllib.request.Request(
                probe_url,
                data=req_data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )

            try:
                resp_text, resp_headers = _urlopen_with_backoff(
                    req,
                    timeout=15,
                    free_tier_indicators=_FREE_TIER_INDICATORS,
                )
                combined = resp_text + " " + str(resp_headers)
                matched = _match_free_tier_indicator(combined, _FREE_TIER_INDICATORS)
                if matched:
                    raise RuntimeError(
                        f"Free-tier Gemini API key detected ('{matched}' found in response).\n"
                        "Free-tier keys are limited to 5 requests per minute (RPM) and cannot support parallel swarms.\n"
                        "Cloud Run swarms require a paid Google AI Studio tier (Pay-as-you-go / Tier 1+) or Vertex AI (--vertex)."
                    )
                print(f"  [PASS] Gemini API key validated (paid tier / model '{studio_model}' accessible).")
            except urllib.error.HTTPError as exc:
                err_body = _read_http_error_body(exc)
                attempts = getattr(exc, "_preflight_attempts", 1)
                attempt_note = f" after {attempts} attempt(s)" if attempts > 1 else ""
                combined_err = err_body + " " + str(getattr(exc, "headers", "") or "")
                matched = _match_free_tier_indicator(combined_err, _FREE_TIER_INDICATORS)
                if matched or exc.code == 429:
                    detail_msg = f" ('{matched}' detected)" if matched else ""
                    raise RuntimeError(
                        f"Gemini API rate-limit/quota restriction detected{detail_msg} (HTTP {exc.code}){attempt_note}.\n"
                        f"Details:\n{err_body}\n"
                        "Free-tier API keys (5 RPM) cannot support parallel swarms.\n"
                        "Upgrade your Google AI Studio key to paid/unmetered billing (Pay-as-you-go / Tier 1+) or use Vertex AI (--vertex)."
                    ) from exc
                else:
                    raise RuntimeError(
                        f"Gemini API request failed with HTTP {exc.code}{attempt_note}:\n{err_body}"
                    ) from exc
            except Exception as exc:
                if isinstance(exc, RuntimeError):
                    raise
                attempts = getattr(exc, "_preflight_attempts", 1)
                attempt_note = f" after {attempts} attempt(s)" if attempts > 1 else ""
                raise RuntimeError(f"Gemini API ping failed{attempt_note}: {exc}") from exc


def _import_setup_runtime() -> Any:
    if "setup_runtime" in sys.modules:
        return sys.modules["setup_runtime"]
    candidates = [
        SCRIPT_DIR.parent.parent / "setup-agystack" / "scripts",
        Path.home() / ".gemini" / "config" / "plugins" / "agystack" / "skills" / "setup-agystack" / "scripts",
        Path.home() / ".gemini" / "skills" / "setup-agystack" / "scripts",
        Path(".agents/plugins/agystack/skills/setup-agystack/scripts"),
    ]
    for cand in candidates:
        if (cand / "setup_runtime.py").is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            import setup_runtime

            return setup_runtime
    raise ImportError("Could not locate setup_runtime.py")


def _resolve_configured_swarm_model(agystack_models_path: Optional[Path] = None) -> Optional[str]:
    setup_rt = _import_setup_runtime()
    if agystack_models_path is not None:
        models_path = Path(agystack_models_path).expanduser()
        if not models_path.is_file():
            raise ValueError(f"Model configuration file not found: {agystack_models_path}")
        explicit_path: Optional[str] = str(models_path)
    else:
        explicit_path = None
    parsed = setup_rt.parse_model_config(config_path=explicit_path)
    if parsed.get("installed") and not parsed.get("ok") and parsed.get("invalid_entries"):
        raise ValueError(parsed.get("error") or "Invalid model configuration in agystack-models.md")
    roles = parsed.get("roles") or {}
    for role_key, models in roles.items():
        if "swarm worker" in role_key.lower() and models:
            return models[0]
    if parsed.get("installed") and not parsed.get("invalid_entries"):
        default_swarm = setup_rt.MODEL_PRESETS.get("universal", {}).get("swarm workers")
        if default_swarm:
            return default_swarm[0]
    return None


def resolve_swarm_model(
    cli_model: Optional[str] = None,
    runtime_model: Optional[str] = None,
    agystack_models_path: Optional[Path] = None,
    parent_model: Optional[str] = None,
) -> str:
    parent = (
        (parent_model and parent_model.strip())
        or os.environ.get("ANTIGRAVITY_MODEL", "").strip()
        or os.environ.get("ACTIVE_PARENT_MODEL", "").strip()
        or os.environ.get("GEMINI_MODEL", "").strip()
        or None
    )
    if cli_model and cli_model.strip():
        chosen = cli_model.strip()
    elif runtime_model and runtime_model.strip() and runtime_model.strip().lower() not in (
        "inherit",
        "auto",
        "inherit-parent",
        "inherit_parent",
    ):
        chosen = runtime_model.strip()
    else:
        role_model = _resolve_configured_swarm_model(agystack_models_path=agystack_models_path)
        chosen = role_model or (runtime_model.strip() if runtime_model and runtime_model.strip() else "inherit")

    default_model = parent or "gemini-helium"
    setup_rt = _import_setup_runtime()
    return setup_rt.normalize_model_for_surface(
        chosen,
        surface="cloud_swarm",
        default_model=default_model,
    )["resolved"]


try:
    from dispatch.mailbox_controller import (
        handle_mailbox_list,
        handle_mailbox_reply,
        handle_mailbox_steer,
    )
except ImportError:
    _disp_dir = Path(__file__).resolve().parent / "dispatch"
    if str(_disp_dir) not in sys.path:
        sys.path.insert(0, str(_disp_dir))
    from mailbox_controller import (  # type: ignore
        handle_mailbox_list,
        handle_mailbox_reply,
        handle_mailbox_steer,
    )


def failed_task_count(report_items: List[Dict[str, Any]], task_count: int) -> int:
    reports = {}
    invalid = 0
    for item in report_items:
        index = item.get("task_index")
        if type(index) is not int or not 0 <= index < task_count or index in reports:
            invalid += 1
            continue
        status = item.get("status")
        reports[index] = status if isinstance(status, str) and status in TERMINAL_STATES else "UNKNOWN"
    return invalid + sum(reports.get(index) != "PASS" for index in range(task_count))


def print_candidate_patches_table(
    harvested_patches: List[Dict[str, Any]],
    baseline_score: Optional[float] = None,
    exec_succeeded: bool = True,
    failed_count: int = 0,
    allow_partial: bool = False,
) -> None:
    if not harvested_patches:
        print("No candidate patches found.")
        return

    is_partial_failure = (not exec_succeeded) or (failed_count > 0)
    if is_partial_failure:
        print("\n" + "*" * 80)
        print(f"[WARNING: SWARM EXECUTION EXPERIENCED PARTIAL FAILURES: {failed_count} TASKS FAILED]")
        print("Some worker tasks failed during execution. Candidate patches below are from a")
        print("partial swarm run and should be carefully verified before promoting.")
        print("*" * 80)

    has_passing = any(
        p.get("status") == "PASS" and p.get("patch_file") and str(p.get("patch_file")) != "None"
        for p in harvested_patches
    )

    print("\n" + "=" * 80)
    print("CANDIDATE PATCHES (RANKED):")
    print("=" * 80)
    print(f"{'Rank':<6} | {'Task':<8} | {'Score':<8} | {'Delta':<10} | {'Status':<16} | {'Patch File'}")
    print("-" * 80)
    for idx, p in enumerate(harvested_patches):
        is_winner = (
            idx == 0
            and p.get("status") == "PASS"
            and bool(p.get("patch_file"))
            and str(p.get("patch_file")) != "None"
        )
        rank_str = f"{idx + 1}*" if (is_winner and not is_partial_failure) else str(idx + 1)
        task_id = p.get("task_index", "?")
        sc = p.get("score")
        sc_str = f"{sc:.2f}" if isinstance(sc, (int, float)) else "N/A"
        delta = p.get("score_delta")
        delta_str = f"{delta:+.4f}" if delta is not None else "N/A"
        st = p.get("status", "UNKNOWN")
        if is_partial_failure and not allow_partial:
            st = f"{st} [PARTIAL]"
        pf = p.get("patch_file") or "None"
        print(f"{rank_str:<6} | {task_id:<8} | {sc_str:<8} | {delta_str:<10} | {st:<16} | {pf}")
    print("=" * 80)
    if (
        harvested_patches
        and harvested_patches[0].get("status") == "PASS"
        and harvested_patches[0].get("patch_file")
        and str(harvested_patches[0].get("patch_file")) != "None"
    ):
        if (not is_partial_failure) or allow_partial:
            print(f"* Winning Candidate #1: {harvested_patches[0]['patch_file']} (apply and verify locally)")
            print("=" * 80)
        else:
            print("Notice: Winning candidate auto-promotion suppressed due to partial swarm failure.")
            print(f"Quarantined Candidate #1: {harvested_patches[0]['patch_file']} (review with caution)")
            print("=" * 80)
    elif not has_passing:
        print("Notice: No passing candidate patches produced.")


def _find_repo_root(start_dir: Optional[Path] = None) -> Path:
    base = Path(start_dir or Path.cwd()).resolve()
    try:
        res = subprocess.run(
            ["git", "-C", str(base), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return Path(res.stdout.strip()).resolve()
    except Exception:
        pass
    return base


def _normalize_repo_id(repo_url: str) -> str:
    cleaned = clean_repo_url(repo_url or "").strip().lower()
    if not cleaned:
        return ""
    if cleaned.startswith("git@") and ":" in cleaned:
        host_part, path_part = cleaned.split(":", 1)
        host = host_part.split("@", 1)[-1]
        return f"{host}/{path_part.strip('/').removesuffix('.git')}"
    if "://" in cleaned:
        parsed = urllib.parse.urlsplit(cleaned)
        return f"{parsed.netloc}{parsed.path}".strip("/").removesuffix(".git")
    if "/" in cleaned and not cleaned.startswith("/"):
        stripped = cleaned.strip("/").removesuffix(".git")
        if "." in stripped.split("/", 1)[0]:
            return stripped
        return f"github.com/{stripped}"
    return cleaned.removesuffix(".git")


def _sanitize_repo_url_for_error(url: str) -> str:
    cleaned = clean_repo_url(url or "")
    if "://" in cleaned:
        parsed = urllib.parse.urlsplit(cleaned)
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    return cleaned


def load_cloud_policy(
    repo_dir: Optional[Path] = None,
    policy_path: Optional[Union[str, Path]] = None,
) -> Tuple[Optional[Path], Optional[Dict[str, Any]], List[str]]:
    candidates: List[Path] = []
    if policy_path is not None:
        candidates.append(Path(policy_path).expanduser())
    else:
        base_dir = Path(repo_dir).resolve() if repo_dir is not None else Path.cwd().resolve()
        candidates.append(base_dir / CLOUD_POLICY_FILENAME)
        root_dir = _find_repo_root(base_dir)
        if root_dir != base_dir:
            candidates.append(root_dir / CLOUD_POLICY_FILENAME)

    found: Optional[Path] = None
    for cand in candidates:
        if cand.is_file():
            found = cand
            break

    if found is None:
        return None, None, []

    try:
        raw = json.loads(found.read_text(encoding="utf-8"))
    except Exception as exc:
        return found, None, [f"Invalid JSON in {found}: {exc}"]

    if not isinstance(raw, dict):
        return found, None, [f"Cloud policy at {found} must be a JSON object"]

    errors: List[str] = []
    allowed_flag = raw.get("cloud_swarm_allowed")
    if type(allowed_flag) is not bool:
        errors.append(f"Cloud policy {found} must define boolean 'cloud_swarm_allowed'")
    elif allowed_flag is not True:
        errors.append(f"Cloud swarm dispatch is denied by {found} ('cloud_swarm_allowed' is false)")

    if "max_tasks" in raw and raw["max_tasks"] is not None:
        pmax = raw["max_tasks"]
        if type(pmax) is not int or pmax < 1:
            errors.append(f"Cloud policy {found} 'max_tasks' must be a positive integer")
        elif pmax > POLICY_ABS_MAX_CLOUD_TASKS:
            errors.append(
                f"Cloud policy {found} 'max_tasks' ({pmax}) exceeds absolute ceiling {POLICY_ABS_MAX_CLOUD_TASKS}"
            )

    if "allowed_models" in raw and raw["allowed_models"] is not None:
        am = raw["allowed_models"]
        if not isinstance(am, list) or not all(isinstance(x, str) and x.strip() for x in am):
            errors.append(f"Cloud policy {found} 'allowed_models' must be a list of non-empty model strings")

    if "allowed_repos" in raw and raw["allowed_repos"] is not None:
        ar = raw["allowed_repos"]
        if not isinstance(ar, list) or not all(isinstance(x, str) and x.strip() for x in ar):
            errors.append(f"Cloud policy {found} 'allowed_repos' must be a list of non-empty repo strings")

    return found, raw, errors


def validate_cloud_admission(
    *,
    repo_dir: Optional[Path] = None,
    policy_path: Optional[Union[str, Path]] = None,
    task_count: int = 1,
    model: Optional[str] = None,
    tasks: Sequence[Any] = (),
    repo_url: Optional[str] = None,
    active_secret_keys: Optional[Set[str]] = None,
    secrets_mapping: Optional[Dict[str, str]] = None,
    source_bundle_gcs: bool = False,
    gcs_bucket: Optional[str] = None,
    confirm_cloud_cost: bool = False,
    max_tasks_cap_arg: Optional[int] = None,
    live_dispatch: bool = False,
    require_policy: bool = False,
    environ: Optional[Dict[str, str]] = None,
    local_origin_url: Optional[str] = None,
) -> Dict[str, Any]:
    env = os.environ if environ is None else environ
    secret_keys = set(active_secret_keys or set())
    violations: List[str] = []
    warnings: List[str] = []

    found_policy, policy_data, policy_errors = load_cloud_policy(repo_dir=repo_dir, policy_path=policy_path)
    policy_present = found_policy is not None
    violations.extend(policy_errors)

    if not policy_present and (live_dispatch or require_policy or policy_path is not None):
        violations.append(
            f"Missing repo cloud policy {CLOUD_POLICY_FILENAME} with {{\"cloud_swarm_allowed\": true}}."
        )
    elif not policy_present:
        warnings.append(
            f"{CLOUD_POLICY_FILENAME} not found; live dispatch will fail closed without {{\"cloud_swarm_allowed\": true}}."
        )

    policy_max_tasks: Optional[int] = None
    if isinstance(policy_data, dict) and type(policy_data.get("max_tasks")) is int and policy_data["max_tasks"] >= 1:
        policy_max_tasks = min(POLICY_ABS_MAX_CLOUD_TASKS, policy_data["max_tasks"])

    env_cap_raw = (env.get("AGYSTACK_MAX_CLOUD_TASKS") or "").strip()
    explicit_cap_supplied = max_tasks_cap_arg is not None or bool(env_cap_raw)
    raw_cap = DEFAULT_MAX_CLOUD_TASKS
    if max_tasks_cap_arg is not None:
        raw_cap = max_tasks_cap_arg
    elif env_cap_raw:
        try:
            raw_cap = int(env_cap_raw)
        except ValueError:
            violations.append(f"AGYSTACK_MAX_CLOUD_TASKS must be an integer, got {env_cap_raw!r}")
            raw_cap = DEFAULT_MAX_CLOUD_TASKS

    ceiling = policy_max_tasks if policy_max_tasks is not None else HARD_MAX_CLOUD_TASKS
    if raw_cap < 1:
        violations.append(f"Task cap must be a positive integer, got {raw_cap}")
    elif explicit_cap_supplied and raw_cap > ceiling:
        violations.append(
            f"Requested max tasks cap ({raw_cap}) exceeds ceiling {ceiling} "
            "(default hard max 32, or up to 64 when raised in .agystack-cloud-policy.json)."
        )
    effective_cap = min(raw_cap, ceiling) if raw_cap >= 1 else ceiling

    if task_count < 1:
        violations.append(f"Task count must be >= 1, got {task_count}")
    elif task_count > effective_cap:
        msg = (
            f"Task count {task_count} exceeds hard cap {effective_cap} "
            f"(ceiling {ceiling}; adjust --max-tasks-cap or .agystack-cloud-policy.json)."
        )
        if live_dispatch or policy_present or explicit_cap_supplied:
            violations.append(msg)
        else:
            warnings.append(msg)

    if isinstance(policy_data, dict):
        allowed_models = policy_data.get("allowed_models")
        if isinstance(allowed_models, list):
            allowed_norm = set()
            for am in allowed_models:
                am_s = str(am).strip()
                allowed_norm.add(am_s.lower())
                try:
                    allowed_norm.add(resolve_swarm_model(cli_model=am_s).lower())
                except Exception:
                    pass

            models_to_check: List[Tuple[str, Optional[str]]] = []
            resolved_top_model: Optional[str] = None
            if model and str(model).strip():
                raw_top = str(model).strip()
                try:
                    resolved_top_model = resolve_swarm_model(cli_model=raw_top)
                except Exception:
                    resolved_top_model = None
                if not tasks or not _all_tasks_specify_concrete_model(tasks):
                    models_to_check.append((raw_top, resolved_top_model))
            for t in tasks:
                if isinstance(t, dict) and isinstance(t.get("model"), str) and t["model"].strip():
                    tm = t["model"].strip()
                    try:
                        resolved_tm = resolve_swarm_model(
                            cli_model=tm,
                            parent_model=resolved_top_model or model,
                        )
                    except Exception:
                        resolved_tm = None
                    models_to_check.append((tm, resolved_tm))
            for raw_m, resolved_m in models_to_check:
                if not resolved_m or resolved_m.lower() not in allowed_norm:
                    violations.append(
                        f"Model {raw_m!r} is not permitted by {found_policy} allowed_models={allowed_models}"
                    )

        allowed_repos = policy_data.get("allowed_repos")
        clean_used = (repo_url or "").strip()
        safe_repo = _sanitize_repo_url_for_error(clean_used)
        if source_bundle_gcs:
            resolved_origin = (
                local_origin_url
                if local_origin_url is not None
                else get_git_remote_url(_find_repo_root(repo_dir))
            ).strip()
            safe_origin = _sanitize_repo_url_for_error(resolved_origin)
            if clean_used and resolved_origin:
                norm_arg = _normalize_repo_id(clean_used)
                norm_origin = _normalize_repo_id(resolved_origin)
                if norm_arg != norm_origin:
                    violations.append(
                        f"Explicit --repo ({safe_repo!r}) disagrees with local repository remote.origin.url ({safe_origin!r}) during --source-bundle-gcs staging."
                    )
            if isinstance(allowed_repos, list):
                if not resolved_origin or resolved_origin.lower() == "gcs-source-bundle":
                    violations.append(
                        f"Real local repository remote.origin.url is required when {found_policy} enforces allowed_repos={allowed_repos} for --source-bundle-gcs."
                    )
                else:
                    norm_origin = _normalize_repo_id(resolved_origin)
                    norm_allowed = {_normalize_repo_id(str(r)) for r in allowed_repos}
                    if not norm_origin or norm_origin not in norm_allowed:
                        violations.append(
                            f"Local repository origin {safe_origin!r} is not permitted by {found_policy} allowed_repos={allowed_repos}"
                        )
        elif isinstance(allowed_repos, list):
            if not clean_used or clean_used.lower() == "gcs-source-bundle":
                violations.append(
                    f"Real repository URL is required when {found_policy} enforces allowed_repos={allowed_repos}; 'gcs-source-bundle' cannot bypass the allowlist."
                )
            else:
                norm_used_repo = _normalize_repo_id(clean_used)
                norm_allowed = {_normalize_repo_id(str(r)) for r in allowed_repos}
                if not norm_used_repo or norm_used_repo not in norm_allowed:
                    violations.append(
                        f"Repository {safe_repo!r} is not permitted by {found_policy} allowed_repos={allowed_repos}"
                    )

    cost_confirmed = bool(confirm_cloud_cost or _is_truthy(env.get("AGYSTACK_CONFIRM_CLOUD_COST")))
    if live_dispatch and not cost_confirmed:
        violations.append(
            "Cloud Run dispatch requires explicit --confirm-cloud-cost or AGYSTACK_CONFIRM_CLOUD_COST=1."
        )

    for s_key, s_ref in (secrets_mapping or {}).items():
        if not isinstance(s_ref, str) or _PLAINTEXT_SECRET_TOKEN_RE.search(s_ref) or not _SECRET_MANAGER_REF_RE.fullmatch(s_ref.strip()):
            violations.append(
                f"Secret mapping for {s_key!r} must be a GCP Secret Manager reference (e.g. agystack-gh-token:latest), not a plaintext token."
            )

    has_secret_gh = any(str(k).strip().upper() == "GH_TOKEN" for k in secret_keys)
    if source_bundle_gcs:
        source_auth_mode = "gcs_source_bundle"
        if not (gcs_bucket and str(gcs_bucket).strip()):
            violations.append("--source-bundle-gcs requires --gcs-bucket (or runtime gcs_bucket).")
    elif has_secret_gh:
        source_auth_mode = "secret_manager_gh_token"
    else:
        source_auth_mode = "none"
        msg = (
            "VM GH_TOKEN forwarding is prohibited. Configure Secret Manager GH_TOKEN "
            "(--set-secrets GH_TOKEN=agystack-gh-token:latest or runtime secrets) or use --source-bundle-gcs."
        )
        if live_dispatch:
            violations.append(msg)
        else:
            warnings.append(msg)

    raw_privacy = policy_data.get("privacy_tier") if isinstance(policy_data, dict) else None
    if isinstance(raw_privacy, str) and raw_privacy.strip().lower() in ("zero-pii", "restricted"):
        privacy_tier = raw_privacy.strip().lower()
    elif isinstance(policy_data, dict) and policy_data.get("cloud_swarm_allowed") is False:
        privacy_tier = "restricted"
    else:
        privacy_tier = "unknown"

    live_ready = (
        not violations
        and policy_present
        and bool(policy_data and policy_data.get("cloud_swarm_allowed") is True)
        and privacy_tier == "zero-pii"
        and cost_confirmed
        and source_auth_mode != "none"
        and 1 <= task_count <= effective_cap
    )

    return {
        "allowed": not violations,
        "live_ready": live_ready,
        "cost_confirmed": cost_confirmed,
        "policy_present": policy_present,
        "policy_path": str(found_policy) if found_policy else None,
        "policy_allowed": bool(policy_data.get("cloud_swarm_allowed")) if isinstance(policy_data, dict) else None,
        "privacy_tier": privacy_tier,
        "effective_max_tasks": effective_cap,
        "ceiling_max_tasks": ceiling,
        "task_count": task_count,
        "source_auth_mode": source_auth_mode,
        "violations": violations,
        "warnings": warnings,
    }


def resolve_dispatch_route(
    *,
    runtime_arg: str,
    workload_kind: str,
    estimated_local_s: float,
    task_count: int,
    admission: Dict[str, Any],
    skill: Optional[str] = None,
    cloud_auth_ready: bool = True,
) -> exec_router.RouteDecision:
    """Resolve placement via exec_router using strict privacy_tier from cloud policy."""
    raw_privacy = str(admission.get("privacy_tier") or "unknown").lower()
    repo_privacy: exec_router.RepoPrivacy
    if raw_privacy == "zero-pii":
        repo_privacy = "zero-pii"
    elif raw_privacy == "restricted":
        repo_privacy = "restricted"
    else:
        repo_privacy = "unknown"
    explicit_runtime: Optional[exec_router.RuntimeTarget] = None
    if runtime_arg != "auto":
        explicit_runtime = runtime_arg  # type: ignore[assignment]
    kind_val: exec_router.WorkloadKind = workload_kind  # type: ignore[assignment]
    policy = exec_router.RouterPolicy(
        max_cloud_tasks=max(
            exec_router.DEFAULT_MAX_CLOUD_TASKS,
            int(admission.get("effective_max_tasks") or exec_router.DEFAULT_MAX_CLOUD_TASKS),
        )
    )
    spec = exec_router.WorkloadSpec(
        kind=kind_val,
        estimated_local_s=estimated_local_s,
        task_count=task_count,
        repo_privacy=repo_privacy,
        skill=skill,
        explicit_runtime=explicit_runtime,
        cloud_auth_ready=cloud_auth_ready,
    )
    return exec_router.route_workload(spec, policy=policy)


def main() -> None:
    parser = argparse.ArgumentParser(description="Dispatch parallel Cloud Run swarm workers.")
    parser.add_argument("--manifest", type=str, help="Path to manifest JSON or JSON string.")
    parser.add_argument("--seed-lottery", type=int, help="Generate N coprime seed lottery tasks.")
    parser.add_argument("--gcs-bucket", type=str, help="GCS bucket name for run artifacts.")
    parser.add_argument("--gcs-prefix", type=str, default=None, help="GCS object prefix.")
    parser.add_argument("--harvest-gcs", type=str, help="GCS prefix to harvest results after execution.")
    parser.add_argument("--harvest-session", type=str, default=None, help="Harvest and rank candidate patches for an existing session ID from GCS without launching a new Cloud Run job")
    parser.add_argument("--wait-execution", type=str, default=None, help="Attach to a running Cloud Run execution, stream milestones, and harvest patches")
    parser.add_argument("--baseline-score", type=float, default=None, help="Baseline score float to compute score delta ranking against")
    parser.add_argument("--repo", type=str, help="Git repository URL.")
    parser.add_argument("--tasks", type=int, help="Task count override.")
    parser.add_argument("--parallelism", type=int, default=None, help="Concurrency limit (configured on Cloud Run Job template via setup_runtime.py; execute inherits template setting).")
    parser.add_argument("--max-retries", type=int, default=0, help="Max retry attempts per task (configured on Cloud Run Job template via setup_runtime.py; execute inherits template setting).")
    parser.add_argument("--job-name", type=str, help="Cloud Run Job name.")
    parser.add_argument("--region", type=str, help="GCP region (e.g. us-central1).")
    parser.add_argument("--project", type=str, help="GCP project ID.")
    parser.add_argument("--model", type=str, help="Model override for workers (default: inherit).")
    parser.add_argument("--parent-model", type=str, default=None, help="Parent session model to inherit in swarm workers.")
    vertex_group = parser.add_mutually_exclusive_group()
    vertex_group.add_argument("--vertex", action="store_true", help="Enable Vertex AI mode.")
    vertex_group.add_argument(
        "--no-vertex",
        action="store_true",
        help="Force AI Studio (GEMINI_API_KEY) mode and disable Vertex AI.",
    )
    parser.add_argument("--vertex-location", type=str, default=None, help="Vertex AI location (e.g. global or us-central1).")
    parser.add_argument("--preflight", action="store_true", help="Run pre-flight quota, auth, and git connectivity checks.")
    parser.add_argument("--no-preflight", action="store_true", help="Skip pre-flight checks.")
    parser.add_argument("--dry-run", action="store_true", help="Print payload and command without executing.")
    parser.add_argument("--confirm-cloud-cost", action="store_true", help="Explicitly confirm Cloud Run compute charges before live dispatch (or set AGYSTACK_CONFIRM_CLOUD_COST=1).")
    parser.add_argument("--max-tasks-cap", type=int, default=None, help="Hard task cap override (default 16, ceiling 32 unless raised in .agystack-cloud-policy.json up to 64).")
    parser.add_argument("--source-bundle-gcs", action="store_true", help="Stage a clean git bundle to GCS so workers clone without GH_TOKEN.")
    parser.add_argument("--cloud-policy", type=str, default=None, help="Explicit path to .agystack-cloud-policy.json.")
    parser.add_argument("--show-policy", action="store_true", help="Inspect and print repo cloud policy and admission checks without launching compute.")
    parser.add_argument("--wait", dest="wait", action="store_true", help="Wait for job completion, stream milestones, and harvest reports (default).")
    parser.add_argument("--no-wait", dest="wait", action="store_false", help="Do not wait for job completion; dispatch asynchronously.")
    parser.add_argument("--session", "--session-id", dest="session_id", type=str, help="Swarm session ID (default: swarm-<timestamp>).")
    parser.add_argument("--orchestrator-timeout", type=float, default=600.0, help="Timeout in seconds for orchestrator replies (default: 600.0).")
    parser.add_argument("--set-secrets", type=str, help="Comma-separated secrets mapping for Cloud Run Job (e.g. GEMINI_API_KEY=gemini-key:latest).")
    parser.add_argument("--base-branch", type=str, default=None, help="Base branch for workers to checkout (default: remote default branch).")
    parser.add_argument("--conversation-id", type=str, default=None, help="Coordinator conversation ID for swarm dashboard artifact.")
    parser.add_argument("--ignore-partial-failures", action="store_true", help="Allow promotion of candidate patches from partially-failed swarm executions.")
    parser.add_argument("--list-models", action="store_true", help="List supported cloud swarm models and their Model Garden friction tiers.")
    parser.add_argument("--runtime", choices=("auto", "local", "cloud-run", "spot"), default="auto", help="Execution runtime placement (default: auto calibrated router).")
    parser.add_argument("--workload-kind", choices=("verify", "sweep", "llm-fanout", "monolithic"), default="verify", help="Workload shape for calibrated auto-routing.")
    parser.add_argument("--estimated-local-s", type=float, default=60.0, help="Estimated local single-VM duration in seconds for calibrated routing.")
    parser.add_argument("--skill", type=str, default=None, help="Invoked skill name (e.g. swarm, cloud-swarm).")
    parser.add_argument("--spot-image", type=str, default=None, help="Override GCE image name for Spot execution.")
    parser.add_argument("--action-cache-bucket", type=str, default=None, help="Optional GCS CAS action cache bucket for inner-loop command tasks.")
    parser.set_defaults(wait=True)

    subparsers = parser.add_subparsers(dest="subcommand", help="Optional subcommand")
    steer_sub = subparsers.add_parser("steer", help="Send a steering instruction to worker(s)")
    steer_sub.add_argument("--task", type=str, required=True, help="Task index or 'all' for broadcast")
    steer_sub.add_argument("--instruction", "--text", dest="instruction", type=str, required=True, help="Steering instruction text")
    steer_sub.add_argument("--session", "--session-id", dest="session", type=str, help="Session ID")
    steer_sub.add_argument("--gcs-bucket", type=str, help="GCS bucket name")
    steer_sub.add_argument("--task-count", "--max-tasks", dest="max_tasks", type=int, default=None, help="Total task count")

    mailbox_parser = subparsers.add_parser("mailbox", help="Interact with worker mailboxes")
    mailbox_subparsers = mailbox_parser.add_subparsers(dest="mailbox_action", help="Mailbox action")

    # mailbox list
    list_p = mailbox_subparsers.add_parser("list", help="List pending questions across workers")
    list_p.add_argument("--session", type=str, help="Session ID")
    list_p.add_argument("--gcs-bucket", type=str, help="GCS bucket name")

    # mailbox reply
    reply_p = mailbox_subparsers.add_parser("reply", help="Reply to a worker question")
    reply_p.add_argument("--task", type=int, required=True, help="Task index")
    reply_p.add_argument("--seq", type=int, required=True, help="Sequence number of the question")
    reply_p.add_argument("--text", type=str, required=True, help="Reply text")
    reply_p.add_argument("--session", type=str, help="Session ID")
    reply_p.add_argument("--gcs-bucket", type=str, help="GCS bucket name")

    # mailbox steer
    steer_p = mailbox_subparsers.add_parser("steer", help="Send a steering instruction to a worker")
    steer_p.add_argument("--task", type=str, required=True, help="Task index or 'all' for broadcast")
    steer_p.add_argument("--instruction", "--text", dest="instruction", type=str, required=True, help="Steering instruction text")
    steer_p.add_argument("--session", "--session-id", dest="session", type=str, help="Session ID")
    steer_p.add_argument("--gcs-bucket", type=str, help="GCS bucket name")
    steer_p.add_argument("--task-count", "--max-tasks", dest="max_tasks", type=int, default=None, help="Total task count")

    args = parser.parse_args()

    if getattr(args, "list_models", False):
        print("""
Vertex AI Model Garden Tiers for Cloud Swarms:
-----------------------------------------------------------------------------------------
Tier 1: Native MaaS (Instant Serverless, Zero Forms)
  - gemini-4-neon               Global Vertex AI endpoint, frontier reasoning & coding (512K context)
  - gemini-4-carbon             Global Vertex AI endpoint, frontier reasoning & systems engineering
  - gemini-helium               Global Vertex AI endpoint, default fast execution & verification (512K context)
  - gemini-4-hydrogen           Global Vertex AI endpoint (legacy fallback; succeeded by gemini-helium)
  - gemini-4-argon              Global Vertex AI endpoint (legacy; deprecated Nov 30, 2026)
  - gemini-3.8-flash            Global Vertex AI endpoint (legacy; deprecated Nov 30, 2026)
  - gemini-3.1-pro              Global Vertex AI endpoint, high capability
  - deepseek-v4.1-flash         Global Vertex AI endpoint (deepseek-ai namespace)

Tier 2: Gated Partner MaaS (One-Time Console Agreement Form Required)
  - claude-3-7-sonnet           Regional endpoint (us-east5/us-central1)
  - claude-3-5-sonnet           Regional endpoint (us-east5/us-central1)
  - claude-3-opus               Regional endpoint (us-east5/us-central1)

Tier 3: Dedicated GPU Cluster Endpoints (Self-Hosted, Not Serverless)
  - glm-5-3-flash               Requires dedicated 8x H100/B200 GPU cluster
  - llama-3.3-70b               Requires dedicated multi-GPU cluster
-----------------------------------------------------------------------------------------
""".strip())
        return

    if args.subcommand == "steer":
        runtime_cfg = find_runtime_config() or {}
        session_id = args.session or os.environ.get("SWARM_SESSION_ID") or os.environ.get("SESSION_ID") or "default"
        bkt = args.gcs_bucket or runtime_cfg.get("gcs_bucket") or os.environ.get("GCS_BUCKET") or os.environ.get("GCS_RESULTS_BUCKET")
        handle_mailbox_steer(
            task_index=args.task,
            text=args.instruction,
            session_id=session_id,
            bucket_name=bkt,
            max_tasks=getattr(args, "max_tasks", None),
        )
        return

    if args.subcommand == "mailbox":
        runtime_cfg = find_runtime_config() or {}
        session_id = args.session or os.environ.get("SWARM_SESSION_ID") or os.environ.get("SESSION_ID") or "default"
        bkt = args.gcs_bucket or runtime_cfg.get("gcs_bucket") or os.environ.get("GCS_BUCKET") or os.environ.get("GCS_RESULTS_BUCKET")
        if args.mailbox_action == "list":
            handle_mailbox_list(session_id=session_id, bucket_name=bkt)
        elif args.mailbox_action == "reply":
            handle_mailbox_reply(task_index=args.task, seq=args.seq, text=args.text, session_id=session_id, bucket_name=bkt)
        elif args.mailbox_action == "steer":
            handle_mailbox_steer(
                task_index=args.task,
                text=args.instruction,
                session_id=session_id,
                bucket_name=bkt,
                max_tasks=getattr(args, "max_tasks", None),
            )
        else:
            mailbox_parser.print_help()
        return

    harvest_bucket_override = (
        (args.gcs_bucket or "").strip()
        or os.environ.get("GCS_BUCKET", "").strip()
        or os.environ.get("GCS_RESULTS_BUCKET", "").strip()
    )
    try:
        runtime_cfg = find_runtime_config(raise_on_invalid=True) or {}
    except ValueError as exc:
        if args.harvest_session and harvest_bucket_override:
            print(
                f"Warning: Ignoring invalid runtime config during --harvest-session: {exc}",
                file=sys.stderr,
            )
            runtime_cfg = {}
        else:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)

    job_name = args.job_name or runtime_cfg.get("job_name") or "agystack-swarm-worker"
    region = args.region or runtime_cfg.get("region") or "us-central1"
    project = args.project or runtime_cfg.get("project_id")
    parallelism = args.parallelism if args.parallelism is not None else runtime_cfg.get("parallelism", 16)
    gcs_bucket = args.gcs_bucket if args.gcs_bucket is not None else runtime_cfg.get("gcs_bucket", "")

    if args.harvest_session:
        session_id = args.harvest_session.strip()
        bkt = gcs_bucket or os.environ.get("GCS_BUCKET") or os.environ.get("GCS_RESULTS_BUCKET")
        if not bkt:
            print("Error: GCS bucket name must be specified via --gcs-bucket, GCS_BUCKET, or agystack-runtime.json", file=sys.stderr)
            sys.exit(1)
        prefix = args.gcs_prefix or f"swarms/{session_id}"
        dest_dir = Path(".slices") / session_id
        try:
            from result_harvester import harvest_candidate_patches
            harvested_patches = harvest_candidate_patches(
                bucket_name=bkt,
                prefix=prefix,
                dest_dir=dest_dir,
                baseline_score=args.baseline_score,
                sort_by_delta=True,
            )
        except Exception as exc:
            print(f"Error: Failed to harvest GCS results for session {session_id}: {exc}", file=sys.stderr)
            sys.exit(1)

        failed_count = failed_task_count(harvested_patches, args.tasks) if args.tasks and args.tasks > 0 else 1
        print_candidate_patches_table(
            harvested_patches, baseline_score=args.baseline_score, failed_count=failed_count,
            allow_partial=args.ignore_partial_failures,
        )
        if not args.tasks:
            print("Complete task coverage is unknown. Supply --tasks to verify the expected count.")
        if failed_count:
            sys.exit(1)
        return

    if args.wait_execution:
        execution_name = args.wait_execution.strip()
        session_id = args.session_id or os.environ.get("SWARM_SESSION_ID") or os.environ.get("SESSION_ID")
        if not session_id:
            recovered_session = recover_session_id_from_execution(
                execution_name=execution_name,
                region=region,
                project=project,
            )
            if recovered_session:
                session_id = recovered_session
            else:
                session_id = f"swarm-{int(time.time())}"

        try:
            wait_model = resolve_swarm_model(
                cli_model=args.model,
                runtime_model=runtime_cfg.get("model"),
                parent_model=getattr(args, "parent_model", None),
            )
        except ValueError:
            wait_model = (args.model or runtime_cfg.get("model") or "").strip() or None

        bkt = gcs_bucket or os.environ.get("GCS_BUCKET") or os.environ.get("GCS_RESULTS_BUCKET")
        task_count = args.tasks or 1
        dashboard_writer = SwarmDashboardWriter(
            session_id=session_id,
            conversation_id=args.conversation_id or os.environ.get("CONVERSATION_ID"),
            task_count=task_count,
            project=project,
            region=region,
            execution_name=execution_name,
            gcs_bucket=bkt,
            model=wait_model,
        )
        dashboard_writer.write()
        print(f"Attaching to Cloud Run execution '{execution_name}' in region '{region}'...")
        desc_data, exec_succeeded, failure_msg = wait_for_execution(
            execution_name=execution_name,
            project=project,
            region=region,
            task_count=task_count,
            session_id=session_id,
            dashboard_writer=dashboard_writer,
        )
        if not exec_succeeded:
            print(f"Error: Cloud Run execution '{execution_name}' failed: {failure_msg}", file=sys.stderr)
        else:
            print("Job execution completed.")

        harvest_target = args.harvest_gcs or (args.gcs_prefix or (f"swarms/{session_id}" if bkt else None))
        harvested_patches = []
        if harvest_target is not None and bkt:
            try:
                from result_harvester import harvest_candidate_patches
                dest_dir = Path(".slices") / session_id
                harvested_patches = harvest_candidate_patches(
                    bucket_name=bkt,
                    prefix=harvest_target,
                    dest_dir=dest_dir,
                    baseline_score=args.baseline_score,
                    sort_by_delta=True,
                )
            except Exception as exc:
                print(f"Warning: Failed to harvest GCS results: {exc}", file=sys.stderr)

        expected_count = args.tasks
        if isinstance(desc_data, dict):
            expected_count = desc_data.get("spec", {}).get("taskCount", desc_data.get("taskCount", expected_count))
        failed_cnt = failed_task_count(harvested_patches, expected_count) if type(expected_count) is int and expected_count > 0 else 1
        if not exec_succeeded:
            failed_cnt = max(1, failed_cnt)
        if harvested_patches:
            print_candidate_patches_table(
                harvested_patches,
                baseline_score=args.baseline_score,
                exec_succeeded=exec_succeeded,
                failed_count=failed_cnt,
                allow_partial=getattr(args, "ignore_partial_failures", False),
            )

        if not exec_succeeded or failed_cnt:
            print("Execution lacks complete passing task status coverage.", file=sys.stderr)
            sys.exit(1)
        return

    try:
        model = resolve_swarm_model(
            cli_model=args.model,
            runtime_model=runtime_cfg.get("model"),
            parent_model=getattr(args, "parent_model", None),
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    cli_vertex_loc = (
        args.vertex_location.strip()
        if isinstance(args.vertex_location, str) and args.vertex_location.strip()
        else None
    )
    raw_cfg_loc = runtime_cfg.get("vertex_location")
    cfg_vertex_loc = (
        raw_cfg_loc.strip()
        if isinstance(raw_cfg_loc, str) and raw_cfg_loc.strip()
        else None
    )
    explicit_vertex_loc = cli_vertex_loc or (
        cfg_vertex_loc if cfg_vertex_loc and cfg_vertex_loc.lower() != "global" else None
    )
    if explicit_vertex_loc:
        vertex_location = explicit_vertex_loc
    else:
        vertex_location = _default_location_for_model(model, region)

    if args.no_vertex:
        use_vertex = False
    else:
        use_vertex = args.vertex or runtime_cfg.get("auth_mode") == "vertex" or runtime_cfg.get("vertex") is True
        if is_partner_model and is_partner_model(model):
            use_vertex = True
        elif model and "deepseek" in model.lower():
            use_vertex = True

        gemini_api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not gemini_api_key and (project or _is_vertex_only_model(model)):
            use_vertex = True

    tasks_list: List[Any] = []
    sys.path.insert(0, str(Path(__file__).parent))

    if args.seed_lottery:
        from manifest_generator import generate_seed_lottery
        tasks_list = generate_seed_lottery(seeds_count=args.seed_lottery)
    elif args.manifest:
        try:
            tasks_list = load_manifest(args.manifest)
        except Exception as exc:
            print(f"Error: Failed to load manifest: {exc}", file=sys.stderr)
            sys.exit(1)

    try:
        resolve_execution_limits()
        for task in tasks_list:
            if isinstance(task, dict):
                resolve_execution_limits(task.get("execution_limits", {}), environ={})
    except ValueError as exc:
        parser.error(str(exc))
    if args.no_vertex:
        try:
            validate_no_vertex_models(model=model, tasks=tasks_list)
        except ValueError as exc:
            parser.error(str(exc))
    else:
        if any(
            isinstance(task, dict)
            and isinstance(task.get("model"), str)
            and task["model"].strip()
            and _is_vertex_only_model(resolve_swarm_model(cli_model=task["model"].strip(), parent_model=model))
            for task in tasks_list
        ):
            use_vertex = True
        if not explicit_vertex_loc and tasks_list:
            vertex_location = _resolve_manifest_vertex_location(
                top_model=model,
                tasks_list=tasks_list,
                region=region,
                current_vertex_location=vertex_location,
            )
    task_count = args.tasks or (len(tasks_list) if tasks_list else 1)
    if tasks_list and task_count != len(tasks_list):
        parser.error("--tasks must match the manifest task count")
    manifest_serialized = json.dumps(tasks_list) if tasks_list else ""

    if args.repo and args.repo.strip().lower() == "gcs-source-bundle":
        print(
            "Error: 'gcs-source-bundle' is reserved and cannot be passed to --repo.",
            file=sys.stderr,
        )
        sys.exit(1)

    local_origin_url = get_git_remote_url(_find_repo_root(Path.cwd()))
    repo_url = args.repo or local_origin_url
    gemini_api_key = os.environ.get("GEMINI_API_KEY", "").strip()

    secrets_mapping: Optional[Dict[str, str]] = None
    if getattr(args, "set_secrets", None):
        secrets_mapping = {}
        for part in args.set_secrets.split(","):
            part = part.strip()
            if "=" in part:
                k, v = part.split("=", 1)
                secrets_mapping[k.strip()] = v.strip()
            elif part:
                secrets_mapping[part] = part
    elif runtime_cfg.get("secrets"):
        cfg_sec = runtime_cfg.get("secrets")
        if isinstance(cfg_sec, dict):
            secrets_mapping = dict(cfg_sec)
        elif isinstance(cfg_sec, str):
            secrets_mapping = {}
            for part in cfg_sec.split(","):
                part = part.strip()
                if "=" in part:
                    k, v = part.split("=", 1)
                    secrets_mapping[k.strip()] = v.strip()
                elif part:
                    secrets_mapping[part] = part
        elif isinstance(cfg_sec, (list, tuple)):
            secrets_mapping = {}
            for part in cfg_sec:
                part = str(part).strip()
                if "=" in part:
                    k, v = part.split("=", 1)
                    secrets_mapping[k.strip()] = v.strip()
                elif part:
                    secrets_mapping[part] = part
    elif runtime_cfg.get("secrets_mapping"):
        cfg_sec = runtime_cfg.get("secrets_mapping")
        if isinstance(cfg_sec, dict):
            secrets_mapping = dict(cfg_sec)

    active_secret_keys = extract_secret_keys(secrets_mapping, getattr(args, "set_secrets", None))
    secret_backed_api_key = any(str(k).strip().upper() == "GEMINI_API_KEY" for k in active_secret_keys)
    secret_backed_gh_token = any(str(k).strip().upper() == "GH_TOKEN" for k in active_secret_keys)

    live_dispatch = not args.dry_run and not args.preflight and not getattr(args, "show_policy", False)
    explicit_cloud_mode = bool(args.preflight or getattr(args, "show_policy", False))
    admission = validate_cloud_admission(
        repo_dir=Path.cwd(),
        policy_path=getattr(args, "cloud_policy", None),
        task_count=task_count,
        model=model,
        tasks=tasks_list,
        repo_url=repo_url,
        active_secret_keys=active_secret_keys,
        secrets_mapping=secrets_mapping,
        source_bundle_gcs=bool(getattr(args, "source_bundle_gcs", False)),
        gcs_bucket=gcs_bucket,
        confirm_cloud_cost=bool(getattr(args, "confirm_cloud_cost", False)),
        max_tasks_cap_arg=getattr(args, "max_tasks_cap", None),
        live_dispatch=live_dispatch if explicit_cloud_mode else False,
        require_policy=bool(getattr(args, "show_policy", False)),
        local_origin_url=local_origin_url,
    )

    if getattr(args, "show_policy", False) and not args.dry_run:
        print(json.dumps(admission, indent=2))
        if not admission["allowed"]:
            for err in admission["violations"]:
                print(f"Error [Admission]: {err}", file=sys.stderr)
            sys.exit(1)
        return

    if explicit_cloud_mode:
        if admission["violations"]:
            for err in admission["violations"]:
                print(f"Error [Admission]: {err}", file=sys.stderr)
            sys.exit(1)
        for warn in admission["warnings"]:
            print(f"Warning [Admission]: {warn}", file=sys.stderr)
        route_decision = None
    else:
        route_decision = resolve_dispatch_route(
            runtime_arg=args.runtime,
            workload_kind=args.workload_kind,
            estimated_local_s=args.estimated_local_s,
            task_count=task_count,
            admission=admission,
            skill=args.skill,
            cloud_auth_ready=bool(use_vertex or gemini_api_key or secret_backed_api_key or args.dry_run),
        )
        if route_decision.target == "local" and route_decision.admitted:
            payload = {
                "runtime": "local",
                "tasks_count": task_count,
                "route_decision": route_decision.to_dict(),
                "admission": admission,
                "gcloud_command": None,
            }
            print(json.dumps(payload, indent=2))
            return

        if live_dispatch and not admission["policy_present"] and args.runtime in ("cloud-run", "spot"):
            print(
                f"Error [Admission]: Missing repo cloud policy {CLOUD_POLICY_FILENAME} "
                f'with {{"cloud_swarm_allowed": true, "privacy_tier": "zero-pii"}}.',
                file=sys.stderr,
            )
            sys.exit(1)
        if admission["violations"]:
            for err in admission["violations"]:
                print(f"Error [Admission]: {err}", file=sys.stderr)
            sys.exit(1)
        if not route_decision.admitted:
            allow_unpolicied_dry_run = bool(
                args.dry_run
                and args.runtime in ("cloud-run", "spot")
                and not admission["policy_present"]
            )
            if not allow_unpolicied_dry_run:
                print(f"Error [Router]: {route_decision.reason}", file=sys.stderr)
                for v in route_decision.policy_violations:
                    print(f"Error [Router]: {v}", file=sys.stderr)
                sys.exit(1)

        if live_dispatch:
            admission = validate_cloud_admission(
                repo_dir=Path.cwd(),
                policy_path=getattr(args, "cloud_policy", None),
                task_count=task_count,
                model=model,
                tasks=tasks_list,
                repo_url=repo_url,
                active_secret_keys=active_secret_keys,
                secrets_mapping=secrets_mapping,
                source_bundle_gcs=bool(getattr(args, "source_bundle_gcs", False)),
                gcs_bucket=gcs_bucket,
                confirm_cloud_cost=bool(getattr(args, "confirm_cloud_cost", False)),
                max_tasks_cap_arg=getattr(args, "max_tasks_cap", None),
                live_dispatch=True,
                require_policy=True,
                local_origin_url=local_origin_url,
            )
            if admission["violations"]:
                for err in admission["violations"]:
                    print(f"Error [Admission]: {err}", file=sys.stderr)
                sys.exit(1)
        for warn in admission["warnings"]:
            print(f"Warning [Admission]: {warn}", file=sys.stderr)

        if route_decision.target == "spot":
            if not project and not args.dry_run:
                print("Error: GCP project is required for Spot execution.", file=sys.stderr)
                sys.exit(1)
            spot_project = project or "dry-run-project"
            spot_session = args.session_id or f"spot-{int(time.time())}"
            spot_instance = re.sub(r"[^a-z0-9-]", "-", f"agystack-{spot_session}".lower()).strip("-")[:60]
            if len(spot_instance) < 2 or not spot_instance[0].isalpha():
                spot_instance = f"agystack-{spot_instance}"[:60]
            spot_instance = spot_instance.rstrip("-") or "agystack-spot-run"
            spot_image = args.spot_image or runtime_cfg.get("spot_image") or spot_runner.PRODUCTION_IMAGE_NAME
            spot_cfg = spot_runner.SpotBootConfig(
                project_id=spot_project,
                instance_name=spot_instance,
                image_name=spot_image,
            )
            if not tasks_list:
                print(
                    "Error [Spot]: Spot execution requires at least one command task.",
                    file=sys.stderr,
                )
                sys.exit(1)
            spot_commands: list[str] = []
            for task_entry in tasks_list:
                raw_cmd = task_entry.get("command") if isinstance(task_entry, dict) else None
                if not isinstance(raw_cmd, str) or not raw_cmd.strip():
                    print(
                        "Error [Spot]: Spot runner supports command tasks only; "
                        "use --runtime cloud-run for agent tasks.",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                spot_commands.append(raw_cmd)
            spot_cmd = spot_commands[0] if len(spot_commands) == 1 else "\n".join(spot_commands)
            spot_log_uri = (
                f"gs://{gcs_bucket.removeprefix('gs://').strip('/')}/spot/{spot_session}/job.log"
                if gcs_bucket
                else None
            )
            spot_res = spot_runner.boot_spot_instance(
                spot_cfg,
                dry_run=args.dry_run,
                job_command=spot_cmd,
                gcs_log_uri=spot_log_uri,
            )
            print(
                json.dumps(
                    {
                        "runtime": "spot",
                        "tasks_count": task_count,
                        "route_decision": route_decision.to_dict(),
                        "spot_boot": spot_res.to_dict(),
                        "admission": admission,
                    },
                    indent=2,
                )
            )
            if not spot_res.ok:
                sys.exit(1)
            return

    # For standalone --preflight only: preserve legacy optional env GH_TOKEN probe if present,
    # never calling `gh auth token` and never forwarding GH_TOKEN into Cloud Run env vars.
    preflight_gh_token = os.environ.get("GH_TOKEN", "").strip() or os.environ.get("GITHUB_TOKEN", "").strip()

    should_run_preflight = args.preflight or (not args.no_preflight and not args.dry_run)
    if should_run_preflight:
        try:
            run_preflight(
                repo_url=repo_url,
                gh_token=preflight_gh_token,
                use_vertex=use_vertex,
                gemini_api_key=gemini_api_key,
                project=project,
                region=region,
                model=model,
                dry_run=args.dry_run,
                vertex_location=vertex_location,
                base_branch=args.base_branch,
                gcs_bucket=gcs_bucket,
                runtime=runtime_cfg.get("runtime", "cloud-run"),
                no_vertex=args.no_vertex,
                tasks=tasks_list,
                explicit_vertex_location=bool(explicit_vertex_loc),
                secret_backed_api_key=secret_backed_api_key,
                secret_backed_gh_token=secret_backed_gh_token,
                source_bundle_gcs=bool(getattr(args, "source_bundle_gcs", False)),
            )
        except RuntimeError as exc:
            print(f"Error [Pre-Flight]: {exc}", file=sys.stderr)
            sys.exit(1)
        if args.preflight and not args.dry_run:
            print("Pre-flight checks passed successfully.")
            return

    if not repo_url and not getattr(args, "source_bundle_gcs", False):
        print("Error: Git repo URL not provided and could not be inferred from remote.origin.url", file=sys.stderr)
        sys.exit(1)

    if not use_vertex and not gemini_api_key and not args.dry_run and not secret_backed_api_key:
        print("Error: GEMINI_API_KEY environment variable is required when not in Vertex AI mode.", file=sys.stderr)
        sys.exit(1)

    env_vars: Dict[str, str] = {
        "REPO_URL": clean_repo_url(repo_url) if repo_url else "gcs-source-bundle",
    }

    if not use_vertex and not secret_backed_api_key:
        if gemini_api_key:
            env_vars["GEMINI_API_KEY"] = gemini_api_key
        elif args.dry_run:
            env_vars["GEMINI_API_KEY"] = "DRY_RUN_KEY"

    if use_vertex:
        env_vars["USE_VERTEX_AI"] = "1"
        if project:
            env_vars["VERTEXAI_PROJECT"] = project
        env_vars["VERTEXAI_LOCATION"] = vertex_location
        if explicit_vertex_loc:
            env_vars["VERTEXAI_LOCATION_EXPLICIT"] = "1"
        if region and region != "global":
            env_vars["GCP_REGION"] = region
    else:
        env_vars["USE_VERTEX_AI"] = "0"

    session_id = args.session_id or f"swarm-{int(time.time())}"
    env_vars["SWARM_SESSION_ID"] = session_id
    env_vars["SESSION_ID"] = session_id
    for _name, env_key in LIMIT_ENV.items():
        if env_key in os.environ:
            env_vars[env_key] = os.environ[env_key]
    if args.orchestrator_timeout:
        env_vars["ORCHESTRATOR_TIMEOUT"] = str(args.orchestrator_timeout)
    if args.base_branch:
        env_vars["BASE_BRANCH"] = args.base_branch

    cache_bucket = (
        getattr(args, "action_cache_bucket", None)
        or runtime_cfg.get("action_cache_bucket")
        or ""
    ).strip()
    if cache_bucket:
        try:
            action_cache.enforce_inner_loop_only(environ=os.environ)
            env_vars["AGYSTACK_ACTION_CACHE_BUCKET"] = cache_bucket
        except action_cache.CacheTrustBoundaryError as exc:
            print(f"Warning [ActionCache]: {exc}", file=sys.stderr)

    gcs_bucket = args.gcs_bucket if args.gcs_bucket is not None else runtime_cfg.get("gcs_bucket", "")
    gcs_prefix = args.gcs_prefix if args.gcs_prefix is not None else runtime_cfg.get("gcs_prefix")
    if not gcs_prefix and session_id:
        gcs_prefix = f"swarms/{session_id}"
    if gcs_bucket:
        env_vars["GCS_BUCKET"] = gcs_bucket
        env_vars["GCS_RESULTS_BUCKET"] = gcs_bucket
    if gcs_prefix:
        env_vars["GCS_PREFIX"] = gcs_prefix

    if getattr(args, "source_bundle_gcs", False):
        try:
            bundle_uri = stage_source_bundle(
                repo_dir=_find_repo_root(Path.cwd()),
                bucket_name=gcs_bucket,
                session_id=session_id,
                base_branch=args.base_branch,
                dry_run=args.dry_run,
                project=project,
            )
            env_vars["SOURCE_BUNDLE_URI"] = bundle_uri
            if not args.dry_run:
                print(f"Staged clean source bundle at {bundle_uri}", flush=True)
        except Exception as exc:
            print(f"Error staging source bundle: {exc}", file=sys.stderr)
            sys.exit(1)

    manifest_uri = None
    if gcs_bucket and manifest_serialized:
        manifest_uri = stage_manifest(
            manifest_data=tasks_list or manifest_serialized,
            bucket_name=gcs_bucket,
            session_id=session_id,
            dry_run=args.dry_run,
            project=project,
        )
        if manifest_uri:
            env_vars["MANIFEST_URI"] = manifest_uri
            if not args.dry_run:
                print(f"Staged swarm manifest at {manifest_uri}", flush=True)

    if not manifest_uri and manifest_serialized:
        env_vars["TASK_MANIFEST"] = manifest_serialized

    if model:
        if model.lower().strip() in DEEPSEEK_CANONICAL_ALIASES:
            resolved_override = "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas"
        else:
            resolved_override = model
        env_vars["MODEL_OVERRIDE"] = resolved_override
        env_vars["DEFAULT_SWARM_MODEL"] = resolved_override

    try:
        dispatch_cmd = build_gcloud_command(
            job_name=job_name,
            tasks_count=task_count,
            parallelism=parallelism,
            region=region,
            project=project,
            env_vars=env_vars,
            wait=False,
            max_retries=args.max_retries,
            secrets_mapping=secrets_mapping,
            set_secrets=getattr(args, "set_secrets", None),
            auth_mode="vertex" if use_vertex else "api_key",
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    if args.dry_run:
        display_env = dict(env_vars)
        if display_env.get("GEMINI_API_KEY"):
            display_env["GEMINI_API_KEY"] = "REDACTED"
        display_cmd = build_gcloud_command(
            job_name=job_name,
            tasks_count=task_count,
            parallelism=parallelism,
            region=region,
            project=project,
            env_vars=display_env,
            wait=args.wait,
            max_retries=args.max_retries,
            secrets_mapping=secrets_mapping,
            set_secrets=getattr(args, "set_secrets", None),
            auth_mode="vertex" if use_vertex else "api_key",
        )
        payload = {
            "runtime": "cloud-run",
            "job_name": job_name,
            "tasks_count": task_count,
            "parallelism": parallelism,
            "max_retries": args.max_retries,
            "region": region,
            "project": project,
            "env_vars": display_env,
            "gcloud_command": " ".join(display_cmd),
            "admission": admission,
        }
        if route_decision is not None:
            payload["route_decision"] = route_decision.to_dict()
        if secrets_mapping:
            payload["secrets_mapping"] = secrets_mapping
        print(json.dumps(payload, indent=2))
        return

    if getattr(args, "set_secrets", None) and not args.dry_run:
        update_cmd = [
            _gcloud_bin_for_subprocess(), "run", "jobs", "update", job_name,
            f"--region={region}",
            f"--set-secrets={args.set_secrets}",
        ]
        if project:
            update_cmd.append(f"--project={project}")
        update_cmd = with_billing_project(update_cmd, project=project)
        try:
            print(f"Updating Cloud Run Job template '{job_name}' with secrets: {args.set_secrets}...")
            subprocess.run(update_cmd, capture_output=True, text=True, check=True)
        except subprocess.CalledProcessError as exc:
            print(f"Error updating job secrets: {exc.stderr.strip()}", file=sys.stderr)
            sys.exit(exc.returncode)

    projector = ShadowTranscriptProjector(session_id=session_id, task_count=task_count)
    dashboard_writer = SwarmDashboardWriter(
        session_id=session_id,
        conversation_id=getattr(args, "conversation_id", None) or os.environ.get("CONVERSATION_ID"),
        task_count=task_count,
        project=project,
        region=region,
        execution_name=None,
        gcs_bucket=gcs_bucket,
        model=model,
        tasks_list=tasks_list,
    )
    dashboard_writer.write()

    for t_idx in range(task_count):
        brief_text = ""
        if tasks_list and t_idx < len(tasks_list):
            item = tasks_list[t_idx]
            if isinstance(item, dict):
                brief_text = item.get("brief") or item.get("task_brief") or item.get("command") or ""
            elif isinstance(item, str):
                brief_text = item
        projector.init_task(t_idx, task_brief=brief_text)
        task_conv_url = format_conversation_url(session_id, t_idx)
        print(f"[Cloud Swarm] Task {t_idx} shadow session: {task_conv_url}", flush=True)

    print(f"Launching Cloud Run Job '{job_name}' with {task_count} tasks (parallelism: {parallelism})...")
    try:
        exec_cmd = list(dispatch_cmd)
        if exec_cmd and os.name == "nt" and Path(str(exec_cmd[0]).replace("\\", "/")).stem.lower() == "gcloud":
            exec_cmd[0] = _gcloud_bin_for_subprocess()
        proc = subprocess.run(
            exec_cmd,
            capture_output=True,
            text=True,
            check=True,
        )

        execution_name = None
        if proc.stdout:
            try:
                json_data = json.loads(proc.stdout)
                if isinstance(json_data, dict):
                    execution_name = json_data.get("metadata", {}).get("name") or json_data.get("name")
            except Exception:
                pass
        if not execution_name:
            m = re.search(r"\[([a-zA-Z0-9_\-]+)\]", proc.stderr + " " + proc.stdout)
            if m:
                execution_name = m.group(1)

        if execution_name:
            dashboard_writer.set_execution_name(execution_name)
            dashboard_writer.write()

        if not args.wait:
            if execution_name:
                print(f"Execution: {execution_name}")
                print(f"Session: {session_id}")
                print(f"To attach: python3 cloud_dispatch.py --wait-execution {execution_name} --session-id {session_id}")
            else:
                print("Dispatched Cloud Run Job execution asynchronously.")
                print(f"Session: {session_id}")
            return

        exec_succeeded = True
        exec_failure_msg = None
        if execution_name:
            print(f"Monitoring execution '{execution_name}' in region '{region}'...")
            _, exec_succeeded, exec_failure_msg = monitor_execution(
                execution_name=execution_name,
                project=project,
                region=region,
                task_count=task_count,
                projector=projector,
                session_id=session_id,
                dashboard_writer=dashboard_writer,
            )
            if not exec_succeeded:
                print(f"Error: Cloud Run execution '{execution_name}' failed: {exec_failure_msg}", file=sys.stderr)
            else:
                print("Job execution completed successfully.")
        else:
            print("Job execution completed.")

        logs_content = proc.stdout + "\n" + proc.stderr
        log_cmd_str = ""
        if execution_name:
            time.sleep(5)
            log_filter = f'resource.type="cloud_run_job" AND labels."run.googleapis.com/execution_name"="{execution_name}"'
            log_read_args = [
                _gcloud_bin_for_subprocess(),
                "logging",
                "read",
                log_filter,
                "--limit=2000",
                "--format=value(textPayload)",
                "--order=asc",
            ]
            log_cmd_str = f"gcloud logging read '{log_filter}' --limit=2000 --format=\"value(textPayload)\" --order=asc"
            if project:
                log_read_args.extend(["--project", project])
                log_cmd_str += f" --project={project}"
            log_read_args = with_billing_project(log_read_args, project=project)

            for _attempt in range(2):
                try:
                    log_res = subprocess.run(
                        log_read_args,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if log_res.stdout:
                        logs_content = log_res.stdout
                        break
                    time.sleep(5)
                except Exception as exc:
                    print(f"Warning: Failed to fetch container logs: {exc}", file=sys.stderr)


        harvest_target = args.harvest_gcs or (gcs_prefix if gcs_bucket else None)
        harvested_patches = []
        if harvest_target is not None and gcs_bucket:
            try:
                from result_harvester import harvest_candidate_patches

                dest_dir = Path(".slices") / session_id
                harvested_patches = harvest_candidate_patches(
                    bucket_name=gcs_bucket,
                    prefix=harvest_target,
                    dest_dir=dest_dir,
                    baseline_score=args.baseline_score,
                    sort_by_delta=True,
                )
            except Exception as exc:
                print(f"Warning: Failed to harvest GCS results: {exc}", file=sys.stderr)

        # Prioritize assembling report from harvested status.json files on GCS
        harvested_with_status = [p for p in harvested_patches if p.get("status_file") and p.get("status") != "UNKNOWN"]
        if harvested_with_status:
            report_items = harvested_patches
        else:
            report_items = parse_worker_logs(logs_content)

        print("\n" + "=" * 80)
        print(f"SWARM EXECUTION REPORT: {job_name}")
        print("=" * 80)
        print(f"{'Task':<8} | {'Status':<10} | {'Summary'}")
        print("-" * 80)
        pass_count = 0
        issues_count = 0
        blocked_count = 0

        for i, item in enumerate(report_items):
            task_id = item.get("task_index", i)
            st = item.get("status", "UNKNOWN")
            sm = item.get("summary", "").replace("\n", " ")[:60]
            if st == "PASS":
                pass_count += 1
            elif st == "ISSUES":
                issues_count += 1
            elif st == "BLOCKED":
                blocked_count += 1
            print(f"{task_id:<8} | {st:<10} | {sm}")

        if not report_items:
            print(f"Total tasks: {task_count}.")
            if execution_name:
                print(f"Execution: {execution_name}")
                print(f"No container logs returned yet. Run the following command to view traces:\n  {log_cmd_str}")
            else:
                print("Review Cloud Run console logs for per-container traces.")
        else:
            print("=" * 80)
            print(f"Total: {len(report_items)} | PASS: {pass_count} | ISSUES: {issues_count} | BLOCKED: {blocked_count}")
            print("=" * 80)

        failed_tasks_count = failed_task_count(report_items, task_count)
        if not exec_succeeded and failed_tasks_count == 0:
            failed_tasks_count = 1

        if harvested_patches:
            print_candidate_patches_table(
                harvested_patches,
                baseline_score=args.baseline_score,
                exec_succeeded=exec_succeeded,
                failed_count=failed_tasks_count,
                allow_partial=getattr(args, "ignore_partial_failures", False),
            )

        if not exec_succeeded or failed_tasks_count > 0:
            print(f"\n[STATUS: EXECUTION_FAILED] ({failed_tasks_count}/{len(report_items) or task_count} tasks failed; patches harvested with quarantine)")
        else:
            print(f"\n[STATUS: EXECUTION_SUCCESS] (All {len(report_items) or task_count} tasks succeeded)")

        cleanup_session(session_id=session_id, bucket_name=gcs_bucket)

        if not exec_succeeded or failed_tasks_count > 0:
            sys.exit(1)

    except subprocess.CalledProcessError as exc:
        err_out = exc.stderr or ""
        if gemini_api_key and gemini_api_key in err_out:
            err_out = err_out.replace(gemini_api_key, "REDACTED")
        print(f"Error executing Cloud Run job: {err_out}", file=sys.stderr)
        sys.exit(exc.returncode)


if __name__ == "__main__":
    main()
