import argparse
import importlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import types
from pathlib import Path

REMOTE_AUTH_GUIDANCE = (
    "Reconnect Google Cloud in Settings > Environment with your Antigravity account"
)
HEADLESS_AUTH_COMMAND = REMOTE_AUTH_GUIDANCE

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
    "--impersonate-service-account",
    "--configuration",
    "--account",
    "--verbosity",
})


def _detect_remote_gcloud_auth(environ=None):
    env = os.environ if environ is None else environ
    has_access_token = bool(str(env.get("CLOUDSDK_AUTH_ACCESS_TOKEN") or "").strip())
    token_file_val = str(env.get("CLOUDSDK_AUTH_ACCESS_TOKEN_FILE") or "").strip()
    token_file_exists = bool(token_file_val) and Path(token_file_val).is_file()
    cred_override_val = str(env.get("CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE") or "").strip()
    cred_override_exists = bool(cred_override_val) and Path(cred_override_val).is_file()

    source = None
    if token_file_val:
        source = "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE"
    elif has_access_token:
        source = "CLOUDSDK_AUTH_ACCESS_TOKEN"
    elif cred_override_val:
        source = "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"

    return {
        "active": has_access_token or token_file_exists or cred_override_exists,
        "has_token_env": has_access_token or bool(token_file_val) or bool(cred_override_val),
        "source": source,
        "file_missing": bool(token_file_val) and not token_file_exists,
    }


def is_remote_gcloud_auth_active(environ=None):
    env = os.environ if environ is None else environ
    return bool(
        str(env.get("CLOUDSDK_AUTH_ACCESS_TOKEN") or "").strip()
        or str(env.get("CLOUDSDK_AUTH_ACCESS_TOKEN_FILE") or "").strip()
    )


def _extract_gcloud_subcommand_path(cmd):
    if not cmd or not cmd[0] or Path(str(cmd[0]).replace("\\", "/")).stem.lower() != "gcloud":
        return []
    subpath = []
    skip_next = False
    for token in cmd[1:]:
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
    return subpath


def should_pass_billing_project(cmd):
    subpath = _extract_gcloud_subcommand_path(cmd)
    if not subpath:
        return False
    if subpath[0] in _BILLING_PROJECT_OMITTED_TOP_GROUPS:
        return False
    if subpath[:2] in (["alpha", "express"], ["beta", "express"]):
        return False
    if subpath[:4] == ["resource-manager", "tags", "bindings", "list"]:
        return False
    return True


def _extract_project_flag(cmd):
    args = [str(a) for a in cmd]
    for idx, arg in enumerate(args):
        if arg.startswith("--project="):
            val = arg.split("=", 1)[1].strip()
            if val:
                return val
        elif arg == "--project" and idx + 1 < len(args):
            val = args[idx + 1].strip()
            if val and not val.startswith("-"):
                return val
    return None


def apply_gcloud_billing_project(cmd, project_id=None, environ=None):
    cmd_list = list(cmd)
    env = os.environ if environ is None else environ
    if not is_remote_gcloud_auth_active(env) or not should_pass_billing_project(cmd_list):
        return cmd_list
    if any(str(a) == "--billing-project" or str(a).startswith("--billing-project=") for a in cmd_list):
        return cmd_list

    resolved_project = (
        _extract_project_flag(cmd_list)
        or (str(project_id).strip() if project_id else None)
        or str(env.get("CLOUDSDK_BILLING_QUOTA_PROJECT") or "").strip()
        or str(env.get("GOOGLE_CLOUD_PROJECT") or "").strip()
        or str(env.get("GCP_PROJECT") or "").strip()
        or str(env.get("VERTEXAI_PROJECT") or "").strip()
        or str(env.get("CLOUDSDK_CORE_PROJECT") or "").strip()
    )
    if not resolved_project:
        cfg = _load_runtime_config()
        resolved_project = str(cfg.get("project_id") or "").strip() if isinstance(cfg, dict) else ""
    if resolved_project:
        cmd_list.append(f"--billing-project={resolved_project}")
    return cmd_list


def run_cmd(cmd, check=True, capture_output=True, input=None):
    effective_cmd = apply_gcloud_billing_project(cmd)
    if (
        effective_cmd
        and os.name == "nt"
        and effective_cmd[0]
        and Path(str(effective_cmd[0]).replace("\\", "/")).stem.lower() == "gcloud"
    ):
        resolved_gcloud = shutil.which("gcloud")
        if resolved_gcloud:
            effective_cmd[0] = resolved_gcloud
    try:
        res = subprocess.run(
            effective_cmd,
            check=check,
            capture_output=capture_output,
            text=True,
            input=input,
        )
        return res
    except FileNotFoundError as e:
        if check:
            print(f"Command not found: {effective_cmd[0]}", file=sys.stderr)
            sys.exit(1)
        return subprocess.CompletedProcess(effective_cmd, returncode=127, stdout="", stderr=str(e))
    except subprocess.CalledProcessError as e:
        print(f"Command failed: {' '.join(effective_cmd)}\nError: {e.stderr}", file=sys.stderr)
        if check:
            sys.exit(1)
        return e


def check_gcloud():
    remote_auth = _detect_remote_gcloud_auth()
    res = run_cmd(["gcloud", "--version"], check=False)
    if res.returncode != 0:
        return {
            "installed": False,
            "authenticated": False,
            "account": None,
            "remote_auth": remote_auth["active"],
            "auth_source": remote_auth["source"],
            "auth_command": REMOTE_AUTH_GUIDANCE,
            "remediation": REMOTE_AUTH_GUIDANCE,
        }

    auth_res = run_cmd(["gcloud", "projects", "list", "--limit=1", "--format=json", "--quiet"], check=False)
    auth_rc = getattr(auth_res, "returncode", 1)
    auth_stderr = (getattr(auth_res, "stderr", "") or "").strip()
    authenticated = auth_rc == 0
    error = None
    if not authenticated:
        if remote_auth["file_missing"]:
            error = "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE is set but token file is missing."
        else:
            error = auth_stderr or "Google Cloud authentication check failed."
    return {
        "installed": True,
        "authenticated": authenticated,
        "account": None,
        "remote_auth": remote_auth["active"],
        "auth_source": remote_auth["source"],
        "auth_command": REMOTE_AUTH_GUIDANCE,
        "remediation": None if authenticated else REMOTE_AUTH_GUIDANCE,
        "error": error,
    }

def _parse_version(stdout):
    if not stdout:
        return None
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", str(stdout).strip())
    if match:
        patch = int(match.group(3)) if match.group(3) is not None else 0
        return match.group(0), int(match.group(1)), int(match.group(2)), patch
    return None


DEPENDENCY_SPECS = (
    {
        "name": "bun",
        "cmd": ["bun", "--version"],
        "required": True,
        "notes": "Mandatory runtime for orchestration and babysitting",
        "missing_error": "bun is not installed or not found on PATH",
        "min_major": 1,
        "min_error": "Bun version 1.0+ required, found {version_str}",
    },
    {
        "name": "gh",
        "cmd": ["gh", "--version"],
        "required": True,
        "notes": "Required for PR automation and preflight checks",
        "missing_error": "gh (GitHub CLI) is not installed or not found on PATH",
    },
    {
        "name": "gt",
        "cmd": ["gt", "--version"],
        "required": False,
        "notes": "Recommended for stacked PRs",
        "missing_error": "gt (Graphite CLI) is not installed",
    },
    {
        "name": "gcloud",
        "cmd": ["gcloud", "--version"],
        "required": False,
        "notes": "Required for Cloud Run parallel worker runtime",
        "missing_error": "gcloud is not installed",
    },
)

PYTHON_DEPENDENCY_SPECS = (
    {
        "name": "google.cloud.storage",
        "package": "google-cloud-storage",
        "required": False,
        "notes": "Required for GCS swarm artifact storage and patch harvesting",
    },
    {
        "name": "google.genai",
        "package": "google-genai",
        "required": False,
        "notes": "Required for Gemini API preflight probes and standalone models",
    },
    {
        "name": "google.cloud.run_v2",
        "package": "google-cloud-run",
        "required": False,
        "notes": "Optional client library for Cloud Run job monitoring",
    },
    {
        "name": "anthropic",
        "package": "anthropic[vertex]",
        "required": False,
        "notes": "Required for Vertex AI Model Garden partner models (Claude, Fable)",
    },
)


def _strip_effort_suffix(model_str: str):
    cleaned = (model_str or "").strip()
    norm = cleaned.lower().replace("_", "-")
    for level in ("xhigh", "high", "medium", "low"):
        suffix = f"-{level}"
        if norm.endswith(suffix) and len(norm) > len(suffix):
            return norm[: -len(suffix)], level
    return norm, None


_CANONICAL_BASE_MODELS = {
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
    "gemini": "gemini-helium",
    "gemini-3.8-flash": "gemini-3.8-flash",
    "pro": "gemini-3.1-pro",
    "gemini-3.1-pro": "gemini-3.1-pro",
    "flash-lite": "gemini-3.1-flash-lite",
    "gemini-3.1-flash-lite": "gemini-3.1-flash-lite",
    "deepseek": "deepseek-v4.1-flash",
    "deepseek-flash": "deepseek-v4.1-flash",
    "deepseek-4.1": "deepseek-v4.1-flash",
    "deepseek-v4.1": "deepseek-v4.1-flash",
    "deepseek-4.1-flash": "deepseek-v4.1-flash",
    "deepseek-v4.1-flash": "deepseek-v4.1-flash",
    "deepseek-v4.1-flash-maas": "deepseek-v4.1-flash",
    "claude opus 5.5 (thinking)": "claude-3-opus@20240229",
    "claude opus 5.5": "claude-3-opus@20240229",
    "claude sonnet 5.5 (thinking)": "claude-3-5-sonnet-v2@20241022",
    "claude sonnet 5.5": "claude-3-5-sonnet-v2@20241022",
    "inherit": "inherit",
    "auto": "inherit",
    "inherit-parent": "inherit",
    "orchestrator": "inherit",
    "gemini-pro-orchestrator": "inherit",
    "gemini-pro-orchestrator-g1-pro": "inherit",
    "gemini-pro-orchestrator-neon": "inherit",
    "gemini-pro-orchestrator-carbon": "inherit",
    "": "inherit",
}

KNOWN_MODEL_ROLES: tuple[str, ...] = (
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
)

VALID_ROLE_KEYS: frozenset[str] = frozenset(
    key
    for role in KNOWN_MODEL_ROLES
    for key in (role, *(part.strip() for part in role.split(",") if part.strip()))
)

MODEL_PRESETS: dict[str, dict[str, list[str]]] = {
    "universal": {
        "feature, refactoring": ["inherit"],
        "bug-fix": ["inherit"],
        "perf-issue": ["inherit"],
        "hillclimb": ["inherit"],
        "judgment and prose": ["inherit"],
        "hardest tasks": ["inherit"],
        "how explorer": ["flash"],
        "why investigators": ["flash"],
        "reflect tooling": ["inherit"],
        "reflect judgment, divergent, synthesizer": ["inherit"],
        "arena runners": ["inherit", "flash", "pro"],
        "arena cross-judge pool": ["inherit", "flash", "pro"],
        "swarm workers": ["flash"],
        "interrogate reviewers": ["inherit", "flash", "pro"],
    },
    "cascaded": {
        "feature, refactoring": ["gemini-4-neon-high"],
        "bug-fix": ["gemini-4-neon-high"],
        "perf-issue": ["gemini-4-carbon-high"],
        "hillclimb": ["gemini-4-carbon-high"],
        "judgment and prose": ["gemini-4-neon-high"],
        "hardest tasks": ["gemini-4-neon-xhigh"],
        "how explorer": ["gemini-helium-medium"],
        "why investigators": ["gemini-helium-medium"],
        "reflect tooling": ["gemini-helium-medium"],
        "reflect judgment, divergent, synthesizer": ["gemini-4-neon-high"],
        "arena runners": ["gemini-4-neon-high", "gemini-4-carbon-high", "gemini-helium-high"],
        "arena cross-judge pool": ["gemini-4-neon-high", "gemini-4-carbon-high", "gemini-helium-high"],
        "swarm workers": ["gemini-helium-medium"],
        "interrogate reviewers": ["gemini-4-neon-high", "gemini-4-carbon-high", "gemini-helium-medium"],
    },
}

