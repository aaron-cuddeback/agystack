#!/usr/bin/env python3
"""Standalone stdlib validator for show-me-your-work decisions.tsv logs."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.guardrails.win_compat import is_link_or_junction

EXPECTED_HEADER = "ts\tphase\tdecision\twhy\tevidence\tresult"
COLUMN_NAMES: tuple[str, ...] = ("ts", "phase", "decision", "why", "evidence", "result")
_UTC_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$"
)
_MARKDOWN_LINK_RE = re.compile(r"\[[^\]]+\]\([^)\s]+(?:\s+\"[^\"]*\")?\)")
_FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@")
_MUTABLE_DRAFT_BASENAME_RE = re.compile(
    r"^(?:.*[-_]proposal\.md|draft(?:[._-].*)?$|.*[-_]draft(?:[._-][A-Za-z0-9._-]*)?)$",
    re.IGNORECASE,
)
_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_./\\-]+")


@dataclass(frozen=True)
class TrailReport:
    rows: int
    violations: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.violations

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "rows": self.rows,
            "violations": list(self.violations),
        }


def _parse_utc_ts(raw: str) -> datetime | None:
    if _UTC_ISO_RE.fullmatch(raw) is None:
        return None
    norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() != timezone.utc.utcoffset(dt):
        return None
    return dt.astimezone(timezone.utc)


def _find_mutable_draft_citation(evidence: str, other_cells: Sequence[str]) -> list[str]:
    hits: list[str] = []
    for tok in _PATH_TOKEN_RE.findall(evidence):
        cleaned = tok.strip(".,:;\"'`()[]")
        if not cleaned:
            continue
        base = cleaned.replace("\\", "/").rsplit("/", 1)[-1]
        if _MUTABLE_DRAFT_BASENAME_RE.fullmatch(base):
            hits.append(cleaned)
    for cell in other_cells:
        for tok in _PATH_TOKEN_RE.findall(cell):
            cleaned = tok.strip(".,:;\"'`()[]")
            if not cleaned or ("." not in cleaned and "/" not in cleaned and "\\" not in cleaned):
                continue
            base = cleaned.replace("\\", "/").rsplit("/", 1)[-1]
            if _MUTABLE_DRAFT_BASENAME_RE.fullmatch(base):
                hits.append(cleaned)
    return list(dict.fromkeys(hits))


def _read_lf_lines(path: Path, label: str) -> tuple[list[str] | None, str | None]:
    if is_link_or_junction(path):
        return None, f"{label} must not be a symlink or junction: {path}"
    if not path.is_file():
        return None, f"missing {label}: {path}"
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, f"cannot read {label} {path}: {exc}"
    if b"\r" in raw:
        return None, f"{label} must use LF line endings only (CR/CRLF found): {path}"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return None, f"{label} is not valid UTF-8: {exc}"
    if not text:
        return None, f"{label} is empty"
    if not text.endswith("\n"):
        return None, f"{label} must end with a trailing LF newline: {path}"
    return text[:-1].split("\n"), None


def validate_trail(
    tsv_path: Path,
    *,
    base_path: Path | None = None,
    check_receipts: bool = False,
) -> TrailReport:
    lines, read_err = _read_lf_lines(tsv_path, "decisions.tsv")
    if read_err is not None or lines is None:
        return TrailReport(rows=0, violations=(read_err or "unreadable decisions.tsv",))

    violations: list[str] = []
    if lines[0] != EXPECTED_HEADER:
        violations.append(
            f"line 1: header {lines[0]!r} != expected {EXPECTED_HEADER!r}"
        )

    prev_ts: datetime | None = None
    data_rows = 0

    for lineno, line in enumerate(lines[1:], 2):
        if not line:
            violations.append(f"line {lineno}: blank row is not allowed in decisions.tsv")
            continue
        cols = line.split("\t")
        if len(cols) != 6:
            violations.append(
                f"line {lineno}: expected 6 tab-separated columns, got {len(cols)}"
            )
            continue
        data_rows += 1

        for col_idx, (col_name, cell) in enumerate(zip(COLUMN_NAMES, cols, strict=True)):
            if not cell.strip():
                violations.append(f"line {lineno} ({col_name}): column must be non-empty")
                continue
            if col_idx > 0 and cell.lstrip().startswith(_FORMULA_PREFIXES):
                violations.append(
                    f"line {lineno} ({col_name}): unescaped spreadsheet formula prefix {cell!r}; "
                    "prefix with single quote (')"
                )
            if _MARKDOWN_LINK_RE.search(cell):
                violations.append(
                    f"line {lineno} ({col_name}): markdown links are forbidden in decisions.tsv"
                )

        ts_raw = cols[0]
        parsed_ts = _parse_utc_ts(ts_raw)
        if parsed_ts is None:
            violations.append(
                f"line {lineno} (ts): invalid UTC ISO-8601 timestamp {ts_raw!r}"
            )
        else:
            if prev_ts is not None and parsed_ts < prev_ts:
                violations.append(
                    f"line {lineno} (ts): timestamp {ts_raw!r} regresses before previous row"
                )
            prev_ts = parsed_ts

        if check_receipts:
            draft_hits = _find_mutable_draft_citation(cols[4], (cols[1], cols[2], cols[3], cols[5]))
            for hit in draft_hits:
                violations.append(
                    f"line {lineno}: mutable draft filename {hit!r} cannot be cited as immutable receipt"
                )

    if base_path is not None:
        base_lines, base_err = _read_lf_lines(base_path, "base decisions.tsv")
        if base_err is not None or base_lines is None:
            violations.append(base_err or "unreadable base decisions.tsv")
        else:
            if base_lines[0] != EXPECTED_HEADER:
                violations.append(
                    f"base line 1: header {base_lines[0]!r} != expected {EXPECTED_HEADER!r}"
                )
            if len(lines) < len(base_lines):
                violations.append(
                    f"append-only violation: {len(base_lines) - len(lines)} historical line(s) deleted"
                )
            for idx, base_row in enumerate(base_lines):
                if idx >= len(lines):
                    break
                if lines[idx] != base_row:
                    violations.append(
                        f"append-only violation at line {idx + 1}: historical row modified"
                    )

    return TrailReport(rows=data_rows, violations=tuple(violations))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate append-only 6-column show-me-your-work decisions.tsv logs."
    )
    parser.add_argument("--tsv", type=Path, required=True, help="Path to decisions.tsv.")
    parser.add_argument(
        "--base",
        type=Path,
        default=None,
        help="Optional baseline decisions.tsv to enforce append-only history.",
    )
    parser.add_argument(
        "--check-receipts",
        action="store_true",
        help="Reject citations to mutable draft filenames (*_proposal.md, draft*).",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    report = validate_trail(
        args.tsv,
        base_path=args.base,
        check_receipts=bool(args.check_receipts),
    )
    if args.json_output:
        sys.stdout.write(json.dumps(report.to_dict(), indent=2) + "\n")
    else:
        status = "PASS" if report.ok else "FAIL"
        sys.stdout.write(
            f"[{status}] trail_validator: rows={report.rows}, violations={len(report.violations)}\n"
        )
        for violation in report.violations:
            sys.stderr.write(f"  - {violation}\n")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
