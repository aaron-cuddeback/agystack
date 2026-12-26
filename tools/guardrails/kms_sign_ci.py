#!/usr/bin/env python3
"""Stdlib GitHub OIDC -> GCP WIF -> Cloud KMS ECDSA P-256 attestation signer."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.guardrails.http_safe import urlopen_no_redirect
from tools.guardrails.kms_verify import DEFAULT_PUBKEY_PATH, verify_files
from tools.guardrails.win_compat import atomic_write_bytes, is_link_or_junction


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict[str, object] | None = None,
    form_body: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> dict[str, object]:
    req_headers = dict(headers or {})
    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif form_body is not None:
        data = urllib.parse.urlencode(form_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urlopen_no_redirect(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        err_detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"HTTP {exc.code} calling {url}: {err_detail}") from exc
    loaded = json.loads(raw)
    if not isinstance(loaded, dict):
        raise RuntimeError(f"Expected JSON object from {url}, got {type(loaded).__name__}")
    return {str(k): v for k, v in loaded.items()}


def fetch_github_oidc_token(
    *,
    audience: str,
    request_url: str | None = None,
    request_token: str | None = None,
) -> str:
    url = (request_url or os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL") or "").strip()
    tok = (request_token or os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN") or "").strip()
    if not url or not tok:
        raise RuntimeError(
            "Missing ACTIONS_ID_TOKEN_REQUEST_URL or ACTIONS_ID_TOKEN_REQUEST_TOKEN "
            "(ensure workflow job has `permissions: id-token: write`)."
        )
    sep = "&" if "?" in url else "?"
    full_url = f"{url}{sep}audience={urllib.parse.quote(audience, safe='')}"
    payload = _http_json(
        full_url,
        headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"},
    )
    jwt_tok = payload.get("value")
    if not isinstance(jwt_tok, str) or not jwt_tok.strip():
        raise RuntimeError("GitHub OIDC endpoint returned empty value token")
    return jwt_tok.strip()


def exchange_wif_for_sa_token(
    *,
    oidc_jwt: str,
    wif_provider: str,
    service_account: str,
) -> str:
    sts_aud = f"//iam.googleapis.com/{wif_provider.lstrip('/')}"
    sts_resp = _http_json(
        "https://sts.googleapis.com/v1/token",
        method="POST",
        json_body={
            "audience": sts_aud,
            "grantType": "urn:ietf:params:oauth:grant-type:token-exchange",
            "requestedTokenType": "urn:ietf:params:oauth:token-type:access_token",
            "scope": "https://www.googleapis.com/auth/cloud-platform",
            "subjectTokenType": "urn:ietf:params:oauth:token-type:jwt",
            "subjectToken": oidc_jwt,
        },
    )
    fed_tok = sts_resp.get("access_token")
    if not isinstance(fed_tok, str) or not fed_tok.strip():
        raise RuntimeError("GCP STS token exchange did not return access_token")

    sa_url = (
        f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
        f"{urllib.parse.quote(service_account, safe='')}:generateAccessToken"
    )
    sa_resp = _http_json(
        sa_url,
        method="POST",
        headers={"Authorization": f"Bearer {fed_tok.strip()}"},
        json_body={
            "scope": ["https://www.googleapis.com/auth/cloudkms"],
            "lifetime": "300s",
        },
    )
    sa_tok = sa_resp.get("accessToken")
    if not isinstance(sa_tok, str) or not sa_tok.strip():
        raise RuntimeError("IAMCredentials generateAccessToken returned empty accessToken")
    return sa_tok.strip()


def kms_asymmetric_sign_sha256(
    *,
    digest_sha256_bytes: bytes,
    access_token: str,
    key_version: str,
) -> str:
    if len(digest_sha256_bytes) != 32:
        raise ValueError(f"Expected 32-byte SHA-256 digest, got {len(digest_sha256_bytes)}")
    b64_digest = base64.b64encode(digest_sha256_bytes).decode("ascii")
    kms_url = f"https://cloudkms.googleapis.com/v1/{key_version.lstrip('/')}:asymmetricSign"
    resp = _http_json(
        kms_url,
        method="POST",
        headers={"Authorization": f"Bearer {access_token}"},
        json_body={"digest": {"sha256": b64_digest}},
    )
    sig_b64 = resp.get("signature")
    if not isinstance(sig_b64, str) or not sig_b64.strip():
        raise RuntimeError("Cloud KMS asymmetricSign response missing signature")
    return sig_b64.strip()


def build_attestation_payload(
    *,
    repo: str,
    head_sha: str,
    run_id: str,
    key_version: str,
    workflow_ref: str = "",
    proof_digest_sha256: str = "",
    skipped_checks: Sequence[str] = (),
    timestamp_utc: str | None = None,
) -> bytes:
    ts = timestamp_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    normalized_skipped = sorted({c.strip() for c in skipped_checks if c.strip()})
    doc = {
        "schema": "agystack.guardrails.kms_attestation.v1",
        "repo": repo,
        "head_sha": head_sha,
        "run_id": run_id,
        "workflow_ref": workflow_ref,
        "proof_digest_sha256": proof_digest_sha256,
        "skipped_checks": normalized_skipped,
        "key_version": key_version,
        "timestamp_utc": ts,
    }
    return (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")


def sign_ci_attestation(
    *,
    out_dir: Path,
    repo: str,
    head_sha: str,
    run_id: str,
    wif_provider: str,
    service_account: str,
    key_version: str,
    workflow_ref: str = "",
    proof_path: Path | None = None,
    skipped_checks: Sequence[str] = (),
    pubkey_path: Path = DEFAULT_PUBKEY_PATH,
) -> dict[str, object]:
    if not wif_provider or not service_account or not key_version:
        raise ValueError("wif_provider, service_account, and key_version must all be non-empty")
    if is_link_or_junction(out_dir):
        raise ValueError(f"Output directory must not be a symlink or junction: {out_dir}")

    proof_sha = ""
    if proof_path is not None:
        if is_link_or_junction(proof_path) or not proof_path.is_file():
            raise ValueError(
                f"Proof path must be an existing regular non-symlink file: {proof_path}"
            )
        proof_sha = hashlib.sha256(proof_path.read_bytes()).hexdigest()

    att_bytes = build_attestation_payload(
        repo=repo,
        head_sha=head_sha,
        run_id=run_id,
        workflow_ref=workflow_ref,
        proof_digest_sha256=proof_sha,
        skipped_checks=skipped_checks,
        key_version=key_version,
    )
    audience = f"https://iam.googleapis.com/{wif_provider.lstrip('/')}"
    oidc_jwt = fetch_github_oidc_token(audience=audience)
    sa_tok = exchange_wif_for_sa_token(
        oidc_jwt=oidc_jwt,
        wif_provider=wif_provider,
        service_account=service_account,
    )
    sig_b64 = kms_asymmetric_sign_sha256(
        digest_sha256_bytes=hashlib.sha256(att_bytes).digest(),
        access_token=sa_tok,
        key_version=key_version,
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    att_file = out_dir / "guardrails-attestation.json"
    sig_file = out_dir / "guardrails-attestation.sig.b64"
    atomic_write_bytes(att_file, att_bytes)
    atomic_write_bytes(sig_file, (sig_b64 + "\n").encode("utf-8"))

    verified = verify_files(
        att_file,
        sig_file,
        pubkey_path,
        force_base64=True,
    )
    if not verified.ok:
        raise RuntimeError(f"Post-sign Cloud KMS self-verification failed: {verified.detail}")

    return {
        "ok": True,
        "attestation_file": str(att_file),
        "signature_file": str(sig_file),
        "artifact_sha256": verified.artifact_sha256,
        "verify_backend": verified.backend,
        "verify_detail": verified.detail,
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Sign CI guardrails proof with Cloud KMS via GitHub OIDC WIF.")
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    p.add_argument("--head-sha", default=os.environ.get("GITHUB_SHA", ""))
    p.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", "local"))
    p.add_argument("--workflow-ref", default=os.environ.get("GITHUB_WORKFLOW_REF", ""))
    p.add_argument("--proof-path", type=Path, default=None)
    p.add_argument(
        "--skipped-checks",
        action="append",
        default=[],
        help="Check names intentionally skipped by workflow config (repeatable or comma-separated).",
    )
    p.add_argument("--wif-provider", default=os.environ.get("GUARDRAILS_WIF_PROVIDER", ""))
    p.add_argument("--service-account", default=os.environ.get("GUARDRAILS_SERVICE_ACCOUNT", ""))
    p.add_argument("--key-version", default=os.environ.get("GUARDRAILS_KMS_KEY_VERSION", ""))
    p.add_argument("--public-key", type=Path, default=DEFAULT_PUBKEY_PATH)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if not args.repo or not args.head_sha or not args.wif_provider or not args.service_account or not args.key_version:
        sys.stderr.write(
            "kms_sign_ci error: --repo, --head-sha, --wif-provider, --service-account, and --key-version are required\n"
        )
        return 2
    parsed_skipped: list[str] = []
    for raw_entry in args.skipped_checks:
        parsed_skipped.extend(part.strip() for part in raw_entry.split(",") if part.strip())
    res = sign_ci_attestation(
        out_dir=args.out_dir,
        repo=args.repo,
        head_sha=args.head_sha,
        run_id=args.run_id,
        workflow_ref=args.workflow_ref,
        proof_path=args.proof_path,
        skipped_checks=parsed_skipped,
        wif_provider=args.wif_provider,
        service_account=args.service_account,
        key_version=args.key_version,
        pubkey_path=args.public_key,
    )
    sys.stdout.write(json.dumps(res, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