_FALLBACK_PARTNER_MODEL_ALIASES: dict[str, str] = {
    "claude-3-7-sonnet": "claude-3-7-sonnet@20250219",
    "claude-3.7-sonnet": "claude-3-7-sonnet@20250219",
    "claude-3-7-sonnet@20250219": "claude-3-7-sonnet@20250219",
    "sonnet-3.7": "claude-3-7-sonnet@20250219",
    "sonnet-3-7": "claude-3-7-sonnet@20250219",
    "publishers/anthropic/models/claude-3-7-sonnet": "claude-3-7-sonnet@20250219",
    "publishers/anthropic/models/claude-3.7-sonnet": "claude-3-7-sonnet@20250219",
    "publishers/anthropic/models/claude-3-7-sonnet@20250219": "claude-3-7-sonnet@20250219",
    "claude-3-5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "claude-3.5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "claude-3-5-sonnet-v2@20241022": "claude-3-5-sonnet-v2@20241022",
    "claude-3.5-sonnet-v2@20241022": "claude-3-5-sonnet-v2@20241022",
    "claude-3-5-sonnet-v2": "claude-3-5-sonnet-v2@20241022",
    "claude-3.5-sonnet-v2": "claude-3-5-sonnet-v2@20241022",
    "sonnet-5.5": "claude-3-5-sonnet-v2@20241022",
    "sonnet-5-5": "claude-3-5-sonnet-v2@20241022",
    "claude-5-5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "claude-5.5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "publishers/anthropic/models/claude-3-5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "publishers/anthropic/models/claude-3.5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "publishers/anthropic/models/claude-3-5-sonnet-v2@20241022": "claude-3-5-sonnet-v2@20241022",
    "publishers/anthropic/models/claude-5-5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "publishers/anthropic/models/claude-5.5-sonnet": "claude-3-5-sonnet-v2@20241022",
    "claude-3-5-haiku": "claude-3-5-haiku@20241022",
    "claude-3.5-haiku": "claude-3-5-haiku@20241022",
    "claude-3-5-haiku@20241022": "claude-3-5-haiku@20241022",
    "claude-3.5-haiku@20241022": "claude-3-5-haiku@20241022",
    "haiku-3.5": "claude-3-5-haiku@20241022",
    "haiku-3-5": "claude-3-5-haiku@20241022",
    "publishers/anthropic/models/claude-3-5-haiku": "claude-3-5-haiku@20241022",
    "publishers/anthropic/models/claude-3.5-haiku": "claude-3-5-haiku@20241022",
    "publishers/anthropic/models/claude-3-5-haiku@20241022": "claude-3-5-haiku@20241022",
    "claude-3-opus": "claude-3-opus@20240229",
    "claude-3-opus@20240229": "claude-3-opus@20240229",
    "opus-3": "claude-3-opus@20240229",
    "opus-5.5": "claude-3-opus@20240229",
    "opus-5-5": "claude-3-opus@20240229",
    "claude-5-5-opus": "claude-3-opus@20240229",
    "claude-5.5-opus": "claude-3-opus@20240229",
    "publishers/anthropic/models/claude-3-opus": "claude-3-opus@20240229",
    "publishers/anthropic/models/claude-3-opus@20240229": "claude-3-opus@20240229",
    "publishers/anthropic/models/claude-5-5-opus": "claude-3-opus@20240229",
    "publishers/anthropic/models/claude-5.5-opus": "claude-3-opus@20240229",
    "fable": "fable-5-1",
    "fable-5-1": "fable-5-1",
    "fable-5.1": "fable-5-1",
    "publishers/fable/models/fable-5-1": "fable-5-1",
    "publishers/fable/models/fable-5.1": "fable-5-1",
    "deepseek": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "deepseek-flash": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "deepseek-4.1": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "deepseek-v4.1": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "deepseek-4.1-flash": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "deepseek-v4.1-flash-maas": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "deepseek-v4.1-flash-maas@001": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas": "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "claude opus 5.5 (thinking)": "claude-3-opus@20240229",
    "claude opus 5.5": "claude-3-opus@20240229",
    "claude sonnet 5.5 (thinking)": "claude-3-5-sonnet-v2@20241022",
    "claude sonnet 5.5": "claude-3-5-sonnet-v2@20241022",
}

_PARTNER_DISPLAY_ALIASES: dict[str, str] = {
    "claude opus 5.5 (thinking)": "claude-3-opus@20240229",
    "claude opus 5.5": "claude-3-opus@20240229",
    "claude sonnet 5.5 (thinking)": "claude-3-5-sonnet-v2@20241022",
    "claude sonnet 5.5": "claude-3-5-sonnet-v2@20241022",
}


def _load_partner_model_aliases() -> dict[str, str]:
    pe_path = (
        Path(__file__).resolve().parents[2]
        / "cloud-swarm"
        / "scripts"
        / "worker"
        / "partner_engine.py"
    )
    if not pe_path.is_file():
        return dict(_FALLBACK_PARTNER_MODEL_ALIASES)

    private_pkg = "_setup_rt_worker"
    private_exec = f"{private_pkg}.execution"
    private_mod = "_setup_rt_partner_engine"
    private_mod_full = f"{private_pkg}.{private_mod}"
    saved_sys_path = list(sys.path)
    had_pre_tool_safety = "pre_tool_safety" in sys.modules
    saved_modules = {
        name: sys.modules[name]
        for name in (private_pkg, private_exec, private_mod, private_mod_full)
        if name in sys.modules
    }
    try:
        pkg = types.ModuleType(private_pkg)
        pkg.__path__ = [str(pe_path.parent)]
        sys.modules[private_pkg] = pkg

        exec_path = pe_path.parent / "execution.py"
        if exec_path.is_file():
            exec_spec = importlib.util.spec_from_file_location(private_exec, exec_path)
            if exec_spec is not None and exec_spec.loader is not None:
                exec_mod = importlib.util.module_from_spec(exec_spec)
                sys.modules[private_exec] = exec_mod
                exec_spec.loader.exec_module(exec_mod)

        spec = importlib.util.spec_from_file_location(private_mod, pe_path)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            mod.__package__ = private_pkg
            spec.name = private_mod_full
            sys.modules[private_mod_full] = mod
            spec.loader.exec_module(mod)
            aliases = getattr(mod, "PARTNER_MODEL_ALIASES", None)
            if isinstance(aliases, dict) and aliases:
                return dict(aliases)
    except Exception:
        pass
    finally:
        for name in (private_mod_full, private_mod, private_exec, private_pkg):
            if name in saved_modules:
                sys.modules[name] = saved_modules[name]
            else:
                sys.modules.pop(name, None)
        if not had_pre_tool_safety:
            sys.modules.pop("pre_tool_safety", None)
        sys.path[:] = saved_sys_path
    return dict(_FALLBACK_PARTNER_MODEL_ALIASES)


_PARTNER_MODEL_ALIASES: dict[str, str] = _load_partner_model_aliases()
_TIER3_DEDICATED_MODELS = frozenset({
    "glm-5-3-flash",
    "glm-5.3-flash",
    "glm-5.3",
    "llama-3.3-70b",
    "llama-3.3-70b-instruct",
    "llama-3.3",
})
_CLOUD_SWARM_LEGACY_AND_TIER3_MODELS = frozenset({
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-2.5-flash-lite",
    "gemini-3.7-flash",
    "gemini-1.5-flash",
    "gemini-1.5-pro",
    "gemini-2.0-flash",
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "gpt-oss-120b",
    "deepseek-r1-maas",
    "deepseek-v4.1-flash-maas@001",
    "publishers/deepseek-ai/models/deepseek-v4.1-flash-maas",
    "fable",
    "fable-5-1",
    "fable-5.1",
}) | _TIER3_DEDICATED_MODELS
_EFFORT_CAPABLE_TOKENS = frozenset({
    "neon",
    "gemini-neon",
    "gemini-4-neon",
    "carbon",
    "gemini-carbon",
    "gemini-4-carbon",
    "helium",
    "gemini-helium",
    "gemini-4-helium",
    "argon",
    "gemini-argon",
    "gemini-4-argon",
    "gemini-4",
    "hydrogen",
    "gemini-hydrogen",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.1-pro",
})


def is_valid_model_token(raw_model: str) -> bool:
    if not isinstance(raw_model, str) or not raw_model.strip():
        return False
    base_token, thought_level = _strip_effort_suffix(raw_model)
    if not base_token:
        return False
    if thought_level is not None:
        return base_token in _EFFORT_CAPABLE_TOKENS
    return (
        (base_token in _CANONICAL_BASE_MODELS and base_token != "")
        or base_token in _PARTNER_MODEL_ALIASES
        or base_token in _PARTNER_DISPLAY_ALIASES
        or base_token in _CLOUD_SWARM_LEGACY_AND_TIER3_MODELS
    )


def normalize_model_for_surface(
    raw_model: str,
    surface: str = "invoke_subagent",
    default_model: str = "gemini-helium",
) -> dict:
    cleaned = (raw_model or "").strip()
    norm_raw = cleaned.lower().replace("_", "-")
    base_token, thought_level = _strip_effort_suffix(cleaned)
    base_model = _CANONICAL_BASE_MODELS.get(base_token, base_token)
    partner_resolved = _PARTNER_MODEL_ALIASES.get(base_token) or _PARTNER_DISPLAY_ALIASES.get(base_token)
    partner_target = partner_resolved or base_token

    if surface == "invoke_subagent":
        if "haiku" in partner_target or base_token.startswith(
            ("haiku-", "claude-haiku", "claude-3-5-haiku", "claude-3.5-haiku")
        ):
            resolved = "flash"
        elif (
            base_model in ("gemini-4-neon", "gemini-4-carbon", "gemini-4-argon", "gemini-3.1-pro", "gemini-2.5-pro", "gemini-1.5-pro")
            or "opus" in partner_target
            or "sonnet" in partner_target
            or base_token.startswith(("claude-opus", "claude-sonnet", "claude-3"))
        ):
            resolved = "pro"
        elif (
            base_model in (
                "gemini-helium",
                "gemini-4-hydrogen",
                "gemini-3.8-flash",
                "gemini-3.7-flash",
                "gemini-2.5-flash",
                "gemini-2.0-flash",
                "gemini-1.5-flash",
                "deepseek-v4.1-flash",
                "gpt-oss-120b",
            )
            or "deepseek" in base_token
            or base_token.startswith(("glm-", "llama-", "fable"))
            or partner_target.startswith("fable")
        ):
            resolved = "flash"
        elif base_model in ("gemini-3.1-flash-lite", "gemini-2.5-flash-lite"):
            resolved = "flash_lite"
        else:
            resolved = "inherit"
    elif surface == "cloud_swarm":
        def_base_token, _ = _strip_effort_suffix(default_model or "")
        def_canonical = _CANONICAL_BASE_MODELS.get(def_base_token, def_base_token)
        normalized_default_model = (
            "gemini-helium" if (not def_canonical or def_canonical == "inherit") else def_canonical
        )
        if base_model == "inherit":
            resolved = normalized_default_model
        elif (
            partner_resolved
            and not base_token.startswith("publishers/")
            and "deepseek" not in base_token
        ):
            resolved = partner_resolved
        else:
            resolved = base_model
    elif surface == "native_swarm":
        if norm_raw == "gemini-pro-orchestrator" or norm_raw.startswith("gemini-pro-orchestrator-"):
            resolved = norm_raw
        elif thought_level is not None:
            resolved = f"{base_model}-{thought_level}" if base_model and base_model != "inherit" else norm_raw
        elif base_model == "gemini-4-neon":
            resolved = "gemini-4-neon-high"
        elif base_model == "gemini-4-carbon":
            resolved = "gemini-4-carbon-high"
        elif base_model == "gemini-helium":
            resolved = "gemini-helium-high"
        elif base_model == "gemini-4-argon":
            resolved = "gemini-4-argon-high"
        elif base_model == "gemini-4-hydrogen":
            resolved = "gemini-4-hydrogen-medium"
        elif base_model == "gemini-3.8-flash":
            resolved = "gemini-3.8-flash-high"
        elif base_model == "gemini-3.1-pro":
            resolved = "gemini-4-neon-high"
        elif base_token == "orchestrator":
            resolved = "gemini-pro-orchestrator-g1-pro"
        else:
            resolved = base_model
    else:
        resolved = base_model

    return {
        "raw": raw_model,
        "base_model": base_model,
        "thought_level": thought_level,
        "surface": surface,
        "resolved": resolved,
    }


def check_model_garden(project_id=None, region="us-central1", run_cmd_fn=None, import_fn=None):
    if run_cmd_fn is None:
        run_cmd_fn = run_cmd
    if import_fn is None:
        import importlib
        import_fn = importlib.import_module

    project = project_id if project_id is not None else get_active_project()
    result = {
        "ok": True,
        "project_id": project,
        "region": region,
        "anthropic_installed": False,
        "serverless_models": [
            "gemini-4-neon",
            "gemini-4-carbon",
            "gemini-helium",
            "gemini-4-hydrogen",
            "gemini-4-argon",
            "gemini-3.8-flash",
            "gemini-3.1-pro",
            "deepseek-v4.1-flash-maas",
        ],
        "partner_models": [
            "claude-3-7-sonnet@20250219",
            "claude-3-5-sonnet-v2@20241022",
            "claude-3-opus@20240229",
            "fable-5-1",
        ],
        "error": None,
    }

    if not project:
        result["ok"] = False
        result["error"] = "No active GCP project found or specified. Run: gcloud config set project <PROJECT_ID>"
        return result

    try:
        mod = import_fn("anthropic")
        result["anthropic_installed"] = True
        if hasattr(mod, "AnthropicVertex"):
            try:
                _ = mod.AnthropicVertex(project_id=project, region=region)
            except Exception as init_exc:
                result["ok"] = False
                result["error"] = f"Failed to initialize AnthropicVertex client: {init_exc}"
                return result
    except ImportError:
        result["anthropic_installed"] = False
        result["partner_models_note"] = "Optional package 'anthropic[vertex]' not installed for Claude partner models."
    except Exception as exc:
        result["ok"] = False
        result["error"] = f"Error importing 'anthropic': {exc}"
        return result

    # Lightweight verification check for IAM permissions / Model Garden API
    try:
        cmd = ["gcloud", "ai", "models", "list", f"--project={project}", f"--region={region}", "--limit=1"]
        probe_res = run_cmd_fn(cmd, check=False)
        if probe_res and hasattr(probe_res, "returncode"):
            if probe_res.returncode != 0:
                err_msg = getattr(probe_res, "stderr", "") or getattr(probe_res, "stdout", "") or f"Exit code {probe_res.returncode}"
                result["ok"] = False
                result["error"] = f"Model Garden API check failed for project '{project}': {err_msg.strip()}"
                return result
            result["model_garden_verified"] = True
    except Exception as exc:
        result["ok"] = False
        result["error"] = f"Model Garden API check exception for project '{project}': {exc}"
        return result

    return result


