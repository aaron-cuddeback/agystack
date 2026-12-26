#!/usr/bin/env python3
"""Hermetic GCS Content-Addressable Storage (CAS) action cache for inner-loop turns.

Trust boundary (Decision D6):
  - Strictly for inner-loop edit turns; automatically refuses reads/writes when CI=true,
    GITHUB_ACTIONS=true, AGYSTACK_STRICT_UNCACHED=1, or strict_uncached=True.
  - Keys hash OS, arch, Python version, argv, tool digests, and deterministic input tree SHA-256.
  - Writes use GCS JSON API ifGenerationMatch=0 (atomic write-once; HTTP 412 treated as idempotent hit).
  - Reads verify payload_sha256 before returning cached stdout/stderr/exit code, failing closed on tamper.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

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

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[2] if len(SCRIPT_DIR.parents) > 2 else SCRIPT_DIR
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    from tools.guardrails.win_compat import is_link_or_junction
except ImportError:
    import stat as _stat

    def is_link_or_junction(path: Path) -> bool:
        try:
            st = os.lstat(path)
        except OSError:
            return False
        if _stat.S_ISLNK(st.st_mode):
            return True
        reparse_attr = getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        return bool(getattr(st, "st_file_attributes", 0) & reparse_attr)

CACHE_SCHEMA_VERSION = 1
DEFAULT_CACHE_PREFIX = "cas-action-cache/v1"
EXCLUDED_TREE_DIRS = frozenset({
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "node_modules",
    ".audit-tools",
})


class CacheTrustBoundaryError(RuntimeError):
    """Raised when an operation attempts to use action cache under CI or strict-uncached mode."""


@dataclass(frozen=True)
class ActionKeySpec:
    argv: tuple[str, ...]
    input_tree_sha256: str
    tool_digests: dict[str, str]
    os_name: str
    arch: str
    python_version: str
    env_subset: dict[str, str]

    def digest(self) -> str:
        canonical = json.dumps(
            {
                "schema_version": CACHE_SCHEMA_VERSION,
                "os": self.os_name,
                "arch": self.arch,
                "python_version": self.python_version,
                "argv": list(self.argv),
                "env_subset": {k: self.env_subset[k] for k in sorted(self.env_subset)},
                "tool_digests": {k: self.tool_digests[k] for k in sorted(self.tool_digests)},
                "input_tree_sha256": self.input_tree_sha256,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class CachedActionResult:
    key: str
    returncode: int
    stdout: str
    stderr: str
    duration_s: float
    created_at_utc: str
    payload_sha256: str

    def to_envelope_bytes(self) -> bytes:
        body_payload = json.dumps(
            {
                "key": self.key,
                "returncode": self.returncode,
                "stdout_b64": base64.b64encode(self.stdout.encode("utf-8")).decode("ascii"),
                "stderr_b64": base64.b64encode(self.stderr.encode("utf-8")).decode("ascii"),
                "duration_s": round(self.duration_s, 4),
                "created_at_utc": self.created_at_utc,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        digest = hashlib.sha256(body_payload).hexdigest()
        envelope = {
            "schema_version": CACHE_SCHEMA_VERSION,
            "key": self.key,
            "payload_sha256": digest,
            "payload_b64": base64.b64encode(body_payload).decode("ascii"),
        }
        return json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _is_truthy(raw: Optional[str]) -> bool:
    return bool(raw and raw.strip().lower() in ("1", "true", "yes", "on"))


def enforce_inner_loop_only(
    *,
    strict_uncached: bool = False,
    environ: Optional[Mapping[str, str]] = None,
) -> None:
    env = os.environ if environ is None else environ
    if strict_uncached:
        raise CacheTrustBoundaryError("Action cache disabled by --strict-uncached (Decision D6).")
    for var in ("CI", "GITHUB_ACTIONS", "AGYSTACK_STRICT_UNCACHED"):
        if _is_truthy(env.get(var)):
            raise CacheTrustBoundaryError(
                f"Action cache refused because {var}={env.get(var)!r} (inner-loop only per Decision D6)."
            )


_GCS_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$")


def _assert_no_symlink_components(root: Path, raw_rel: str) -> Path:
    """Reject any symlink or NTFS junction along raw_rel under root BEFORE .resolve()."""
    rel_path = Path(raw_rel)
    if rel_path.is_absolute():
        raise ValueError(f"Input path must be relative to root: {raw_rel!r}")
    cur = root
    for part in rel_path.parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"Input path escapes root: {raw_rel!r}")
        cur = cur / part
        if is_link_or_junction(cur):
            raise ValueError(f"Refusing symlink/junction input path: {raw_rel!r}")
    return cur


def hash_input_tree(root: Path, paths: Sequence[str] = (".",)) -> str:
    """Compute a deterministic SHA-256 over relative POSIX paths and file contents."""
    resolved_root = root.resolve()
    collected: dict[str, bytes] = {}

    for raw_rel in paths:
        checked = _assert_no_symlink_components(resolved_root, raw_rel)
        target = checked.resolve()
        if target != resolved_root and resolved_root not in target.parents:
            raise ValueError(f"Input path escapes root: {raw_rel!r}")
        if is_link_or_junction(checked):
            raise ValueError(f"Refusing symlink/junction input path: {raw_rel!r}")
        if target.is_file():
            rel_posix = target.relative_to(resolved_root).as_posix()
            collected[rel_posix] = hashlib.sha256(target.read_bytes()).digest()
        elif target.is_dir():
            for dirpath, dirnames, filenames in os.walk(target):
                base_dir = Path(dirpath)
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if d not in EXCLUDED_TREE_DIRS and not is_link_or_junction(base_dir / d)
                )
                for fname in sorted(filenames):
                    fp = base_dir / fname
                    if is_link_or_junction(fp):
                        continue
                    rel_posix = fp.relative_to(resolved_root).as_posix()
                    collected[rel_posix] = hashlib.sha256(fp.read_bytes()).digest()

    hasher = hashlib.sha256()
    for rel_posix in sorted(collected):
        hasher.update(rel_posix.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(collected[rel_posix])
        hasher.update(b"\n")
    return hasher.hexdigest()


def build_action_key(
    argv: Sequence[str],
    *,
    root: Path,
    input_paths: Sequence[str] = (".",),
    tool_digests: Optional[Mapping[str, str]] = None,
    env_subset: Optional[Mapping[str, str]] = None,
    os_name: Optional[str] = None,
    arch: Optional[str] = None,
    python_version: Optional[str] = None,
) -> ActionKeySpec:
    tree_sha = hash_input_tree(root, input_paths)
    return ActionKeySpec(
        argv=tuple(str(a) for a in argv),
        input_tree_sha256=tree_sha,
        tool_digests={str(k): str(v) for k, v in (tool_digests or {}).items()},
        os_name=os_name or platform.system().lower(),
        arch=arch or platform.machine().lower(),
        python_version=python_version or f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        env_subset={str(k): str(v) for k, v in (env_subset or {}).items()},
    )


def verify_and_decode_envelope(raw_bytes: bytes, expected_key: str) -> Optional[CachedActionResult]:
    """Verify self-checksumming CAS envelope; return None on any mismatch or corruption."""
    try:
        envelope = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(envelope, dict):
            return None
        if envelope.get("schema_version") != CACHE_SCHEMA_VERSION:
            return None
        if envelope.get("key") != expected_key:
            return None
        claimed_sha = envelope.get("payload_sha256")
        payload_b64 = envelope.get("payload_b64")
        if not isinstance(claimed_sha, str) or not isinstance(payload_b64, str):
            return None
        payload_bytes = base64.b64decode(payload_b64.encode("ascii"), validate=True)
        actual_sha = hashlib.sha256(payload_bytes).hexdigest()
        if actual_sha != claimed_sha:
            return None
        body = json.loads(payload_bytes.decode("utf-8"))
        if not isinstance(body, dict) or body.get("key") != expected_key:
            return None
        raw_rc = body["returncode"]
        if isinstance(raw_rc, bool) or not isinstance(raw_rc, int):
            return None
        return CachedActionResult(
            key=expected_key,
            returncode=raw_rc,
            stdout=base64.b64decode(body["stdout_b64"].encode("ascii"), validate=True).decode("utf-8"),
            stderr=base64.b64decode(body["stderr_b64"].encode("ascii"), validate=True).decode("utf-8"),
            duration_s=float(body.get("duration_s", 0.0)),
            created_at_utc=str(body.get("created_at_utc", "")),
            payload_sha256=actual_sha,
        )
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return None


def resolve_gcp_access_token(
    environ: Optional[Mapping[str, str]] = None,
    urlopen_fn: Optional[Callable[..., Any]] = None,
) -> str:
    env = os.environ if environ is None else environ
    token_file = (env.get("CLOUDSDK_AUTH_ACCESS_TOKEN_FILE") or "").strip()
    if token_file:
        tf = Path(token_file)
        if tf.is_file():
            tok = tf.read_text(encoding="utf-8").strip()
            if tok:
                return tok
    for env_key in (
        "GCS_OAUTH_TOKEN",
        "GOOGLE_OAUTH_ACCESS_TOKEN",
        "CLOUDSDK_AUTH_ACCESS_TOKEN",
    ):
        direct = (env.get(env_key) or "").strip()
        if direct:
            return direct

    check_metadata = (env.get("CLOUDSDK_CORE_CHECK_GCE_METADATA") or "").strip().lower() not in (
        "false",
        "0",
        "no",
    )
    if check_metadata:
        opener = urlopen_fn or _urlopen_no_redirect
        try:
            req = urllib.request.Request(
                "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
                headers={"Metadata-Flavor": "Google"},
            )
            with opener(req, timeout=1.5) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read(65536).decode("utf-8"))
                    tok = str(payload.get("access_token") or "").strip()
                    if tok:
                        return tok
        except Exception:
            pass

    if urlopen_fn is None and (
        check_metadata or (env.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
    ):
        try:
            import google.auth
            import google.auth.transport.requests

            credentials, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/devstorage.read_write"]
            )
            credentials.refresh(google.auth.transport.requests.Request())
            tok = str(credentials.token or "").strip()
            if tok:
                return tok
        except Exception:
            pass

    if urlopen_fn is None:
        gcloud_bin = shutil.which("gcloud")
        if gcloud_bin is not None:
            try:
                proc = subprocess.run(
                    [gcloud_bin, "auth", "print-access-token"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=15,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass

    raise RuntimeError("Unable to acquire GCP access token for GCS CAS action cache.")


class GCSActionCache:
    """Write-once (ifGenerationMatch=0) GCS CAS action cache client."""

    def __init__(
        self,
        bucket: str,
        *,
        project_id: Optional[str] = None,
        prefix: str = DEFAULT_CACHE_PREFIX,
        token_fn: Optional[Callable[[], str]] = None,
        urlopen_fn: Optional[Callable[..., Any]] = None,
        timeout_s: float = 15.0,
    ) -> None:
        self.bucket = bucket.removeprefix("gs://").strip("/")
        if _GCS_BUCKET_RE.fullmatch(self.bucket) is None or ".." in self.bucket:
            raise ValueError(f"Invalid GCS bucket name: {bucket!r}")
        self.project_id = (
            project_id
            or os.environ.get("CLOUDSDK_BILLING_QUOTA_PROJECT")
            or os.environ.get("GCP_PROJECT")
            or os.environ.get("GOOGLE_CLOUD_PROJECT")
            or ""
        ).strip()
        self.prefix = prefix.strip("/")
        self._token_fn = token_fn or resolve_gcp_access_token
        self._urlopen = urlopen_fn or _urlopen_no_redirect
        self.timeout_s = timeout_s

    def object_name(self, key: str) -> str:
        return f"{self.prefix}/{key}.json" if self.prefix else f"{key}.json"

    def _headers(
        self,
        *,
        content_type: Optional[str] = None,
        environ: Optional[Mapping[str, str]] = None,
    ) -> dict[str, str]:
        token = (
            resolve_gcp_access_token(environ=environ)
            if self._token_fn is resolve_gcp_access_token
            else self._token_fn()
        )
        headers = {"Authorization": f"Bearer {token}"}
        if self.project_id:
            headers["X-Goog-User-Project"] = self.project_id
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def get(
        self,
        key: str,
        *,
        strict_uncached: bool = False,
        environ: Optional[Mapping[str, str]] = None,
    ) -> Optional[CachedActionResult]:
        enforce_inner_loop_only(strict_uncached=strict_uncached, environ=environ)
        obj = urllib.parse.quote(self.object_name(key), safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{self.bucket}/o/{obj}?alt=media"
        req = urllib.request.Request(
            url,
            headers=self._headers(environ=environ),
            method="GET",
        )
        try:
            with self._urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        return verify_and_decode_envelope(raw, expected_key=key)

    def put(
        self,
        result: CachedActionResult,
        *,
        strict_uncached: bool = False,
        environ: Optional[Mapping[str, str]] = None,
    ) -> str:
        """Write-once CAS put via ifGenerationMatch=0. Returns 'created' or 'exists'."""
        enforce_inner_loop_only(strict_uncached=strict_uncached, environ=environ)
        obj = urllib.parse.quote(self.object_name(result.key), safe="")
        url = (
            f"https://storage.googleapis.com/upload/storage/v1/b/{self.bucket}/o"
            f"?uploadType=media&name={obj}&ifGenerationMatch=0"
        )
        payload = result.to_envelope_bytes()
        req = urllib.request.Request(
            url,
            data=payload,
            headers=self._headers(content_type="application/json", environ=environ),
            method="POST",
        )
        try:
            with self._urlopen(req, timeout=self.timeout_s) as resp:
                resp.read()
            return "created"
        except urllib.error.HTTPError as exc:
            if exc.code == 412:
                return "exists"
            raise

    def delete(
        self,
        key: str,
        *,
        strict_uncached: bool = False,
        environ: Optional[Mapping[str, str]] = None,
    ) -> bool:
        enforce_inner_loop_only(strict_uncached=strict_uncached, environ=environ)
        obj = urllib.parse.quote(self.object_name(key), safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{self.bucket}/o/{obj}"
        req = urllib.request.Request(
            url,
            headers=self._headers(environ=environ),
            method="DELETE",
        )
        try:
            with self._urlopen(req, timeout=self.timeout_s) as resp:
                resp.read()
            return True
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False
            raise


def make_result(
    key: str,
    returncode: int,
    stdout: str,
    stderr: str,
    duration_s: float,
) -> CachedActionResult:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    prelim = CachedActionResult(
        key=key,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        duration_s=duration_s,
        created_at_utc=ts,
        payload_sha256="",
    )
    verified = verify_and_decode_envelope(prelim.to_envelope_bytes(), expected_key=key)
    assert verified is not None
    return verified


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Hermetic inner-loop GCS CAS action cache CLI.")
    parser.add_argument("--bucket", required=False, default="")
    parser.add_argument("--project", default=None)
    parser.add_argument("--prefix", default=DEFAULT_CACHE_PREFIX)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--input", action="append", default=[])
    parser.add_argument("--tool-digest", action="append", default=[], help="name=sha256")
    parser.add_argument("--strict-uncached", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_key = sub.add_parser("key", help="Print the hermetic CAS key for a command.")
    p_key.add_argument("command", nargs=argparse.REMAINDER)

    p_get = sub.add_parser("get", help="Fetch and verify a cached result by key.")
    p_get.add_argument("key")

    p_del = sub.add_parser("delete", help="Delete a cached key.")
    p_del.add_argument("key")

    args = parser.parse_args(argv)
    digests: dict[str, str] = {}
    for item in args.tool_digest:
        if "=" not in item:
            parser.error(f"--tool-digest requires name=digest, got {item!r}")
        k, v = item.split("=", 1)
        digests[k.strip()] = v.strip()

    if args.cmd == "key":
        cmd_tokens = [c for c in args.command if c != "--"]
        spec = build_action_key(
            cmd_tokens,
            root=args.root,
            input_paths=args.input or ["."],
            tool_digests=digests,
        )
        print(json.dumps({"key": spec.digest(), "input_tree_sha256": spec.input_tree_sha256}, indent=2))
        return 0

    if not args.bucket:
        parser.error("--bucket is required for get/delete")
    cache = GCSActionCache(args.bucket, project_id=args.project, prefix=args.prefix)

    if args.cmd == "get":
        res = cache.get(args.key, strict_uncached=args.strict_uncached)
        if res is None:
            print(json.dumps({"hit": False, "key": args.key}))
            return 1
        print(json.dumps({"hit": True, **asdict(res)}, indent=2))
        return 0

    if args.cmd == "delete":
        deleted = cache.delete(args.key)
        print(json.dumps({"deleted": deleted, "key": args.key}))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
