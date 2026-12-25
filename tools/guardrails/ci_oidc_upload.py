#!/usr/bin/env python3
"""Vendor-neutral CI OIDC JWT minting helper with redirect blocking and symlink-safe writes."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import secrets
import sys
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.guardrails.http_safe import urlopen_no_redirect
from tools.guardrails.win_compat import atomic_replace, is_link_or_junction

JWT_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")


def _reject_symlink_ancestors(out_path: Path) -> None:
    abs_out = out_path if out_path.is_absolute() else Path.cwd() / out_path
    if is_link_or_junction(abs_out):
        raise RuntimeError(f"refusing symlinked output path: {out_path}")
    candidate = abs_out.parent
    while True:
        is_root = candidate == candidate.parent
        if is_root:
            break
        is_root_child = bool(candidate.anchor and candidate.parent == Path(candidate.anchor))
        if not is_root_child and is_link_or_junction(candidate):
            raise RuntimeError(f"refusing symlinked parent directory: {candidate}")
        candidate = candidate.parent


def _write_secret_atomic(out_path: Path, payload: str) -> None:
    _reject_symlink_ancestors(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.parent / f".{out_path.name}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    raw = payload.encode("utf-8")
    fd = os.open(tmp_path, flags, 0o600)
    try:
        view = memoryview(raw)
        written = 0
        while written < len(raw):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write creating OIDC header file")
            written += n
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    os.close(fd)
    try:
        if is_link_or_junction(out_path):
            raise RuntimeError(f"refusing symlinked output path: {out_path}")
        atomic_replace(tmp_path, out_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def mint_oidc_header(
    out_path: Path,
    audience: str,
    *,
    environ: Mapping[str, str] | None = None,
    timeout: float = 30.0,
) -> str:
    clean_aud = audience.strip()
    if not clean_aud:
        raise ValueError("OIDC audience must be non-empty")
    env = os.environ if environ is None else environ
    req_url = env.get("ACTIONS_ID_TOKEN_REQUEST_URL", "").strip()
    req_bearer = env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "").strip()
    if not req_url or not req_bearer:
        raise RuntimeError("Missing ACTIONS_ID_TOKEN_REQUEST_URL or ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    parsed = urllib.parse.urlsplit(req_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise RuntimeError(f"refusing invalid OIDC URL scheme/host: {parsed.scheme!r}")
    qs = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if k != "audience"
    ]
    qs.append(("audience", clean_aud))
    jwt_url = urllib.parse.urlunsplit(parsed._replace(query=urllib.parse.urlencode(qs)))
    req = urllib.request.Request(jwt_url, headers={"Authorization": f"Bearer {req_bearer}"})
    with urlopen_no_redirect(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        if isinstance(status, int) and 300 <= status < 400:
            raise RuntimeError(f"refusing HTTP {status} redirect from OIDC endpoint")
        body = json.loads(resp.read().decode("utf-8"))
    if not isinstance(body, dict):
        raise RuntimeError("OIDC response root must be a JSON object")
    jwt_val = body.get("value")
    if not isinstance(jwt_val, str) or JWT_RE.fullmatch(jwt_val) is None:
        raise RuntimeError("OIDC response missing valid JWT value")
    print(f"::add-mask::{jwt_val}", flush=True)
    _write_secret_atomic(out_path, f"Authorization: Bearer {jwt_val}\n")
    return jwt_val


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Vendor-neutral CI OIDC upload helpers.")
    sub = parser.add_subparsers(dest="command", required=True)
    mint = sub.add_parser("mint-oidc", help="Mint an OIDC JWT header file safely.")
    mint.add_argument("--out", type=Path, required=True, help="Destination header file path.")
    mint.add_argument("--audience", required=True, help="OIDC token audience.")
    mint.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout in seconds.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "mint-oidc":
        try:
            mint_oidc_header(args.out, args.audience, timeout=args.timeout)
        except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
            print(f"ci_oidc_upload error: {exc}", file=sys.stderr)
            return 1
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