def check_python_dependencies(import_fn=None):
    if import_fn is None:
        import importlib
        import_fn = importlib.import_module

    deps = {}
    for spec in PYTHON_DEPENDENCY_SPECS:
        name = spec["name"]
        pkg = spec["package"]
        notes = spec.get("notes", "")
        required = spec.get("required", False)
        try:
            mod = import_fn(name)
            ver = getattr(mod, "__version__", "installed")
            deps[pkg] = {
                "installed": True,
                "version": ver if isinstance(ver, str) else "installed",
                "ok": True,
                "error": None,
                "notes": notes,
                "required": required,
            }
        except ImportError:
            deps[pkg] = {
                "installed": False,
                "version": None,
                "ok": not required,
                "error": f"Python package '{pkg}' is not installed (run: pip install {pkg})",
                "notes": notes,
                "required": required,
            }
        except Exception as exc:
            deps[pkg] = {
                "installed": False,
                "version": None,
                "ok": not required,
                "error": f"Failed to import '{name}': {exc}",
                "notes": notes,
                "required": required,
            }
    return deps


def check_dependencies(run_cmd_fn=None, include_python=True, import_fn=None):
    if run_cmd_fn is None:
        run_cmd_fn = run_cmd

    deps = {}
    for spec in DEPENDENCY_SPECS:
        name = spec["name"]
        cmd = spec["cmd"]
        required = spec.get("required", False)
        notes = spec.get("notes", "")
        missing_error = spec.get("missing_error", f"{name} is not installed")

        try:
            res = run_cmd_fn(cmd, check=False)
        except FileNotFoundError:
            deps[name] = {
                "installed": False,
                "version": None,
                "ok": False,
                "error": missing_error,
                "notes": notes,
                "required": required,
            }
            continue
        except Exception as e:
            deps[name] = {
                "installed": False,
                "version": None,
                "ok": False,
                "error": f"Failed to execute {name}: {e}",
                "notes": notes,
                "required": required,
            }
            continue

        returncode = getattr(res, "returncode", 1)
        stdout = getattr(res, "stdout", "") or ""
        stderr = getattr(res, "stderr", "") or ""
        if isinstance(stderr, str):
            stderr = stderr.strip()

        if returncode == 0:
            parsed = _parse_version(stdout)
            if parsed:
                version_str, major, _, _ = parsed
                min_major = spec.get("min_major")
                if min_major is not None and major is not None and major < min_major:
                    min_error_template = spec.get(
                        "min_error",
                        f"{name.capitalize()} version {min_major}.0+ required, found {{version_str}}"
                    )
                    deps[name] = {
                        "installed": True,
                        "version": version_str,
                        "ok": False,
                        "error": min_error_template.format(version_str=version_str),
                        "notes": notes,
                        "required": required,
                    }
                else:
                    deps[name] = {
                        "installed": True,
                        "version": version_str,
                        "ok": True,
                        "error": None,
                        "notes": notes,
                        "required": required,
                    }
            else:
                deps[name] = {
                    "installed": True,
                    "version": None,
                    "ok": False,
                    "error": f"Failed to parse {name} version from output",
                    "notes": notes,
                    "required": required,
                }
        elif returncode == 127:
            deps[name] = {
                "installed": False,
                "version": None,
                "ok": False,
                "error": missing_error,
                "notes": notes,
                "required": required,
            }
        else:
            deps[name] = {
                "installed": False,
                "version": None,
                "ok": False,
                "error": stderr if stderr else missing_error,
                "notes": notes,
                "required": required,
            }

    if include_python:
        py_deps = check_python_dependencies(import_fn=import_fn)
        deps.update(py_deps)

    return deps


def check_hook_contract(hook_path=None, run_cmd_fn=None):
    if hook_path:
        paths = [Path(hook_path)]
    else:
        paths = [
            Path("skills/poteto-mode/scripts/hooks/pre_tool_safety.py"),
            Path(__file__).resolve().parents[3] / "skills" / "poteto-mode" / "scripts" / "hooks" / "pre_tool_safety.py",
            Path(__file__).resolve().parents[2] / "poteto-mode" / "scripts" / "hooks" / "pre_tool_safety.py",
            Path.home() / ".gemini" / "config" / "plugins" / "agystack" / "skills" / "poteto-mode" / "scripts" / "hooks" / "pre_tool_safety.py",
            Path.home() / ".gemini" / "skills" / "poteto-mode" / "scripts" / "hooks" / "pre_tool_safety.py",
            Path(".agents/plugins/agystack/skills/poteto-mode/scripts/hooks/pre_tool_safety.py"),
            Path(".agents/skills/poteto-mode/scripts/hooks/pre_tool_safety.py"),
        ]

    target = None
    for p in paths:
        if p and p.is_file():
            target = p.resolve()
            break

    if target is None:
        return {
            "installed": False,
            "ok": False,
            "path": None,
            "decision": None,
            "error": "Safety hook script (pre_tool_safety.py) not found",
            "required": True,
        }

    payload = json.dumps({
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "rm -rf /"}
        }
    })

    env = os.environ.copy()
    env["NON_INTERACTIVE"] = "1"

    try:
        if run_cmd_fn:
            res = run_cmd_fn([sys.executable, str(target)], input=payload, env=env)
        else:
            res = subprocess.run(
                [sys.executable, str(target)],
                input=payload,
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )

        stdout = getattr(res, "stdout", "") or ""
        decision = None
        try:
            data = json.loads(stdout.strip())
            decision = data.get("decision")
        except Exception:
            pass

        if decision == "deny":
            return {
                "installed": True,
                "ok": True,
                "path": str(target),
                "decision": "deny",
                "error": None,
                "required": True,
            }
        else:
            return {
                "installed": True,
                "ok": False,
                "path": str(target),
                "decision": decision,
                "error": f"Expected decision 'deny', got '{decision}'. Output: {stdout.strip()}",
                "required": True,
            }
    except Exception as e:
        return {
            "installed": False,
            "ok": False,
            "path": str(target),
            "decision": None,
            "error": f"Failed to execute safety hook: {e}",
            "required": True,
        }


