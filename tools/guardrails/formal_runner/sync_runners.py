#!/usr/bin/env python3
"""Offline SHA-256 parity checker and syncer for canonical formal runners."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from tools.guardrails.git_index import StagedIndexSnapshot
from tools.guardrails.win_compat import atomic_write_bytes, is_link_or_junction

DEFAULT_CANONICAL_ROOT = Path(__file__).resolve().parent
MANAGED_RUNNER_FILES: tuple[str, ...] = ("tlc.sh", "check_statecharts.py")


@dataclass(frozen=True)
class RunnerFileStatus:
    name: str
    canonical_sha256: str
    target_sha256: str | None
    status: str  # "match" | "drifted" | "missing" | "symlink"

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "canonical_sha256": self.canonical_sha256,
            "target_sha256": self.target_sha256,
            "status": self.status,
        }


@dataclass(frozen=True)
class SyncRunnersReport:
    canonical_root: str
    target_dir: str
    synced: bool
    files: tuple[RunnerFileStatus, ...]

    @property
    def ok(self) -> bool:
        return all(item.status == "match" for item in self.files)

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "canonical_root": self.canonical_root,
            "target_dir": self.target_dir,
            "synced": self.synced,
            "files": {item.name: item.to_dict() for item in self.files},
        }


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def resolve_target_lib_dir(target_root: Path) -> Path:
    resolved = target_root.resolve()
    if all((resolved / name).is_file() for name in MANAGED_RUNNER_FILES):
        return resolved
    for rel in ("formal/lib", "h2f/formal/lib"):
        cand = resolved / rel
        if cand.is_dir():
            return cand
    if (resolved / "h2f").is_dir() and not (resolved / "formal").is_dir():
        return resolved / "h2f" / "formal" / "lib"
    return resolved / "formal" / "lib"


def _set_exec_if_posix(path: Path) -> None:
    if os.name == "nt":
        return
    cur = stat.S_IMODE(path.stat().st_mode)
    desired = cur | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    if desired != cur:
        os.chmod(path, desired)


def _resolve_target_lib_rel_staged(staged_index: StagedIndexSnapshot) -> str:
    if staged_index.has_prefix("formal/lib") or any(
        staged_index.has_path(f"formal/lib/{name}") for name in MANAGED_RUNNER_FILES
    ):
        return "formal/lib"
    if staged_index.has_prefix("h2f/formal/lib") or any(
        staged_index.has_path(f"h2f/formal/lib/{name}") for name in MANAGED_RUNNER_FILES
    ):
        return "h2f/formal/lib"
    if staged_index.has_prefix("h2f") and not staged_index.has_prefix("formal"):
        return "h2f/formal/lib"
    return "formal/lib"


def _read_canonical_runner_bytes_staged(
    *,
    canonical_root: Path,
    target_root: Path,
    fname: str,
    staged_index: StagedIndexSnapshot,
) -> bytes:
    canon_abs = Path(os.path.abspath(canonical_root))
    target_abs = Path(os.path.abspath(target_root))
    canon_in_repo = canon_abs.is_relative_to(target_abs)
    canon_rel = (
        canon_abs.relative_to(target_abs).as_posix()
        if canon_in_repo
        else "tools/guardrails/formal_runner"
    )
    if canon_in_repo and canon_rel and staged_index.is_staged_symlink(canon_rel):
        raise RuntimeError(f"canonical root is missing or symlinked: {canon_rel}")
    src_rel = f"{canon_rel}/{fname}" if canon_rel else fname
    if canon_in_repo or staged_index.has_path(src_rel):
        if staged_index.is_staged_symlink(src_rel):
            raise RuntimeError(f"missing or symlinked canonical runner: {src_rel}")
        payload = staged_index.read_blob(src_rel)
        if payload is None:
            raise RuntimeError(f"missing or symlinked canonical runner: {src_rel}")
        return payload
    src = canonical_root.resolve() / fname
    if is_link_or_junction(src) or not src.is_file():
        raise RuntimeError(f"missing or symlinked canonical runner: {src}")
    return src.read_bytes()


def check_or_sync_runners(
    *,
    canonical_root: Path = DEFAULT_CANONICAL_ROOT,
    target_root: Path,
    sync: bool = False,
    staged: bool = False,
    staged_index: StagedIndexSnapshot | None = None,
) -> SyncRunnersReport:
    if staged or staged_index is not None:
        if sync:
            raise RuntimeError("--staged cannot be combined with --sync")
        resolved_target = target_root.resolve()
        ctx: contextlib.AbstractContextManager[StagedIndexSnapshot] = (
            contextlib.nullcontext(staged_index)
            if staged_index is not None
            else StagedIndexSnapshot.from_repo(resolved_target)
        )
        with ctx as active_index:
            target_lib_rel = _resolve_target_lib_rel_staged(active_index)
            if active_index.is_staged_symlink(target_lib_rel):
                raise RuntimeError(
                    f"target formal lib directory must not be a symlink: {target_lib_rel}"
                )
            statuses: list[RunnerFileStatus] = []
            for fname in MANAGED_RUNNER_FILES:
                src_bytes = _read_canonical_runner_bytes_staged(
                    canonical_root=canonical_root,
                    target_root=resolved_target,
                    fname=fname,
                    staged_index=active_index,
                )
                canon_sha = _sha256_bytes(src_bytes)
                dst_rel = f"{target_lib_rel}/{fname}"
                if active_index.is_staged_symlink(dst_rel):
                    statuses.append(
                        RunnerFileStatus(
                            name=fname,
                            canonical_sha256=canon_sha,
                            target_sha256=None,
                            status="symlink",
                        )
                    )
                    continue
                dst_bytes = active_index.read_blob(dst_rel)
                if dst_bytes is None:
                    statuses.append(
                        RunnerFileStatus(
                            name=fname,
                            canonical_sha256=canon_sha,
                            target_sha256=None,
                            status="missing",
                        )
                    )
                    continue
                dst_sha = _sha256_bytes(dst_bytes)
                statuses.append(
                    RunnerFileStatus(
                        name=fname,
                        canonical_sha256=canon_sha,
                        target_sha256=dst_sha,
                        status="match" if dst_sha == canon_sha else "drifted",
                    )
                )
        return SyncRunnersReport(
            canonical_root=str(canonical_root.resolve()),
            target_dir=str(resolved_target / target_lib_rel),
            synced=False,
            files=tuple(statuses),
        )

    canon_dir = canonical_root.resolve()
    if not canon_dir.is_dir() or is_link_or_junction(canon_dir):
        raise RuntimeError(f"canonical root is missing or symlinked: {canon_dir}")

    target_lib = resolve_target_lib_dir(target_root)
    if is_link_or_junction(target_lib):
        raise RuntimeError(f"target formal lib directory must not be a symlink: {target_lib}")
    if sync:
        target_lib.mkdir(parents=True, exist_ok=True)

    statuses = []
    for fname in MANAGED_RUNNER_FILES:
        src = canon_dir / fname
        if is_link_or_junction(src) or not src.is_file():
            raise RuntimeError(f"missing or symlinked canonical runner: {src}")
        src_bytes = src.read_bytes()
        canon_sha = _sha256_bytes(src_bytes)

        dst = target_lib / fname
        if is_link_or_junction(dst):
            statuses.append(
                RunnerFileStatus(
                    name=fname,
                    canonical_sha256=canon_sha,
                    target_sha256=None,
                    status="symlink",
                )
            )
            continue

        if sync:
            atomic_write_bytes(dst, src_bytes)
            _set_exec_if_posix(dst)

        if not dst.is_file():
            statuses.append(
                RunnerFileStatus(
                    name=fname,
                    canonical_sha256=canon_sha,
                    target_sha256=None,
                    status="missing",
                )
            )
            continue

        dst_sha = _sha256_bytes(dst.read_bytes())
        statuses.append(
            RunnerFileStatus(
                name=fname,
                canonical_sha256=canon_sha,
                target_sha256=dst_sha,
                status="match" if dst_sha == canon_sha else "drifted",
            )
        )

    return SyncRunnersReport(
        canonical_root=str(canon_dir),
        target_dir=str(target_lib),
        synced=sync,
        files=tuple(statuses),
    )


def check_or_sync_rts(
    *,
    canonical_rts: Path | None = None,
    target_root: Path,
    sync: bool = False,
    staged: bool = False,
    staged_index: StagedIndexSnapshot | None = None,
) -> RunnerFileStatus:
    if staged or staged_index is not None:
        if sync:
            raise RuntimeError("--staged cannot be combined with --sync")
        resolved_target = target_root.resolve()
        src_path = canonical_rts or Path(__file__).resolve().parents[1] / "inner_loop_rts.py"
        ctx: contextlib.AbstractContextManager[StagedIndexSnapshot] = (
            contextlib.nullcontext(staged_index)
            if staged_index is not None
            else StagedIndexSnapshot.from_repo(resolved_target)
        )
        with ctx as active_index:
            src_abs = Path(os.path.abspath(src_path))
            target_abs = Path(os.path.abspath(resolved_target))
            src_in_repo = src_abs.is_relative_to(target_abs)
            src_rel = (
                src_abs.relative_to(target_abs).as_posix()
                if src_in_repo
                else "tools/guardrails/inner_loop_rts.py"
            )
            if src_in_repo or active_index.has_path(src_rel):
                if active_index.is_staged_symlink(src_rel):
                    raise RuntimeError(f"missing or symlinked canonical inner_loop_rts.py: {src_rel}")
                src_bytes = active_index.read_blob(src_rel)
                if src_bytes is None:
                    raise RuntimeError(f"missing or symlinked canonical inner_loop_rts.py: {src_rel}")
            else:
                src_resolved = src_path.resolve()
                if is_link_or_junction(src_resolved) or not src_resolved.is_file():
                    raise RuntimeError(f"missing or symlinked canonical inner_loop_rts.py: {src_resolved}")
                src_bytes = src_resolved.read_bytes()
            canon_sha = _sha256_bytes(src_bytes)
            dst_rel = "scripts/inner_loop_rts.py"
            if active_index.is_staged_symlink("scripts") or active_index.is_staged_symlink(dst_rel):
                return RunnerFileStatus(
                    name=dst_rel,
                    canonical_sha256=canon_sha,
                    target_sha256=None,
                    status="symlink",
                )
            dst_bytes = active_index.read_blob(dst_rel)
            if dst_bytes is None:
                return RunnerFileStatus(
                    name=dst_rel,
                    canonical_sha256=canon_sha,
                    target_sha256=None,
                    status="missing",
                )
            dst_sha = _sha256_bytes(dst_bytes)
            return RunnerFileStatus(
                name=dst_rel,
                canonical_sha256=canon_sha,
                target_sha256=dst_sha,
                status="match" if dst_sha == canon_sha else "drifted",
            )

    src = (canonical_rts or Path(__file__).resolve().parents[1] / "inner_loop_rts.py").resolve()
    if is_link_or_junction(src) or not src.is_file():
        raise RuntimeError(f"missing or symlinked canonical inner_loop_rts.py: {src}")
    src_bytes = src.read_bytes()
    canon_sha = _sha256_bytes(src_bytes)

    dst = target_root.resolve() / "scripts" / "inner_loop_rts.py"
    if is_link_or_junction(dst.parent):
        raise RuntimeError(f"target scripts directory must not be a symlink: {dst.parent}")
    if is_link_or_junction(dst):
        return RunnerFileStatus(
            name="scripts/inner_loop_rts.py",
            canonical_sha256=canon_sha,
            target_sha256=None,
            status="symlink",
        )
    if sync:
        dst.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(dst, src_bytes)
        _set_exec_if_posix(dst)
    if not dst.is_file():
        return RunnerFileStatus(
            name="scripts/inner_loop_rts.py",
            canonical_sha256=canon_sha,
            target_sha256=None,
            status="missing",
        )
    dst_sha = _sha256_bytes(dst.read_bytes())
    return RunnerFileStatus(
        name="scripts/inner_loop_rts.py",
        canonical_sha256=canon_sha,
        target_sha256=dst_sha,
        status="match" if dst_sha == canon_sha else "drifted",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check or sync canonical formal runner scripts using offline SHA-256 manifests."
    )
    parser.add_argument(
        "--canonical-root",
        type=Path,
        default=DEFAULT_CANONICAL_ROOT,
        help="Directory holding canonical tlc.sh and check_statecharts.py.",
    )
    parser.add_argument(
        "--target-root",
        type=Path,
        default=Path(__file__).resolve().parents[3],
        help="Target repo root or formal/lib directory.",
    )
    parser.add_argument(
        "--include-rts",
        action="store_true",
        help="Also check or sync canonical inner_loop_rts.py to target scripts/inner_loop_rts.py.",
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Verify SHA-256 parity against staged git index blobs (valid only with --check).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Verify SHA-256 parity (default).")
    mode.add_argument("--sync", action="store_true", help="Sync canonical runners to target.")
    parser.add_argument("--json", action="store_true", dest="json_output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.staged and args.sync:
        sys.stderr.write("sync_runners error: --staged cannot be combined with --sync\n")
        return 2
    try:
        report = check_or_sync_runners(
            canonical_root=args.canonical_root,
            target_root=args.target_root,
            sync=bool(args.sync),
            staged=bool(args.staged),
        )
        if args.include_rts:
            rts_status = check_or_sync_rts(
                canonical_rts=args.canonical_root.resolve().parent / "inner_loop_rts.py",
                target_root=args.target_root,
                sync=bool(args.sync),
                staged=bool(args.staged),
            )
            report = SyncRunnersReport(
                canonical_root=report.canonical_root,
                target_dir=report.target_dir,
                synced=report.synced,
                files=(*report.files, rts_status),
            )
    except (OSError, RuntimeError) as exc:
        if args.json_output:
            sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}, indent=2) + "\n")
        else:
            sys.stderr.write(f"sync_runners error: {exc}\n")
        return 1

    if args.json_output:
        sys.stdout.write(json.dumps(report.to_dict(), indent=2) + "\n")
    else:
        tag = "PASS" if report.ok else "FAIL"
        sys.stdout.write(f"[{tag}] sync_runners: target={report.target_dir}\n")
        for item in report.files:
            sys.stdout.write(
                f"  - {item.name}: {item.status} (canonical={item.canonical_sha256[:12]}, "
                f"target={(item.target_sha256 or 'none')[:12]})\n"
            )
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
