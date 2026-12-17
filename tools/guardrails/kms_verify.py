#!/usr/bin/env python3
"""Offline ECDSA P-256 signature verification against Cloud KMS public PEM keys."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import importlib
import json
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.guardrails.win_compat import is_link_or_junction

DEFAULT_PUBKEY_PATH = Path(__file__).resolve().parent / "ci-signer-pub.pem"


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    backend: str
    algorithm: str
    artifact_sha256: str
    detail: str

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "backend": self.backend,
            "algorithm": self.algorithm,
            "artifact_sha256": self.artifact_sha256,
            "detail": self.detail,
        }


def _decode_signature_bytes(raw_sig: bytes, *, force_base64: bool = False) -> bytes:
    stripped = raw_sig.strip()
    if force_base64:
        return base64.b64decode(stripped, validate=True)
    if stripped.startswith(b"\x30"):
        return raw_sig
    try:
        ascii_sig = stripped.decode("ascii")
        if ascii_sig and all(c.isalnum() or c in "+/=\n\r" for c in ascii_sig):
            decoded = base64.b64decode(ascii_sig, validate=True)
            if decoded.startswith(b"\x30"):
                return decoded
    except (UnicodeDecodeError, binascii.Error):
        pass
    return raw_sig


def _verify_with_cryptography(
    payload: bytes,
    signature_der: bytes,
    pubkey_pem: bytes,
) -> tuple[bool, str]:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = serialization.load_pem_public_key(pubkey_pem)
    if not isinstance(key, ec.EllipticCurvePublicKey):
        return False, "public key is not an ECDSA key"
    if not isinstance(key.curve, ec.SECP256R1):
        return False, f"public key curve {key.curve.name!r} is not P-256 (secp256r1)"
    try:
        key.verify(signature_der, payload, ec.ECDSA(hashes.SHA256()))
        return True, "verified via cryptography ECDSA P-256 SHA-256"
    except InvalidSignature:
        return False, "ECDSA signature verification failed"


def _verify_with_openssl(
    payload: bytes,
    signature_der: bytes,
    pubkey_pem: bytes,
) -> tuple[bool, str]:
    openssl_bin = shutil.which("openssl")
    if not openssl_bin:
        raise RuntimeError("neither Python cryptography nor openssl CLI is available")

    with tempfile.TemporaryDirectory(prefix="agystack-kms-verify-") as tmp_dir:
        tmp = Path(tmp_dir)
        pub_path = tmp / "pub.pem"
        art_path = tmp / "artifact.bin"
        sig_path = tmp / "sig.der"
        pub_path.write_bytes(pubkey_pem)
        art_path.write_bytes(payload)
        sig_path.write_bytes(signature_der)

        key_info = subprocess.run(
            [openssl_bin, "pkey", "-pubin", "-in", str(pub_path), "-text", "-noout"],
            capture_output=True,
            text=True,
            check=False,
        )
        if key_info.returncode != 0:
            return False, f"invalid public key PEM: {key_info.stderr.strip()}"
        if "ASN1 OID: prime256v1" not in key_info.stdout and "NIST CURVE: P-256" not in key_info.stdout:
            return False, "public key is not ECDSA P-256 (prime256v1)"

        ver_proc = subprocess.run(
            [
                openssl_bin,
                "dgst",
                "-sha256",
                "-verify",
                str(pub_path),
                "-signature",
                str(sig_path),
                str(art_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if ver_proc.returncode == 0 and "Verified OK" in ver_proc.stdout:
            return True, "verified via openssl ECDSA P-256 SHA-256"
        detail = ver_proc.stderr.strip() or ver_proc.stdout.strip() or "verification failed"
        return False, detail


def verify_ecdsa_p256_signature(
    payload: bytes,
    raw_signature: bytes,
    pubkey_pem: bytes,
    *,
    force_base64: bool = False,
    backend: str = "auto",
) -> VerifyResult:
    digest = hashlib.sha256(payload).hexdigest()
    try:
        signature_der = _decode_signature_bytes(raw_signature, force_base64=force_base64)
    except (binascii.Error, ValueError) as exc:
        return VerifyResult(
            ok=False,
            backend=backend,
            algorithm="ECDSA_P256_SHA256",
            artifact_sha256=digest,
            detail=f"invalid base64 signature: {exc}",
        )

    use_crypto = False
    if backend == "cryptography":
        use_crypto = True
    elif backend == "auto":
        try:
            importlib.import_module("cryptography")
        except ImportError:
            use_crypto = False
        else:
            use_crypto = True
    elif backend != "openssl":
        raise ValueError(f"unsupported backend {backend!r}")

    if use_crypto:
        ok, detail = _verify_with_cryptography(payload, signature_der, pubkey_pem)
        return VerifyResult(
            ok=ok,
            backend="cryptography",
            algorithm="ECDSA_P256_SHA256",
            artifact_sha256=digest,
            detail=detail,
        )

    ok, detail = _verify_with_openssl(payload, signature_der, pubkey_pem)
    return VerifyResult(
        ok=ok,
        backend="openssl",
        algorithm="ECDSA_P256_SHA256",
        artifact_sha256=digest,
        detail=detail,
    )


def _read_regular_bytes(path: Path, label: str) -> bytes:
    if is_link_or_junction(path):
        raise ValueError(f"{label} must not be a symlink or junction: {path}")
    if not path.is_file():
        raise FileNotFoundError(f"missing {label}: {path}")
    return path.read_bytes()


def verify_files(
    artifact_path: Path,
    signature_path: Path,
    pubkey_path: Path = DEFAULT_PUBKEY_PATH,
    *,
    force_base64: bool = False,
    backend: str = "auto",
) -> VerifyResult:
    payload = _read_regular_bytes(artifact_path, "artifact")
    raw_sig = _read_regular_bytes(signature_path, "signature")
    pubkey_pem = _read_regular_bytes(pubkey_path, "public key")
    use_b64 = force_base64 or signature_path.name.endswith((".b64", ".base64"))
    return verify_ecdsa_p256_signature(
        payload,
        raw_sig,
        pubkey_pem,
        force_base64=use_b64,
        backend=backend,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify ECDSA P-256 CI/Cloud KMS signatures offline."
    )
    parser.add_argument("--artifact", type=Path, required=True, help="Signed artifact file.")
    parser.add_argument("--signature", type=Path, required=True, help="DER or base64 signature file.")
    parser.add_argument(
        "--public-key",
        type=Path,
        default=DEFAULT_PUBKEY_PATH,
        help="Path to ECDSA P-256 SubjectPublicKeyInfo PEM key.",
    )
    parser.add_argument(
        "--base64",
        action="store_true",
        help="Force base64 decoding of signature file.",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "cryptography", "openssl"),
        default="auto",
        help="Crypto verification backend.",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        res = verify_files(
            args.artifact,
            args.signature,
            args.public_key,
            force_base64=bool(args.base64),
            backend=args.backend,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        if args.json_output:
            sys.stdout.write(json.dumps({"ok": False, "detail": str(exc)}, indent=2) + "\n")
        else:
            sys.stderr.write(f"kms_verify error: {exc}\n")
        return 1

    if args.json_output:
        sys.stdout.write(json.dumps(res.to_dict(), indent=2) + "\n")
    else:
        tag = "PASS" if res.ok else "FAIL"
        sys.stdout.write(f"[{tag}] kms_verify ({res.backend}): {res.detail}\n")
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