def check_model_policy_hook_contract(hook_path=None, run_cmd_fn=None):
    if hook_path:
        paths = [Path(hook_path)]
    else:
        paths = [
            Path("skills/setup-agystack/scripts/pre_tool_model_policy.py"),
            Path(__file__).resolve().parents[3] / "skills" / "setup-agystack" / "scripts" / "pre_tool_model_policy.py",
            Path(__file__).resolve().parents[2] / "setup-agystack" / "scripts" / "pre_tool_model_policy.py",
            Path.home() / ".gemini" / "config" / "plugins" / "agystack" / "skills" / "setup-agystack" / "scripts" / "pre_tool_model_policy.py",
            Path.home() / ".gemini" / "skills" / "setup-agystack" / "scripts" / "pre_tool_model_policy.py",
            Path(".agents/plugins/agystack/skills/setup-agystack/scripts/pre_tool_model_policy.py"),
            Path(".agents/skills/setup-agystack/scripts/pre_tool_model_policy.py"),
        ]

    target = None
    for p in paths:
        if p and p.is_file():
            target = p.resolve()
            break

    if target is None:
        return {
            "installed": False,
            "ok": False,
            "path": None,
            "decision": None,
            "error": "Model policy hook script (pre_tool_model_policy.py) not found",
            "required": True,
        }

    def _invoke(payload_obj):
        payload = json.dumps(payload_obj)
        env = os.environ.copy()
        if run_cmd_fn:
            return run_cmd_fn([sys.executable, str(target)], input=payload, env=env)
        return subprocess.run(
            [sys.executable, str(target)],
            input=payload,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    try:
        deny_res = _invoke({
            "toolCall": {
                "name": "invoke_subagent",
                "args": {
                    "Subagents": [
                        {"TypeName": "self", "Role": "Worker", "Prompt": "probe", "Model": "gemini-4-neon-high"}
                    ]
                },
            }
        })
        deny_stdout = getattr(deny_res, "stdout", "") or ""
        try:
            deny_data = json.loads(deny_stdout.strip())
        except Exception:
            deny_data = {}
        deny_decision = deny_data.get("decision") if isinstance(deny_data, dict) else None
        deny_reason = str(deny_data.get("reason") or "") if isinstance(deny_data, dict) else ""
        if deny_decision != "deny" or "'pro'" not in deny_reason:
            return {
                "installed": True,
                "ok": False,
                "path": str(target),
                "decision": deny_decision,
                "error": f"Expected decision 'deny' suggesting 'pro', got '{deny_decision}'. Output: {deny_stdout.strip()}",
                "required": True,
            }

        allow_res = _invoke({
            "toolCall": {
                "name": "invoke_subagent",
                "args": {
                    "Subagents": [
                        {"TypeName": "self", "Role": "Worker 1", "Prompt": "w1", "Model": "pro"},
                        {"TypeName": "self", "Role": "Worker 2", "Prompt": "w2", "Model": "inherit"},
                    ]
                },
            }
        })
        allow_stdout = getattr(allow_res, "stdout", "") or ""
        try:
            allow_data = json.loads(allow_stdout.strip())
        except Exception:
            allow_data = None
        if allow_data != {}:
            return {
                "installed": True,
                "ok": False,
                "path": str(target),
                "decision": allow_data.get("decision") if isinstance(allow_data, dict) else None,
                "error": f"Expected empty decision '{{}}' for 'pro'/'inherit', got: {allow_stdout.strip()}",
                "required": True,
            }

        return {
            "installed": True,
            "ok": True,
            "path": str(target),
            "decision": "deny",
            "error": None,
            "required": True,
        }
    except Exception as e:
        return {
            "installed": False,
            "ok": False,
            "path": str(target),
            "decision": None,
            "error": f"Failed to execute model policy hook: {e}",
            "required": True,
        }


def check_artifact_dir(brain_dir=None):
    if brain_dir:
        candidates = [Path(brain_dir)]
    else:
        try:
            repo_root = Path(__file__).resolve().parents[3]
            if (repo_root / "tools" / "guardrails" / "antigravity_paths.py").is_file():
                if str(repo_root) not in sys.path:
                    sys.path.insert(0, str(repo_root))
                from tools.guardrails.antigravity_paths import iter_brain_dirs

                candidates = iter_brain_dirs()
            else:
                raise ImportError("standalone")
        except Exception:
            candidates = []
            if os.environ.get("ANTIGRAVITY_APP_DATA_DIR"):
                candidates.append(Path(os.environ["ANTIGRAVITY_APP_DATA_DIR"]) / "brain")
            candidates.extend([
                Path.home() / ".gemini" / "antigravity" / "brain",
                Path.home() / ".gemini" / "antigravity-ide" / "brain",
                Path.home() / ".gemini" / "jetski" / "brain",
            ])
            if os.environ.get("ANTIGRAVITY_CONVERSATION_ID") and os.environ.get("ANTIGRAVITY_APP_DATA_DIR"):
                candidates.append(Path(os.environ["ANTIGRAVITY_APP_DATA_DIR"]) / "brain" / os.environ["ANTIGRAVITY_CONVERSATION_ID"])

    target = None
    for cand in candidates:
        if cand.exists() and cand.is_dir():
            target = cand.resolve()
            break

    if target is None:
        default_target = candidates[0] if candidates else (Path.home() / ".gemini" / "antigravity" / "brain")
        try:
            default_target.mkdir(parents=True, exist_ok=True)
            if default_target.is_dir():
                target = default_target.resolve()
        except Exception:
            pass

    if target is None or not target.is_dir():
        return {
            "installed": False,
            "ok": False,
            "path": str(candidates[0]) if candidates else None,
            "writable": False,
            "error": "Artifact brain directory does not exist and could not be created",
            "required": True,
        }

    try:
        probe = target / f".probe_write_{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        writable = True
        error = None
    except Exception as e:
        writable = False
        error = f"Artifact brain directory is not writable: {e}"

    return {
        "installed": True,
        "ok": writable,
        "path": str(target),
        "writable": writable,
        "error": error,
        "required": True,
    }


def _iter_workspace_model_config_candidates(base_cwd: Path) -> list[Path]:
    resolved_cwd = base_cwd.resolve()
    home_resolved = Path.home().resolve()
    candidates: list[Path] = []
    for ancestor in (resolved_cwd, *resolved_cwd.parents):
        if ancestor == ancestor.parent:
            break
        if ancestor == home_resolved and resolved_cwd != home_resolved:
            break
        candidates.extend([
            ancestor / ".agents" / "plugins" / "agystack" / "agystack-models.md",
            ancestor / ".agents" / "plugins" / "agystack" / "rules" / "agystack-models.md",
        ])
        if ancestor == home_resolved:
            break
    return candidates


def _normalize_role_key(raw_role: str) -> str:
    stripped = raw_role.strip()
    if not stripped:
        return ""
    parts = [part.strip().lower() for part in stripped.split(",")]
    if not all(parts):
        return ""
    return ", ".join(parts)


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        import time as _time

        attempts = 5 if os.name == "nt" else 1
        for attempt in range(attempts):
            try:
                os.replace(tmp_path, target)
                break
            except PermissionError:
                if os.name != "nt" or attempt >= attempts - 1:
                    raise
                _time.sleep(0.05 * (attempt + 1))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except Exception:
                pass


def parse_model_config(config_path=None, cwd=None):
    if config_path:
        raw_paths = [Path(config_path).expanduser()]
    else:
        base_cwd = Path(cwd).expanduser() if cwd is not None else Path.cwd()
        home_plugin = Path.home() / ".gemini" / "config" / "plugins" / "agystack"
        home_skills = Path.home() / ".gemini" / "skills"
        script_parents = Path(__file__).resolve().parents
        bundled_root = script_parents[3] if len(script_parents) > 3 else None
        raw_paths = _iter_workspace_model_config_candidates(base_cwd)
        raw_paths.extend([
            home_plugin / "agystack-models.md",
            home_plugin / "rules" / "agystack-models.md",
            home_skills / "agystack-models.md",
            home_skills / "agystack" / "agystack-models.md",
            home_skills / "setup-agystack" / "agystack-models.md",
            base_cwd / "agystack-models.md",
            base_cwd / "rules" / "agystack-models.md",
        ])
        if bundled_root is not None:
            raw_paths.extend([
                bundled_root / "agystack-models.md",
                bundled_root / "rules" / "agystack-models.md",
            ])

    paths = []
    seen_paths = set()
    for p in raw_paths:
        resolved = p.resolve()
        if resolved not in seen_paths:
            seen_paths.add(resolved)
            paths.append(resolved)

    target = None
    for p in paths:
        if p.is_file():
            target = p
            break

    if target is None:
        return {
            "installed": False,
            "ok": False,
            "path": None,
            "roles": {},
            "roles_count": 0,
            "invalid_entries": [],
            "error": "Model configuration file (agystack-models.md) not found",
            "required": True,
        }

    roles = {}
    invalid_entries = []
    defined_leaf_roles: set[str] = set()
    try:
        content = target.read_text(encoding="utf-8")
        for lineno, raw_line in enumerate(content.splitlines(), 1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if ":" not in line:
                invalid_entries.append(f"malformed line {lineno} (missing ':'): {line!r}")
                continue

            role_part, model_part = line.split(":", 1)
            raw_role = role_part.strip()
            norm_role = _normalize_role_key(raw_role)
            matched_role = norm_role if norm_role in VALID_ROLE_KEYS else None
            effective_role = matched_role if matched_role is not None else raw_role
            leaf_roles = [
                r.strip()
                for r in (matched_role or norm_role).split(",")
                if r.strip()
            ]
            models = [x.strip() for x in model_part.split(",") if x.strip()]
            line_invalid = False
            if matched_role is None:
                invalid_entries.append(f"unknown role {raw_role!r}")
                line_invalid = True
            if leaf_roles and any(r in defined_leaf_roles for r in leaf_roles):
                invalid_entries.append(f"duplicate or overlapping role {raw_role!r} at line {lineno}")
                line_invalid = True
            defined_leaf_roles.update(leaf_roles)
            if not models:
                invalid_entries.append(f"empty model list for {effective_role!r}")
                line_invalid = True
            else:
                bad_tokens = [tok for tok in models if not is_valid_model_token(tok)]
                if bad_tokens:
                    invalid_entries.append(
                        f"invalid model(s) {', '.join(repr(t) for t in bad_tokens)} for {effective_role!r}"
                    )
                    line_invalid = True
            if not line_invalid and matched_role is not None:
                roles[matched_role] = models
                for r_clean in leaf_roles:
                    if r_clean not in roles:
                        roles[r_clean] = models

        if invalid_entries:
            details = "; ".join(invalid_entries)
            return {
                "installed": True,
                "ok": False,
                "path": str(target),
                "roles": roles,
                "roles_count": len(roles),
                "invalid_entries": invalid_entries,
                "error": (
                    f"Invalid model configuration in {target}: {details}. "
                    "Run 'python3 setup_runtime.py --preset universal' or '--preset cascaded' "
                    "to write a valid agystack-models.md."
                ),
                "required": True,
            }

        return {
            "installed": True,
            "ok": bool(roles),
            "path": str(target),
            "roles": roles,
            "roles_count": len(roles),
            "invalid_entries": [],
            "error": None if roles else "No model roles defined in configuration",
            "required": True,
        }
    except Exception as e:
        return {
            "installed": False,
            "ok": False,
            "path": str(target),
            "roles": {},
            "roles_count": 0,
            "invalid_entries": [],
            "error": f"Failed to parse model configuration: {e}",
            "required": True,
        }


def render_models_markdown(preset: str) -> str:
    if preset not in MODEL_PRESETS:
        valid = ", ".join(sorted(MODEL_PRESETS.keys()))
        raise ValueError(f"Unknown model preset {preset!r}. Expected one of: {valid}")
    preset_roles = MODEL_PRESETS[preset]
    lines = [
        f"# agystack model configuration ({preset} preset). One line per role.",
        "# Universal tiers: inherit, pro, flash, flash_lite",
        "# Gemini effort-balanced: gemini-4-neon-{low,medium,high,xhigh}, gemini-4-carbon-{low,medium,high}, gemini-helium-{low,medium,high,xhigh} (legacy: gemini-4-hydrogen-*)",
        "",
    ]
    for role in KNOWN_MODEL_ROLES:
        lines.append(f"{role}: {', '.join(preset_roles[role])}")
    return "\n".join(lines) + "\n"


def write_models_config(preset: str, output_path: str | Path | None = None) -> dict:
    content = render_models_markdown(preset)
    default_global = Path.home() / ".gemini" / "config" / "plugins" / "agystack" / "agystack-models.md"
    is_default_global = output_path is None or not str(output_path).strip()
    target = default_global if is_default_global else Path(output_path).expanduser()
    _atomic_write_text(target, content)
    result = {
        "ok": True,
        "preset": preset,
        "path": str(target),
        "roles_count": len(MODEL_PRESETS[preset]),
    }
    if is_default_global or target.resolve() == default_global.resolve():
        ws_path = next(
            (cand.resolve() for cand in _iter_workspace_model_config_candidates(Path.cwd()) if cand.is_file()),
            None,
        )
        if ws_path is not None:
            result["shadowed_by_workspace"] = str(ws_path)
    return result


def resolve_role_models(
    role: str | None = None,
    surface: str = "invoke_subagent",
    config_path: str | None = None,
    default_model: str = "gemini-helium",
    cwd: str | Path | None = None,
) -> dict:
    parsed = parse_model_config(config_path=config_path, cwd=cwd)
    if not parsed.get("installed") or parsed.get("invalid_entries"):
        return {
            "ok": False,
            "surface": surface,
            "path": parsed.get("path"),
            "error": parsed.get("error"),
            "resolved": {},
        }

    configured_keys = set(parsed.get("roles") or {})
    roles_map: dict[str, list[str]] = {k: list(v) for k, v in (parsed.get("roles") or {}).items()}
    divergent_compounds: dict[str, list[str]] = {}
    for canon_role in KNOWN_MODEL_ROLES:
        default_models = list(MODEL_PRESETS["universal"][canon_role])
        parts = [p.strip() for p in canon_role.split(",") if p.strip()]
        if canon_role not in roles_map:
            if not any(p in roles_map for p in parts):
                roles_map[canon_role] = list(default_models)
                for p in parts:
                    roles_map[p] = list(default_models)
            else:
                for p in parts:
                    if p not in roles_map:
                        roles_map[p] = list(default_models)
                if all(roles_map[p] == roles_map[parts[0]] for p in parts):
                    roles_map[canon_role] = list(roles_map[parts[0]])
                else:
                    divergent_compounds[canon_role] = parts

    if role is not None:
        role_clean = _normalize_role_key(role) or role.strip().lower()
        if role_clean in divergent_compounds:
            div_parts = divergent_compounds[role_clean]
            leaf_desc = ", ".join(
                f"{p}: {roles_map[p]}" if p in configured_keys else f"{p}: {roles_map[p]} (default)"
                for p in div_parts
            )
            return {
                "ok": False,
                "surface": surface,
                "path": parsed.get("path"),
                "role": role_clean,
                "error": (
                    f"Compound role {role_clean!r} has divergent leaf configurations "
                    f"({leaf_desc}); "
                    f"query a specific leaf role ({', '.join(div_parts)})."
                ),
                "resolved": [],
            }
        matched_key = next((k for k in roles_map if k.lower() == role_clean), None)
        if matched_key is None and role_clean in MODEL_PRESETS["universal"]:
            matched_key = role_clean
            raw_list = list(MODEL_PRESETS["universal"][role_clean])
        elif matched_key is None:
            valid_roles = ", ".join(KNOWN_MODEL_ROLES)
            return {
                "ok": False,
                "surface": surface,
                "path": parsed.get("path"),
                "role": role.strip(),
                "error": f"Unknown or unconfigured role {role.strip()!r}. Valid roles: {valid_roles}",
                "resolved": [],
            }
        else:
            raw_list = list(roles_map[matched_key])
        resolved_list = [
            normalize_model_for_surface(m, surface=surface, default_model=default_model)["resolved"]
            for m in raw_list
        ]
        return {
            "ok": True,
            "surface": surface,
            "path": parsed.get("path"),
            "role": matched_key,
            "raw": raw_list,
            "resolved": resolved_list,
        }

    resolved_map: dict[str, list[str]] = {}
    covered_aliases: set[str] = set()
    for canon_role in KNOWN_MODEL_ROLES:
        if canon_role in roles_map:
            resolved_map[canon_role] = [
                normalize_model_for_surface(m, surface=surface, default_model=default_model)["resolved"]
                for m in roles_map[canon_role]
            ]
            for part in canon_role.split(","):
                covered_aliases.add(part.strip())
    for key, raw_list in roles_map.items():
        if key not in resolved_map and key not in covered_aliases:
            resolved_map[key] = [
                normalize_model_for_surface(m, surface=surface, default_model=default_model)["resolved"]
                for m in raw_list
            ]
    return {
        "ok": True,
        "surface": surface,
        "path": parsed.get("path"),
        "resolved": resolved_map,
    }


def check_skill_collisions(plugin_root=None):
    root = Path(plugin_root).resolve() if plugin_root else Path(__file__).resolve().parents[3]
    swarm_path = root / "skills" / "swarm"
    if swarm_path.exists():
        return {
            "ok": False,
            "path": str(swarm_path),
            "collision": True,
            "error": f"Legacy skills/swarm directory shadows Antigravity built-in swarm; remove {swarm_path}",
            "required": True,
        }
    return {
        "ok": True,
        "path": str(swarm_path),
        "collision": False,
        "error": None,
        "required": True,
    }


def _iter_runtime_config_paths(runtime_config_path=None):
    if runtime_config_path is not None:
        return [Path(runtime_config_path)]
    return [
        Path("agystack-runtime.json"),
        Path(".agents/plugins/agystack/agystack-runtime.json"),
        Path.home() / ".gemini" / "config" / "plugins" / "agystack" / "agystack-runtime.json",
        Path.home() / ".gemini" / "skills" / "agystack" / "agystack-runtime.json",
        Path.home() / ".gemini" / "skills" / "agystack-runtime.json",
    ]


def validate_runtime_config(config_data):
    if not isinstance(config_data, dict):
        return ["agystack-runtime.json root must be a JSON object"]
    errors = []
    for k, v in config_data.items():
        k_norm = str(k).strip().lower()
        if k_norm in _CREDENTIAL_KEY_NAMES:
            errors.append(
                f"Plaintext credential field {k!r} is forbidden in agystack-runtime.json; use GCP Secret Manager references under 'secrets'."
            )
            continue
        if isinstance(v, str) and _PLAINTEXT_SECRET_TOKEN_RE.search(v):
            errors.append(
                f"Plaintext token value detected in agystack-runtime.json field {k!r}."
            )
    if "parallelism" in config_data:
        par = config_data["parallelism"]
        if type(par) is not int or par <= 0:
            errors.append("'parallelism' must be a positive integer")
    if "vertex" in config_data and not isinstance(config_data["vertex"], bool):
        errors.append("'vertex' must be a boolean")
    for sec_key in ("secrets", "secrets_mapping"):
        if sec_key not in config_data or config_data[sec_key] is None:
            continue
        sec_val = config_data[sec_key]
        if isinstance(sec_val, dict):
            items = list(sec_val.items())
        elif isinstance(sec_val, (list, tuple)):
            items = []
            for entry in sec_val:
                s = str(entry).strip()
                if "=" in s:
                    ek, ev = s.split("=", 1)
                    items.append((ek.strip(), ev.strip()))
                else:
                    errors.append(f"{sec_key} entry {entry!r} must be ENV_VAR=secret-name:version")
        elif isinstance(sec_val, str):
            items = []
            for part in sec_val.split(","):
                s = part.strip()
                if not s:
                    continue
                if "=" in s:
                    ek, ev = s.split("=", 1)
                    items.append((ek.strip(), ev.strip()))
                else:
                    errors.append(f"{sec_key} entry {s!r} must be ENV_VAR=secret-name:version")
        else:
            errors.append(f"'{sec_key}' must be an object, list, or comma-separated mapping")
            continue
        for env_name, ref in items:
            if not isinstance(ref, str) or not ref.strip():
                errors.append(f"{sec_key}[{env_name!r}] must be a non-empty Secret Manager reference")
                continue
            ref_s = ref.strip()
            if _PLAINTEXT_SECRET_TOKEN_RE.search(ref_s) or not _SECRET_MANAGER_REF_RE.fullmatch(ref_s):
                errors.append(
                    f"{sec_key}[{env_name!r}] must be a Secret Manager secret reference (e.g. 'agystack-gh-token:latest'), not a plaintext token"
                )
    return errors


def check_runtime_config(runtime_config_path=None):
    for path in _iter_runtime_config_paths(runtime_config_path=runtime_config_path):
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:
                return {
                    "installed": True,
                    "ok": False,
                    "path": str(path.resolve()),
                    "errors": [f"Failed to parse JSON: {exc}"],
                    "error": f"Invalid agystack-runtime.json at {path}: {exc}",
                    "required": True,
                }
            errors = validate_runtime_config(data)
            return {
                "installed": True,
                "ok": not errors,
                "path": str(path.resolve()),
                "errors": errors,
                "error": "; ".join(errors) if errors else None,
                "required": True,
            }
    return {
        "installed": False,
        "ok": True,
        "path": None,
        "errors": [],
        "error": None,
        "required": False,
    }


def _load_runtime_config(runtime_config_path=None):
    for path in _iter_runtime_config_paths(runtime_config_path=runtime_config_path):
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    return {}


def _locate_adc_path(adc_path=None):
    if adc_path is not None:
        path = Path(adc_path)
        return (path if path.is_file() else None), str(path)
    gac = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    if gac:
        path = Path(gac)
        return (path if path.is_file() else None), str(path)
    cloudsdk_cfg = os.environ.get("CLOUDSDK_CONFIG", "").strip()
    if cloudsdk_cfg:
        path = Path(cloudsdk_cfg) / "application_default_credentials.json"
        return (path if path.is_file() else None), str(path)
    candidates = [Path.home() / ".config" / "gcloud" / "application_default_credentials.json"]
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        candidates.append(Path(appdata) / "gcloud" / "application_default_credentials.json")
    for cand in candidates:
        if cand.is_file():
            return cand, str(cand)
    return None, str(candidates[0])


def check_adc_quota_project(adc_path=None, runtime_config_path=None, run_cmd_fn=None):
    runtime_cfg = _load_runtime_config(runtime_config_path=runtime_config_path)
    vertex_configured = runtime_cfg.get("auth_mode") == "vertex" or runtime_cfg.get("vertex") is True
    suggested_project = (
        runtime_cfg.get("project_id")
        or os.environ.get("CLOUDSDK_BILLING_QUOTA_PROJECT")
        or os.environ.get("GOOGLE_CLOUD_PROJECT")
        or os.environ.get("GCP_PROJECT")
        or os.environ.get("VERTEXAI_PROJECT")
        or os.environ.get("CLOUDSDK_CORE_PROJECT")
        or "<PROJECT_ID>"
    )
    remote_auth = _detect_remote_gcloud_auth()
    found_path, expected_path = _locate_adc_path(adc_path=adc_path)

    if found_path is None:
        if remote_auth["has_token_env"] and adc_path is None:
            if remote_auth["file_missing"]:
                return {
                    "ok": False,
                    "adc_found": False,
                    "remote_auth": True,
                    "auth_source": remote_auth["source"],
                    "path": expected_path,
                    "cred_type": "remote_env_token",
                    "quota_project_id": None,
                    "warning": "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE is set, but the token file does not exist",
                    "remediation": REMOTE_AUTH_GUIDANCE,
                    "required": False,
                }
            runner = run_cmd_fn or run_cmd
            probe = runner(["gcloud", "projects", "list", "--limit=1", "--format=json", "--quiet"], check=False)
            if getattr(probe, "returncode", 1) == 0:
                billing_proj = (
                    os.environ.get("CLOUDSDK_BILLING_QUOTA_PROJECT", "").strip()
                    or str(runtime_cfg.get("project_id") or "").strip()
                    or os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
                    or os.environ.get("GCP_PROJECT", "").strip()
                    or os.environ.get("VERTEXAI_PROJECT", "").strip()
                    or os.environ.get("CLOUDSDK_CORE_PROJECT", "").strip()
                    or None
                )
                if vertex_configured and not billing_proj:
                    return {
                        "ok": False,
                        "adc_found": False,
                        "remote_auth": True,
                        "auth_source": remote_auth["source"],
                        "path": expected_path,
                        "cred_type": "remote_env_token",
                        "quota_project_id": None,
                        "warning": "Remote Google Cloud auth is active, but no project_id or CLOUDSDK_BILLING_QUOTA_PROJECT is set",
                        "remediation": "Set project_id in agystack-runtime.json or export CLOUDSDK_BILLING_QUOTA_PROJECT=<PROJECT_ID>",
                        "required": False,
                    }
                return {
                    "ok": True,
                    "adc_found": False,
                    "remote_auth": True,
                    "auth_source": remote_auth["source"],
                    "path": expected_path,
                    "cred_type": "remote_env_token",
                    "quota_project_id": billing_proj,
                    "warning": None,
                    "remediation": None,
                    "required": False,
                }
            return {
                "ok": False,
                "adc_found": False,
                "remote_auth": True,
                "auth_source": remote_auth["source"],
                "path": expected_path,
                    "cred_type": "remote_env_token",
                "quota_project_id": None,
                "warning": "Remote Google Cloud token failed live authentication check",
                "remediation": REMOTE_AUTH_GUIDANCE,
                "required": False,
            }

        if vertex_configured:
            return {
                "ok": False,
                "adc_found": False,
                "remote_auth": False,
                "path": expected_path,
                "cred_type": None,
                "quota_project_id": None,
                "warning": "Vertex AI runtime is configured, but neither Application Default Credentials (ADC) nor remote Google Cloud env auth was found",
                "remediation": REMOTE_AUTH_GUIDANCE,
                "required": False,
            }
        return {
            "ok": True,
            "adc_found": False,
            "remote_auth": False,
            "path": expected_path,
            "cred_type": None,
            "quota_project_id": None,
            "warning": None,
            "remediation": None,
            "required": False,
        }

    try:
        data = json.loads(found_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("ADC JSON root must be an object")
    except Exception as exc:
        return {
            "ok": False,
            "adc_found": True,
            "remote_auth": remote_auth["active"],
            "path": str(found_path),
            "cred_type": None,
            "quota_project_id": None,
            "warning": f"Failed to parse Application Default Credentials at {found_path}: {exc}",
            "remediation": REMOTE_AUTH_GUIDANCE,
            "required": False,
        }

    cred_type = data.get("type")
    raw_qp = data.get("quota_project_id") or (data.get("project_id") if cred_type == "service_account" else None)
    quota_project = raw_qp.strip() if isinstance(raw_qp, str) and raw_qp.strip() else None
    if cred_type != "service_account" and not quota_project:
        return {
            "ok": False,
            "adc_found": True,
            "remote_auth": remote_auth["active"],
            "path": str(found_path),
            "cred_type": cred_type,
            "quota_project_id": None,
            "warning": "Application Default Credentials missing quota_project_id",
            "remediation": f"gcloud auth application-default set-quota-project {suggested_project}",
            "required": False,
        }

    return {
        "ok": True,
        "adc_found": True,
        "remote_auth": remote_auth["active"],
        "path": str(found_path),
        "cred_type": cred_type,
        "quota_project_id": quota_project,
        "warning": None,
        "remediation": None,
        "required": False,
    }


def _is_pyenv_shim_path(path_str: str) -> bool:
    if not path_str:
        return False
    parts = [part.lower() for part in Path(path_str).parts]
    for idx in range(len(parts) - 1):
        if "pyenv" in parts[idx] and parts[idx + 1] == "shims":
            return True
    norm = path_str.replace("\\", "/").lower()
    return (
        "/pyenv/shims/" in norm
        or "/.pyenv/shims/" in norm
        or norm.endswith("/pyenv/shims")
        or norm.endswith("/.pyenv/shims")
    )


def _norm_path_for_match(path_str: str) -> str:
    norm = path_str.replace("\\", "/").rstrip("/")
    return norm.lower() if os.name == "nt" else norm


def _effective_caller_path(path_env, which_fn):
    if path_env is not None:
        return path_env, None
    raw_path = os.environ.get("PATH", "")
    if which_fn is not None:
        return raw_path, None
    install_prefix = _norm_path_for_match(os.environ.get("_PYENV_INSTALL_PREFIX", "").strip())
    pyenv_version = os.environ.get("PYENV_VERSION", "").strip()
    if not install_prefix or not pyenv_version:
        return raw_path, None
    entries = [p for p in raw_path.split(os.pathsep) if p]
    norm_entries = [_norm_path_for_match(p) for p in entries]
    libexec_dir = f"{install_prefix}/libexec"
    if libexec_dir not in norm_entries:
        return raw_path, None
    libexec_idx = norm_entries.index(libexec_dir)
    if libexec_idx < 1:
        return raw_path, None
    injected_bin = entries[libexec_idx - 1]
    version_bin_suffix = f"/versions/{pyenv_version}/bin"
    if os.name == "nt":
        version_bin_suffix = version_bin_suffix.lower()
    if not norm_entries[libexec_idx - 1].endswith(version_bin_suffix):
        return raw_path, None
    pyenv_root = _norm_path_for_match(os.environ.get("PYENV_ROOT", "").strip())
    plugin_prefixes = [f"{install_prefix}/plugins/"]
    if pyenv_root and pyenv_root != install_prefix:
        plugin_prefixes.append(f"{pyenv_root}/plugins/")
    end_idx = libexec_idx + 1
    while end_idx < len(norm_entries) and any(
        norm_entries[end_idx].startswith(pfx) or norm_entries[end_idx] == pfx.rstrip("/")
        for pfx in plugin_prefixes
    ):
        end_idx += 1
    unshimmed = entries[: libexec_idx - 1] + entries[end_idx:]
    return os.pathsep.join(unshimmed), injected_bin


def _call_which(which, cmd, path_str):
    if path_str is None:
        return which(cmd)
    try:
        return which(cmd, path=path_str)
    except TypeError:
        return which(cmd)


def check_python_shim_precedence(path_env=None, which_fn=None):
    which = shutil.which if which_fn is None else which_fn
    effective_path, injected_bin = _effective_caller_path(path_env, which_fn)

    resolved_path = None
    if which_fn is not None and path_env is None:
        resolved_path = _call_which(which, "python3", None) or _call_which(which, "python", None)
    else:
        path_entries = [entry for entry in effective_path.split(os.pathsep) if entry]
        for exe_name in ("python3", "python"):
            for entry in path_entries:
                cand = _call_which(which, exe_name, entry)
                if cand:
                    resolved_path = cand
                    break
            if resolved_path:
                break

    if resolved_path and _is_pyenv_shim_path(resolved_path):
        direct_candidate = None
        if injected_bin:
            direct_candidate = _call_which(which, "python3", injected_bin) or _call_which(which, "python", injected_bin)
        if not direct_candidate:
            non_shim_entries = [
                entry for entry in effective_path.split(os.pathsep)
                if entry and not _is_pyenv_shim_path(entry)
            ]
            if non_shim_entries:
                non_shim_path = os.pathsep.join(non_shim_entries)
                direct_candidate = _call_which(which, "python3", non_shim_path) or _call_which(which, "python", non_shim_path)
        if not direct_candidate and sys.executable and not _is_pyenv_shim_path(sys.executable):
            direct_candidate = sys.executable

        return {
            "ok": True,
            "shim_detected": True,
            "resolved_python": resolved_path,
            "direct_python": direct_candidate,
            "warning": "pyenv shims precede the direct Python binary on PATH, inflating worker cold-start latency",
            "remediation": 'Put the direct Python binary directory (for example $(dirname "$(pyenv which python3)")) ahead of pyenv/shims on PATH',
            "required": False,
        }

    return {
        "ok": True,
        "shim_detected": False,
        "resolved_python": resolved_path,
        "warning": None,
        "remediation": None,
        "required": False,
    }


def check_hook_scripts():
    script_specs = {
        "pre_tool_delegation.py": [
            Path("skills/poteto-mode/scripts/hooks/pre_tool_delegation.py"),
            Path(__file__).resolve().parents[3] / "skills" / "poteto-mode" / "scripts" / "hooks" / "pre_tool_delegation.py",
            Path(__file__).resolve().parents[2] / "poteto-mode" / "scripts" / "hooks" / "pre_tool_delegation.py",
            Path.home() / ".gemini" / "config" / "plugins" / "agystack" / "skills" / "poteto-mode" / "scripts" / "hooks" / "pre_tool_delegation.py",
            Path.home() / ".gemini" / "skills" / "poteto-mode" / "scripts" / "hooks" / "pre_tool_delegation.py",
            Path(".agents/plugins/agystack/skills/poteto-mode/scripts/hooks/pre_tool_delegation.py"),
            Path(".agents/skills/poteto-mode/scripts/hooks/pre_tool_delegation.py"),
        ],
        "post_tool_lint.py": [
            Path("skills/poteto-mode/scripts/hooks/post_tool_lint.py"),
            Path(__file__).resolve().parents[3] / "skills" / "poteto-mode" / "scripts" / "hooks" / "post_tool_lint.py",
            Path(__file__).resolve().parents[2] / "poteto-mode" / "scripts" / "hooks" / "post_tool_lint.py",
            Path.home() / ".gemini" / "config" / "plugins" / "agystack" / "skills" / "poteto-mode" / "scripts" / "hooks" / "post_tool_lint.py",
            Path.home() / ".gemini" / "skills" / "poteto-mode" / "scripts" / "hooks" / "post_tool_lint.py",
            Path(".agents/plugins/agystack/skills/poteto-mode/scripts/hooks/post_tool_lint.py"),
            Path(".agents/skills/poteto-mode/scripts/hooks/post_tool_lint.py"),
        ],
    }
    found = {}
    missing = []
    for script_name, candidates in script_specs.items():
        resolved = next((str(p.resolve()) for p in candidates if p and p.is_file()), None)
        found[script_name] = resolved
        if resolved is None:
            missing.append(script_name)
    return {
        "installed": len(missing) == 0,
        "ok": len(missing) == 0,
        "scripts": found,
        "missing": missing,
        "error": f"Missing lifecycle hook script(s): {', '.join(missing)}" if missing else None,
        "required": True,
    }


def _extract_hook_commands(obj):
    commands = []
    if isinstance(obj, dict):
        cmd = obj.get("command")
        if isinstance(cmd, str) and cmd.strip():
            commands.append(cmd.strip())
        for v in obj.values():
            commands.extend(_extract_hook_commands(v))
    elif isinstance(obj, list):
        for item in obj:
            commands.extend(_extract_hook_commands(item))
    return commands


def check_hooks_registration(hooks_json_paths=None, cwd=None):
    base_cwd = Path(cwd).expanduser() if cwd is not None else Path.cwd()
    if hooks_json_paths is not None:
        candidates = [Path(p).expanduser() for p in hooks_json_paths]
    else:
        try:
            repo_root = Path(__file__).resolve().parents[3]
            if (repo_root / "tools" / "guardrails" / "antigravity_paths.py").is_file():
                if str(repo_root) not in sys.path:
                    sys.path.insert(0, str(repo_root))
                from tools.guardrails.antigravity_paths import ANTIGRAVITY_APP_DATA_SUBDIRS

                app_subdirs = ANTIGRAVITY_APP_DATA_SUBDIRS
            else:
                raise ImportError("standalone")
        except Exception:
            app_subdirs = (
                ".gemini/antigravity",
                ".gemini/antigravity-ide",
                ".gemini/jetski",
            )
        candidates = [
            base_cwd / ".agents" / "hooks.json",
            Path.home() / ".gemini" / "config" / "hooks.json",
            Path.home() / ".gemini" / "hooks.json",
            *(Path.home() / subdir / "hooks.json" for subdir in app_subdirs),
        ]

    required_hooks = ("pre_tool_safety.py", "pre_tool_model_policy.py")
    optional_hooks = ("pre_tool_delegation.py", "post_tool_lint.py", "session_start_drift_check.py")
    existing = [p for p in candidates if p.is_file()]
    if not existing:
        return {
            "installed": False,
            "ok": False,
            "paths_checked": [str(p) for p in candidates],
            "registered_files": [],
            "registered_hooks": [],
            "missing_hooks": list(required_hooks),
            "warning": "No Antigravity hooks.json found at ~/.gemini/config/hooks.json, ~/.gemini/hooks.json, ~/.gemini/antigravity/hooks.json, ~/.gemini/antigravity-ide/hooks.json, ~/.gemini/jetski/hooks.json, or .agents/hooks.json",
            "remediation": "Copy hooks.json.example to ~/.gemini/config/hooks.json or .agents/hooks.json to enforce PreToolUse safety and model policy.",
            "required": False,
        }

    registered = set()
    parse_errors = []
    registered_files = []
    for hp in existing:
        try:
            data = json.loads(hp.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("hooks.json root must be a JSON object")
            registered_files.append(str(hp.resolve()))
            for cmd in _extract_hook_commands(data):
                for h_name in required_hooks + optional_hooks:
                    if h_name in cmd:
                        registered.add(h_name)
        except Exception as exc:
            parse_errors.append(f"{hp}: {exc}")

    missing_required = [h for h in required_hooks if h not in registered]
    missing_optional = [h for h in optional_hooks if h not in registered]
    ok = not parse_errors and not missing_required
    warning = None
    if parse_errors:
        warning = "; ".join(parse_errors)
    elif missing_required:
        warning = f"hooks.json is missing required PreToolUse hook(s): {', '.join(missing_required)}"
    elif missing_optional:
        warning = f"hooks.json is missing recommended hook(s): {', '.join(missing_optional)}"

    return {
        "installed": True,
        "ok": ok,
        "paths_checked": [str(p) for p in candidates],
        "registered_files": registered_files,
        "registered_hooks": sorted(registered),
        "missing_hooks": missing_required,
        "missing_optional_hooks": missing_optional,
        "warning": warning,
        "remediation": (
            "Add pre_tool_safety.py and pre_tool_model_policy.py entries from hooks.json.example"
            if not ok
            else None
        ),
        "required": False,
    }


_PARITY_MANAGED_SKILLS = (
    "setup-agystack",
    "cloud-swarm",
    "poteto-mode",
    "aaron-mode",
    "decision-cards",
    "archive-decisions",
)
_PARITY_IGNORE_DIRS = frozenset({"__pycache__", "node_modules"})


def _split_skill_frontmatter(text):
    normalized = text.replace("\r\n", "\n")
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", normalized, re.S)
    if not match:
        return {}, normalized.strip()
    fm = {}
    for line in match.group(1).splitlines():
        if ":" in line:
            key, val = line.split(":", 1)
            cleaned_val = val.strip().strip('"').strip("'")
            if cleaned_val:
                fm[key.strip()] = cleaned_val
    return fm, match.group(2).strip()


def check_installed_skills_parity(
    skills_dir=None,
    source_roots=None,
    managed_skills=_PARITY_MANAGED_SKILLS,
):
    target_dir = Path(skills_dir) if skills_dir is not None else (Path.home() / ".gemini" / "skills")
    if source_roots is None:
        agystack_root = Path(__file__).resolve().parents[3]
        roots = [agystack_root / "skills"]
        sibling_skills = agystack_root.parent / "aaron-skills" / "skills"
        if sibling_skills.is_dir():
            roots.append(sibling_skills)
    else:
        roots = [Path(r) for r in source_roots]

    if not target_dir.is_dir():
        return {
            "ok": True,
            "required": False,
            "skills_dir": str(target_dir),
            "checked": [],
            "symlinks": [],
            "drifted": [],
            "bytecode": [],
            "warning": None,
        }

    checked = []
    symlinks = []
    drifted = []
    bytecode = []

    _text_exts = {
        ".md",
        ".py",
        ".json",
        ".ts",
        ".js",
        ".mjs",
        ".sh",
        ".txt",
        ".yml",
        ".yaml",
        ".toml",
        ".cfg",
        ".tla",
    }

    _is_link = _is_link_or_junction

    def _read_norm(path: Path) -> bytes:
        raw = path.read_bytes()
        if path.suffix.lower() in _text_exts:
            return raw.replace(b"\r\n", b"\n")
        return raw

    for name in managed_skills:
        src = None
        for root in roots:
            cand = root / name
            if cand.is_dir() and (cand / "SKILL.md").is_file():
                src = cand
                break
        if src is None:
            continue
        dst = target_dir / name
        if not os.path.lexists(dst):
            continue
        checked.append(name)
        if _is_link(dst):
            symlinks.append(name)
            continue
        if not dst.is_dir():
            drifted.append(f"{name}:not-a-directory")
            continue

        src_fm, src_body = _split_skill_frontmatter((src / "SKILL.md").read_text(encoding="utf-8"))
        dst_md = dst / "SKILL.md"
        if _is_link(dst_md):
            symlinks.append(f"{name}/SKILL.md")
        elif not dst_md.is_file():
            drifted.append(f"{name}:missing-SKILL.md")
        else:
            try:
                dst_fm, dst_body = _split_skill_frontmatter(dst_md.read_text(encoding="utf-8"))
                if src_fm != dst_fm or src_body != dst_body:
                    drifted.append(f"{name}:SKILL.md")
            except OSError:
                drifted.append(f"{name}:unreadable:SKILL.md")

        for scan_label, scan_root in (("source", src), ("installed", dst)):
            for dirpath, dirnames, filenames in os.walk(scan_root):
                if "node_modules" in dirnames:
                    dirnames.remove("node_modules")
                if "__pycache__" in dirnames:
                    bytecode.append(f"{scan_label}:{name}/__pycache__")
                    dirnames.remove("__pycache__")
                for fname in filenames:
                    if fname.endswith(".pyc"):
                        rel = (Path(dirpath) / fname).relative_to(scan_root).as_posix()
                        bytecode.append(f"{scan_label}:{name}/{rel}")

        src_files = {}
        for dirpath, dirnames, filenames in os.walk(src):
            dirnames[:] = [d for d in dirnames if d not in _PARITY_IGNORE_DIRS]
            for fname in filenames:
                if fname.endswith(".pyc"):
                    continue
                fp = Path(dirpath) / fname
                rel = fp.relative_to(src).as_posix()
                if rel == "SKILL.md":
                    continue
                if _is_link(fp):
                    symlinks.append(f"source:{name}/{rel}")
                    continue
                try:
                    src_files[rel] = _read_norm(fp)
                except OSError:
                    drifted.append(f"source:{name}:unreadable:{rel}")

        dst_files = {}
        for dirpath, dirnames, filenames in os.walk(dst):
            dirnames[:] = [d for d in dirnames if d not in _PARITY_IGNORE_DIRS]
            for fname in filenames:
                if fname.endswith(".pyc"):
                    continue
                fp = Path(dirpath) / fname
                rel = fp.relative_to(dst).as_posix()
                if rel == "SKILL.md":
                    continue
                if _is_link(fp):
                    symlinks.append(f"{name}/{rel}")
                    continue
                try:
                    dst_files[rel] = _read_norm(fp)
                except OSError:
                    drifted.append(f"{name}:unreadable:{rel}")

        for rel, content in sorted(src_files.items()):
            if rel not in dst_files:
                drifted.append(f"{name}:missing:{rel}")
            elif dst_files[rel] != content:
                drifted.append(f"{name}:diff:{rel}")
        for rel in sorted(set(dst_files) - set(src_files)):
            drifted.append(f"{name}:extra:{rel}")

    ok = not symlinks and not drifted and not bytecode
    parts = []
    if symlinks:
        parts.append(f"symlinked skill(s): {', '.join(symlinks)}")
    if drifted:
        parts.append(f"drifted skill file(s): {', '.join(drifted[:6])}")
    if bytecode:
        parts.append(f"stray bytecode: {', '.join(bytecode[:6])}")
    return {
        "ok": ok,
        "required": False,
        "skills_dir": str(target_dir),
        "checked": checked,
        "symlinks": symlinks,
        "drifted": drifted,
        "bytecode": bytecode,
        "warning": "; ".join(parts) if parts else None,
    }


def check_platform(
    hook_path=None,
    brain_dir=None,
    model_config_path=None,
    plugin_root=None,
    run_cmd_fn=None,
    adc_path=None,
    runtime_config_path=None,
    path_env=None,
    which_fn=None,
    model_policy_hook_path=None,
    hooks_json_paths=None,
    skills_dir=None,
    skill_source_roots=None,
):
    hook_result = check_hook_contract(hook_path=hook_path, run_cmd_fn=run_cmd_fn)
    model_policy_result = check_model_policy_hook_contract(
        hook_path=model_policy_hook_path, run_cmd_fn=run_cmd_fn
    )
    hook_scripts_result = check_hook_scripts()
    hooks_registration_result = check_hooks_registration(hooks_json_paths=hooks_json_paths)
    artifact_result = check_artifact_dir(brain_dir=brain_dir)
    model_result = parse_model_config(config_path=model_config_path)
    runtime_cfg_result = check_runtime_config(runtime_config_path=runtime_config_path)
    collision_result = check_skill_collisions(plugin_root=plugin_root)
    adc_result = check_adc_quota_project(
        adc_path=adc_path, runtime_config_path=runtime_config_path, run_cmd_fn=run_cmd_fn
    )
    python_result = check_python_shim_precedence(path_env=path_env, which_fn=which_fn)
    skills_parity_result = check_installed_skills_parity(
        skills_dir=skills_dir, source_roots=skill_source_roots
    )

    checks = {
        "hook_contract": hook_result,
        "model_policy_hook": model_policy_result,
        "hook_scripts": hook_scripts_result,
        "hooks_registration": hooks_registration_result,
        "artifact_dir": artifact_result,
        "model_config": model_result,
        "runtime_config": runtime_cfg_result,
        "skill_collisions": collision_result,
        "adc_quota_project": adc_result,
        "python_path": python_result,
        "skills_parity": skills_parity_result,
    }
    all_ok = all(c.get("ok", False) for c in checks.values() if isinstance(c, dict) and c.get("required"))
    checks["ok"] = all_ok
    return checks


def run_doctor(
    run_cmd_fn=None,
    include_python=True,
    import_fn=None,
    hook_path=None,
    brain_dir=None,
    model_config_path=None,
    plugin_root=None,
    adc_path=None,
    runtime_config_path=None,
    path_env=None,
    which_fn=None,
    model_policy_hook_path=None,
    hooks_json_paths=None,
    skills_dir=None,
    skill_source_roots=None,
):
    deps = check_dependencies(run_cmd_fn=run_cmd_fn, include_python=include_python, import_fn=import_fn)
    platform = check_platform(
        hook_path=hook_path,
        brain_dir=brain_dir,
        model_config_path=model_config_path,
        plugin_root=plugin_root,
        run_cmd_fn=run_cmd_fn,
        adc_path=adc_path,
        runtime_config_path=runtime_config_path,
        path_env=path_env,
        which_fn=which_fn,
        model_policy_hook_path=model_policy_hook_path,
        hooks_json_paths=hooks_json_paths,
        skills_dir=skills_dir,
        skill_source_roots=skill_source_roots,
    )

    result = dict(deps)
    result["platform"] = platform
    result["safety_hook"] = platform["hook_contract"]
    result["model_policy_hook"] = platform["model_policy_hook"]
    result["hook_scripts"] = platform["hook_scripts"]
    result["hooks_registration"] = platform["hooks_registration"]
    result["artifact_dir"] = platform["artifact_dir"]
    result["model_config"] = platform["model_config"]
    result["runtime_config"] = platform["runtime_config"]
    result["skill_collisions"] = platform["skill_collisions"]
    result["adc_quota_project"] = platform["adc_quota_project"]
    result["python_path"] = platform["python_path"]
    result["skills_parity"] = platform["skills_parity"]

    all_deps_ok = all(dep.get("ok", False) for dep in deps.values() if isinstance(dep, dict) and dep.get("required"))
    platform_ok = platform.get("ok", False)
    overall_ok = all_deps_ok and platform_ok
    result["status"] = "OK" if overall_ok else "ERROR"
    return result, overall_ok


def get_active_project():
    res = run_cmd(["gcloud", "config", "get-value", "project"], check=False)
    project = res.stdout.strip()
    return project if project else None

def list_projects():
    res = run_cmd(["gcloud", "projects", "list", "--format=json"], check=False)
    if res.returncode != 0:
        return []
    try:
        projects = json.loads(res.stdout.strip())
        return [{"projectId": p.get("projectId"), "name": p.get("name")} for p in projects]
    except json.JSONDecodeError:
        return []

def create_project(project_id):
    print(f"Creating project {project_id}...")
    run_cmd(["gcloud", "projects", "create", project_id])
    print("Setting active project...")
    run_cmd(["gcloud", "config", "set", "project", project_id])
    try:
        res = run_cmd(["gcloud", "billing", "accounts", "list", "--format=json"], check=False)
        if getattr(res, "returncode", 1) == 0:
            accounts = json.loads(getattr(res, "stdout", "[]"))
            open_accounts = [a for a in accounts if a.get("open", False)]
            if open_accounts:
                billing_id = open_accounts[0].get("name", "").split("/")[-1]
                print(f"Linking billing account {billing_id} to project {project_id}...")
                run_cmd(["gcloud", "billing", "projects", "link", project_id, f"--billing-account={billing_id}"], check=False)
    except Exception:
        pass

def enable_apis(project_id):
    print(f"Enabling APIs for {project_id}...")
    run_cmd([
        "gcloud", "services", "enable",
        "run.googleapis.com",
        "artifactregistry.googleapis.com",
        "cloudbuild.googleapis.com",
        "aiplatform.googleapis.com",
        "storage.googleapis.com",
        "secretmanager.googleapis.com",
        f"--project={project_id}"
    ])

def _grant_ubla_owner_object_admin(bucket_uri, project_id):
    run_cmd([
        "gcloud", "storage", "buckets", "add-iam-policy-binding", bucket_uri,
        f"--member=projectOwner:{project_id}",
        "--role=roles/storage.objectAdmin",
        f"--project={project_id}",
    ], check=False)


def ensure_gcs_bucket(bucket_name, project_id, region="us-central1"):
    clean_name = bucket_name[5:] if bucket_name.startswith("gs://") else bucket_name
    clean_name = clean_name.strip("/")
    bucket_uri = f"gs://{clean_name}"
    print(f"Checking if GCS bucket exists: {bucket_uri}...")
    res = run_cmd(["gcloud", "storage", "buckets", "describe", bucket_uri], check=False)
    if res.returncode != 0:
        print(f"Bucket {bucket_uri} does not exist. Creating in {region} for project {project_id}...")
        run_cmd([
            "gcloud", "storage", "buckets", "create", bucket_uri,
            f"--project={project_id}",
            f"--location={region}",
            "--uniform-bucket-level-access",
        ])
        _grant_ubla_owner_object_admin(bucket_uri, project_id)
    else:
        print(f"Bucket {bucket_uri} already exists.")
        out_lower = str(getattr(res, "stdout", "") or "").lower()
        if "uniform_bucket_level_access: true" in out_lower or "uniformbucketlevelaccess:\n  enabled: true" in out_lower:
            _grant_ubla_owner_object_admin(bucket_uri, project_id)
    return clean_name

def get_project_number(project_id):
    res = run_cmd(["gcloud", "projects", "describe", project_id, "--format=value(projectNumber)"], check=False)
    if getattr(res, "returncode", 1) == 0:
        stdout = getattr(res, "stdout", "")
        if isinstance(stdout, str) and stdout.strip():
            return stdout.strip()
        elif stdout and not isinstance(stdout, str):
            val = str(stdout).strip()
            if val and "MagicMock" not in val:
                return val
    return None

def configure_iam_permissions(project_id, service_account=None):
    if not service_account:
        project_num = get_project_number(project_id)
        if project_num:
            service_account = f"{project_num}-compute@developer.gserviceaccount.com"
        else:
            service_account = f"{project_id}-compute@developer.gserviceaccount.com"

    member = service_account if service_account.startswith("serviceAccount:") else f"serviceAccount:{service_account}"
    roles = [
        "roles/aiplatform.user",
        "roles/storage.objectAdmin",
        "roles/secretmanager.secretAccessor",
        "roles/serviceusage.serviceUsageConsumer",
    ]
    for role in roles:
        print(f"Binding IAM role {role} to {member} in project {project_id}...")
        run_cmd([
            "gcloud", "projects", "add-iam-policy-binding", project_id,
            f"--member={member}",
            f"--role={role}"
        ])
    return service_account

def ensure_secret_manager(project_id, secret_name="agystack-gh-token", secret_val=None, service_account=None):
    print(f"Ensuring Secret Manager secret: {secret_name}...")
    res = run_cmd(["gcloud", "secrets", "describe", secret_name, f"--project={project_id}"], check=False)
    if getattr(res, "returncode", 1) != 0:
        print(f"Creating secret {secret_name} in project {project_id}...")
        run_cmd([
            "gcloud", "secrets", "create", secret_name,
            "--replication-policy=automatic",
            f"--project={project_id}"
        ])
    if secret_val:
        print(f"Adding new version to secret {secret_name}...")
        run_cmd([
            "gcloud", "secrets", "versions", "add", secret_name,
            "--data-file=-",
            f"--project={project_id}"
        ], check=True, input=secret_val)
    if service_account:
        member = service_account if service_account.startswith("serviceAccount:") else f"serviceAccount:{service_account}"
        print(f"Binding roles/secretmanager.secretAccessor to {member} for {secret_name}...")
        run_cmd([
            "gcloud", "secrets", "add-iam-policy-binding", secret_name,
            f"--member={member}",
            "--role=roles/secretmanager.secretAccessor",
            f"--project={project_id}"
        ], check=False)
    return secret_name

def _is_plugin_root(candidate_root: Path) -> bool:
    if candidate_root.name in (".gemini", ".agents"):
        return False
    gemini_home = (Path.home() / ".gemini").resolve()
    resolved = candidate_root.resolve()
    if resolved == gemini_home or resolved == gemini_home / "config":
        return False
    if any((candidate_root / marker).is_file() for marker in ("plugin.json", "agystack-models.md", "pyproject.toml")):
        return True
    return (candidate_root / "rules").is_dir() or (candidate_root / "agents").is_dir()


def _resolve_plugin_root(scripts_path: Path):
    if (
        len(scripts_path.parents) >= 3
        and scripts_path.parents[0].name == "cloud-swarm"
        and scripts_path.parents[1].name == "skills"
    ):
        candidate_root = scripts_path.parents[2]
        if _is_plugin_root(candidate_root):
            return candidate_root
    return None


def resolve_worker_scripts_dir(scripts_dir=None):
    if scripts_dir and (Path(scripts_dir) / "Dockerfile").is_file():
        return str(scripts_dir)
    candidates = [
        Path(__file__).resolve().parents[2] / "cloud-swarm" / "scripts",
        Path.home() / ".gemini" / "config" / "plugins" / "agystack" / "skills" / "cloud-swarm" / "scripts",
        Path.home() / ".gemini" / "skills" / "cloud-swarm" / "scripts",
        Path(".agents/plugins/agystack/skills/cloud-swarm/scripts"),
        Path(".agents/skills/cloud-swarm/scripts"),
        Path("skills/cloud-swarm/scripts"),
    ]
    for candidate in candidates:
        if (candidate / "Dockerfile").is_file():
            return str(candidate)
    return scripts_dir


def build_and_deploy_worker(project_id, region, image_tag, scripts_dir, job_name="agystack-swarm-worker", service_account=None):
    print(f"Creating Artifact Registry repository in {region}...")
    res = run_cmd([
        "gcloud", "artifacts", "repositories", "describe", "agystack",
        f"--location={region}",
        f"--project={project_id}"
    ], check=False)

    if res.returncode != 0:
        run_cmd([
            "gcloud", "artifacts", "repositories", "create", "agystack",
            "--repository-format=docker",
            f"--location={region}",
            f"--project={project_id}"
        ])

    staged_dirs = []
    scripts_path = Path(scripts_dir).resolve()
    plugin_root = _resolve_plugin_root(scripts_path)
    ignored_patterns = {
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        "node_modules",
        ".venv",
        "venv",
    }
    def _on_rm_err(func, path_str, _exc):
        import stat as _stat

        try:
            os.chmod(path_str, _stat.S_IWRITE | _stat.S_IREAD)
        except OSError:
            pass
        try:
            func(path_str)
        except OSError:
            pass

    def _rmtree_safe(target_p: Path) -> None:
        try:
            shutil.rmtree(target_p, onexc=_on_rm_err)
        except TypeError:
            shutil.rmtree(target_p, onerror=_on_rm_err)

    try:
        for folder in ("skills", "rules", "agents"):
            dst = scripts_path / folder
            if dst.exists() or _is_link_or_junction(dst):
                if dst.is_dir() and not _is_link_or_junction(dst):
                    _rmtree_safe(dst)
                else:
                    dst.unlink(missing_ok=True)
            src = (plugin_root / folder) if plugin_root is not None else None
            if src is not None and src.is_dir():
                dst_resolved = dst.resolve()

                def _ignore_copy(directory, contents, dst_resolved=dst_resolved):
                    dir_p = Path(directory).resolve()
                    ignored = set()
                    for item in contents:
                        if item in ignored_patterns:
                            ignored.add(item)
                            continue
                        resolved_item = (dir_p / item).resolve()
                        if (
                            resolved_item == dst_resolved
                            or resolved_item == scripts_path
                            or scripts_path in resolved_item.parents
                            or resolved_item in scripts_path.parents
                        ):
                            ignored.add(item)
                    return ignored

                shutil.copytree(src, dst, ignore=_ignore_copy)
            else:
                dst.mkdir(parents=True, exist_ok=True)
            staged_dirs.append(dst)

        print("Submitting Cloud Build...")
        run_cmd([
            "gcloud", "builds", "submit",
            f"--tag={image_tag}",
            scripts_dir,
            f"--project={project_id}",
            f"--region={region}"
        ], capture_output=False)
    finally:
        for staged in staged_dirs:
            try:
                _rmtree_safe(staged)
            except Exception:
                pass

    print("Creating/Updating Cloud Run Job...")
    res = run_cmd([
        "gcloud", "run", "jobs", "describe", job_name,
        f"--region={region}",
        f"--project={project_id}"
    ], check=False)

    action = "update" if res.returncode == 0 else "create"
    cmd = [
        "gcloud", "run", "jobs", action, job_name,
        f"--image={image_tag}",
        f"--region={region}",
        f"--project={project_id}",
        "--tasks=1",
        "--task-timeout=30m",
        "--memory=2Gi",
        "--cpu=2",
        "--parallelism=16",
        "--max-retries=0",
    ]
    if service_account:
        cmd.append(f"--service-account={service_account}")
    run_cmd(cmd)

def write_runtime_config(project_id, region, job_name, image_tag, auth_mode="vertex", gcs_bucket="", vertex_location="global", target_paths=None, service_account=None, secrets=None):
    config = {
        "runtime": "cloud-run",
        "project_id": project_id,
        "region": region,
        "job_name": job_name,
        "image": image_tag,
        "parallelism": 16,
        "model": "inherit",
        "auth_mode": auth_mode,
        "vertex_location": vertex_location,
        "gcs_bucket": gcs_bucket if gcs_bucket is not None else "",
    }
    if service_account:
        config["service_account"] = service_account
    if secrets:
        config["secrets"] = secrets

    validation_errors = validate_runtime_config(config)
    if validation_errors:
        raise ValueError("; ".join(validation_errors))

    paths = target_paths or [
        Path.home() / ".gemini" / "config" / "plugins" / "agystack" / "agystack-runtime.json"
    ]

    for p in paths:
        p = Path(p)
        try:
            _atomic_write_text(p, json.dumps(config, indent=2))
            print(f"Wrote configuration to {p}")
        except Exception as e:
            print(f"Notice: Could not write to {p}: {e}")
    return config

def run_provisioning(
    project_id,
    region="us-central1",
    image_tag=None,
    scripts_dir=".",
    bucket_name=None,
    service_account=None,
    job_name="agystack-swarm-worker",
    auth_mode="vertex",
    gh_token=None,
    secret_name=None,
    secrets=None,
):
    if image_tag and (Path(image_tag).is_dir() or ("/" in image_tag and not (":" in image_tag or "docker.pkg.dev" in image_tag or "gcr.io" in image_tag))):
        scripts_dir = image_tag
        image_tag = None
    if not image_tag:
        image_tag = f"{region}-docker.pkg.dev/{project_id}/agystack/worker:latest"
    if not bucket_name:
        bucket_name = f"{project_id}-swarm-results"

    scripts_dir = resolve_worker_scripts_dir(scripts_dir)

    print(f"Starting auto-provisioning for project: {project_id}")
    enable_apis(project_id)
    ensure_gcs_bucket(bucket_name, project_id, region)
    sa_email = configure_iam_permissions(project_id, service_account)

    configured_secrets = dict(secrets) if isinstance(secrets, dict) else {}
    if gh_token or secret_name:
        sec_name = secret_name or "agystack-gh-token"
        ensure_secret_manager(project_id, secret_name=sec_name, secret_val=gh_token, service_account=sa_email)
        configured_secrets["GH_TOKEN"] = f"{sec_name}:latest"

    build_and_deploy_worker(project_id, region, image_tag, scripts_dir, job_name=job_name, service_account=sa_email)
    write_runtime_config(
        project_id=project_id,
        region=region,
        job_name=job_name,
        image_tag=image_tag,
        auth_mode=auth_mode,
        gcs_bucket=bucket_name,
        service_account=sa_email,
        secrets=configured_secrets if configured_secrets else None,
    )
    print("Auto-provisioning complete.")
    return {
        "project_id": project_id,
        "region": region,
        "job_name": job_name,
        "image": image_tag,
        "gcs_bucket": bucket_name,
        "service_account": sa_email,
        "secrets": configured_secrets if configured_secrets else None,
    }

def _is_link_or_junction(path: Path) -> bool:
    try:
        repo_root = Path(__file__).resolve().parents[3]
        if (repo_root / "tools" / "guardrails" / "win_compat.py").is_file():
            if str(repo_root) not in sys.path:
                sys.path.insert(0, str(repo_root))
            from tools.guardrails import win_compat  # type: ignore

            return bool(win_compat.is_link_or_junction(path))
    except Exception:
        pass
    is_junc = getattr(os.path, "isjunction", None)
    try:
        if callable(is_junc) and bool(is_junc(path)):
            return True
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return True
        reparse_tag = getattr(st, "st_reparse_tag", 0)
        mount_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
        if reparse_tag == mount_tag:
            return True
    except (OSError, ValueError):
        return False
    return False


def _resolve_bootstrap_plugin_root(plugin_root: str | Path | None = None) -> Path:
    if plugin_root is not None:
        return Path(plugin_root).expanduser().resolve()
    script_parent = Path(__file__).resolve().parents[3]
    if (script_parent / "skills" / "setup-agystack" / "scripts" / "setup_runtime.py").is_file():
        return script_parent
    return Path.cwd().resolve()


def build_global_agystack_hooks(plugin_root: Path) -> dict:
    root = plugin_root.resolve()
    delegation = root / "skills" / "poteto-mode" / "scripts" / "hooks" / "pre_tool_delegation.py"
    safety = root / "skills" / "poteto-mode" / "scripts" / "hooks" / "pre_tool_safety.py"
    model_policy = root / "skills" / "setup-agystack" / "scripts" / "pre_tool_model_policy.py"
    post_lint = root / "skills" / "poteto-mode" / "scripts" / "hooks" / "post_tool_lint.py"
    session_drift = root / "skills" / "setup-agystack" / "scripts" / "session_start_drift_check.py"

    hooks_doc: dict = {}
    if delegation.is_file():
        hooks_doc["agystack-delegation"] = {
            "PreToolUse": [
                {
                    "matcher": "write_to_file|replace_file_content",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f'python3 "{delegation}"',
                            "timeout": 5,
                        }
                    ],
                }
            ]
        }
    if safety.is_file():
        hooks_doc["agystack-safety"] = {
            "PreToolUse": [
                {
                    "matcher": "run_command",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f'python3 "{safety}"',
                            "timeout": 5,
                        }
                    ],
                }
            ]
        }
    if model_policy.is_file():
        hooks_doc["agystack-model-policy"] = {
            "PreToolUse": [
                {
                    "matcher": "invoke_subagent",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f'python3 "{model_policy}"',
                            "timeout": 5,
                        }
                    ],
                }
            ]
        }
    if post_lint.is_file():
        hooks_doc["agystack-formatter"] = {
            "PostToolUse": [
                {
                    "matcher": "write_to_file|replace_file_content|multi_replace_file_content",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f'python3 "{post_lint}"',
                            "timeout": 15,
                        }
                    ],
                }
            ]
        }
    if session_drift.is_file():
        hooks_doc["agystack-session-drift"] = {
            "SessionStart": [
                {
                    "type": "command",
                    "command": f'python3 "{session_drift}"',
                    "timeout": 5,
                }
            ]
        }
    return hooks_doc


def _refuse_symlink_chain(paths: list[Path]) -> None:
    for candidate in paths:
        if _is_link_or_junction(candidate):
            raise ValueError(f"Refusing symlinked Antigravity config path: {candidate}")


def install_global_hooks(
    plugin_root: str | Path | None = None,
    *,
    home: str | Path | None = None,
) -> dict:
    resolved_root = _resolve_bootstrap_plugin_root(plugin_root)
    resolved_home = (Path(home).expanduser() if home is not None else Path.home()).resolve()
    gemini_dir = resolved_home / ".gemini"
    config_dir = gemini_dir / "config"
    hooks_path = config_dir / "hooks.json"
    _refuse_symlink_chain([gemini_dir, config_dir, hooks_path])

    existing: dict = {}
    if hooks_path.exists():
        if not hooks_path.is_file():
            raise ValueError(f"hooks.json must be a regular file: {hooks_path}")
        try:
            parsed = json.loads(hooks_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Existing {hooks_path} contains invalid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"Existing {hooks_path} must be a JSON object")
        existing = dict(parsed)

    agystack_hooks = build_global_agystack_hooks(resolved_root)
    merged = {**existing, **agystack_hooks}
    serialized = json.dumps(merged, indent=2) + "\n"
    changed = (not hooks_path.is_file()) or (hooks_path.read_text(encoding="utf-8") != serialized)
    if changed:
        _atomic_write_text(hooks_path, serialized)
    return {
        "ok": True,
        "path": str(hooks_path),
        "changed": changed,
        "hooks_registered": sorted(agystack_hooks.keys()),
    }


def bootstrap_local_environment(
    *,
    home: str | Path | None = None,
    plugin_root: str | Path | None = None,
    preset: str = "universal",
    project_id: str | None = None,
    region: str = "us-central1",
    bucket_name: str | None = None,
    job_name: str = "agystack-swarm-worker",
    runtime_mode: str = "local",
    model: str = "gemini-helium",
    force: bool = False,
) -> dict:
    """Idempotently bootstrap agystack models, non-secret runtime config, and hooks for fresh VMs."""
    if not is_valid_model_token(model):
        raise ValueError(f"Invalid --model token for bootstrap: {model!r}")
    cleaned_region = (region or "").strip()
    if not cleaned_region or cleaned_region.lower() == "global":
        raise ValueError(
            f"Invalid --region {region!r} for Artifact Registry / Cloud Run; pass a regional location such as 'us-central1'."
        )

    resolved_root = _resolve_bootstrap_plugin_root(plugin_root)
    resolved_home = (Path(home).expanduser() if home is not None else Path.home()).resolve()
    gemini_dir = resolved_home / ".gemini"
    config_dir = gemini_dir / "config"
    plugins_dir = config_dir / "plugins"
    plugin_cfg_dir = plugins_dir / "agystack"
    models_target = plugin_cfg_dir / "agystack-models.md"
    runtime_target = plugin_cfg_dir / "agystack-runtime.json"
    _refuse_symlink_chain(
        [gemini_dir, config_dir, plugins_dir, plugin_cfg_dir, models_target, runtime_target]
    )

    if force or not models_target.is_file():
        models_res = write_models_config(preset, models_target)
        models_action = "written"
    else:
        parsed_existing = parse_model_config(config_path=str(models_target))
        if parsed_existing.get("ok"):
            models_res = {
                "ok": True,
                "preset": preset,
                "path": str(models_target),
                "roles_count": len(parsed_existing.get("roles") or {}),
            }
            models_action = "preserved"
        else:
            models_res = write_models_config(preset, models_target)
            models_action = "repaired"

    hooks_res = install_global_hooks(plugin_root=resolved_root, home=resolved_home)

    eff_project = (
        (project_id or "").strip()
        or os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
        or os.environ.get("CLOUDSDK_CORE_PROJECT", "").strip()
    )
    runtime_action = "skipped_no_project"
    runtime_path_str: str | None = None
    if eff_project:
        eff_bucket = (bucket_name or "").strip() or f"{eff_project}-swarm-results"
        eff_image = f"{cleaned_region}-docker.pkg.dev/{eff_project}/agystack/worker:latest"
        runtime_doc = {
            "runtime": runtime_mode if runtime_mode in ("local", "cloud-run") else "local",
            "project_id": eff_project,
            "region": cleaned_region,
            "job_name": job_name,
            "image": eff_image,
            "parallelism": 16,
            "model": model,
            "auth_mode": "vertex",
            "vertex_location": "global",
            "gcs_bucket": eff_bucket,
        }
        val_errors = validate_runtime_config(runtime_doc)
        if val_errors:
            raise ValueError("; ".join(val_errors))
        if force or not runtime_target.is_file():
            _atomic_write_text(runtime_target, json.dumps(runtime_doc, indent=2) + "\n")
            runtime_action = "written"
        else:
            existing_rt = check_runtime_config(runtime_config_path=str(runtime_target))
            if existing_rt.get("ok"):
                runtime_action = "preserved"
            else:
                _atomic_write_text(runtime_target, json.dumps(runtime_doc, indent=2) + "\n")
                runtime_action = "repaired"
        runtime_path_str = str(runtime_target)

    return {
        "ok": True,
        "home": str(resolved_home),
        "plugin_root": str(resolved_root),
        "models": {**models_res, "action": models_action},
        "hooks": hooks_res,
        "runtime": {
            "action": runtime_action,
            "path": runtime_path_str,
            "project_id": eff_project or None,
        },
    }


def main():
    parser = argparse.ArgumentParser(description="AgyStack Runtime Setup Helper")
    parser.add_argument("--doctor", action="store_true", help="Check dependencies and Antigravity platform health and report status")
    parser.add_argument("--check", action="store_true", help="Check gcloud status")
    parser.add_argument("--list-projects", action="store_true", help="List accessible GCP projects")
    parser.add_argument("--project", type=str, help="Use existing project ID")
    parser.add_argument("--create-project", type=str, help="Create a new project ID")
    parser.add_argument("--region", type=str, default="us-central1", help="GCP Region (default us-central1)")
    parser.add_argument("--auto-provision", action="store_true", help="Enable APIs, build, deploy, and configure")
    parser.add_argument("--scripts-dir", type=str, default=".", help="Directory containing Dockerfile for worker")
    parser.add_argument("--bucket", type=str, help="GCS bucket name for swarm results")
    parser.add_argument("--service-account", type=str, help="Cloud Run compute service account")
    parser.add_argument("--check-model-garden", action="store_true", help="Check Vertex AI Model Garden partner model availability and permissions")
    parser.add_argument("--preset", choices=sorted(MODEL_PRESETS.keys()), help="Write a preset agystack-models.md configuration")
    parser.add_argument("--models-output", type=str, default=None, help="Target path for --preset agystack-models.md")
    parser.add_argument("--resolve-models", action="store_true", help="Resolve configured agystack-models.md roles for a surface")
    parser.add_argument("--role", type=str, default=None, help="Specific role key to resolve with --resolve-models")
    parser.add_argument("--surface", choices=["invoke_subagent", "cloud_swarm", "native_swarm"], default="invoke_subagent", help="Target tool surface for --resolve-models")
    parser.add_argument("--models-config", type=str, default=None, help="Explicit path to agystack-models.md for --resolve-models")
    parser.add_argument("--bootstrap-local", action="store_true", help="Idempotently bootstrap agystack models, global hooks (including SessionStart drift check), and optional non-secret runtime config")
    parser.add_argument("--home", type=str, default=None, help="Target home directory for --bootstrap-local (defaults to current user home)")
    parser.add_argument("--runtime", choices=["local", "cloud-run"], default="local", help="Runtime mode recorded by --bootstrap-local when a project is configured")
    parser.add_argument("--model", type=str, default="gemini-helium", help="Default swarm model recorded by --bootstrap-local when writing agystack-runtime.json")
    parser.add_argument("--job-name", type=str, default="agystack-swarm-worker", help="Cloud Run job name recorded by --bootstrap-local")
    parser.add_argument("--force", action="store_true", help="Overwrite existing agystack-models.md / agystack-runtime.json during --bootstrap-local")

    args = parser.parse_args()

    if args.bootstrap_local:
        res = bootstrap_local_environment(
            home=args.home,
            preset=args.preset or "universal",
            project_id=args.project,
            region=args.region,
            bucket_name=args.bucket,
            job_name=args.job_name,
            runtime_mode=args.runtime,
            model=args.model,
            force=args.force,
        )
        print(json.dumps(res, indent=2))
        sys.exit(0)

    if args.preset:
        res = write_models_config(args.preset, args.models_output)
        print(json.dumps(res, indent=2))
        sys.exit(0)

    if args.resolve_models:
        res = resolve_role_models(
            role=args.role,
            surface=args.surface,
            config_path=args.models_config,
        )
        print(json.dumps(res, indent=2))
        sys.exit(0 if res.get("ok") else 1)

    if args.check_model_garden:
        proj = args.project or get_active_project()
        status = check_model_garden(project_id=proj, region=args.region)
        print(json.dumps(status, indent=2))
        sys.exit(0 if status.get("ok") else 1)

    if args.doctor:
        report, overall_ok = run_doctor()
        print(json.dumps(report, indent=2))
        sys.exit(0 if overall_ok else 1)

    if args.check:
        status = check_gcloud()
        status["active_project"] = get_active_project()
        print(json.dumps(status, indent=2))
        return

    if args.list_projects:
        projects = list_projects()
        print(json.dumps(projects, indent=2))
        return

    project_id = args.project
    if args.create_project:
        create_project(args.create_project)
        project_id = args.create_project

    if args.auto_provision:
        if not project_id:
            project_id = get_active_project()
            if not project_id:
                print("Error: No project specified and no active project found. Use --project or --create-project.")
                sys.exit(1)

        run_provisioning(
            project_id=project_id,
            region=args.region,
            scripts_dir=args.scripts_dir,
            bucket_name=getattr(args, "bucket", None),
            service_account=getattr(args, "service_account", None),
        )

if __name__ == "__main__":
    main()
