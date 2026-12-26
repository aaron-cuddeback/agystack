#!/usr/bin/env python3
"""FAA MEL-style Policy Exception Ledger validator and diff gate."""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.guardrails.git_index import StagedIndexSnapshot
from tools.guardrails.http_safe import urlopen_no_redirect
from tools.guardrails.win_compat import is_link_or_junction

SCHEMA_VERSION = 1
HARD_MAX_CONCURRENT_OPEN = 2
MAX_DURATION = timedelta(days=14)
DEFAULT_REQUIRED_LABEL = "policy-waiver"
DEFAULT_GITHUB_API_URL = "https://api.github.com"
GITHUB_API_TIMEOUT_SECONDS = 15
VALID_STATUSES: frozenset[str] = frozenset({"open", "closed", "resolved", "expired", "revoked"})
REQUIRED_FIELDS: tuple[str, ...] = (
    "id",
    "scope",
    "check",
    "reason",
    "owner_notified",
    "created_at",
    "expires_at",
    "rectification_plan",
    "tracking_issue",
    "status",
)
_GITHUB_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_GITHUB_ISSUE_URL_RE = re.compile(
    r"^https://github\.com/"
    r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)/"
    r"([A-Za-z0-9_.-]{1,100})/issues/([1-9][0-9]*)$"
)


@dataclass(frozen=True)
class PolicyException:
    id: str
    scope: str
    check: str
    reason: str
    owner_notified: bool
    created_at: datetime
    expires_at: datetime
    rectification_plan: str
    status: str
    tracking_issue: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "scope": self.scope,
            "check": self.check,
            "reason": self.reason,
            "owner_notified": self.owner_notified,
            "created_at": _format_utc(self.created_at),
            "expires_at": _format_utc(self.expires_at),
            "rectification_plan": self.rectification_plan,
            "tracking_issue": self.tracking_issue,
            "status": self.status,
        }


@dataclass(frozen=True)
class VerifiedIssueInfo:
    exception_id: str
    tracking_issue: str
    repo: str
    number: int
    state: str
    milestone_title: str
    milestone_due_on: str
    labels: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.exception_id,
            "tracking_issue": self.tracking_issue,
            "repo": self.repo,
            "number": self.number,
            "state": self.state,
            "milestone_title": self.milestone_title,
            "milestone_due_on": self.milestone_due_on,
            "labels": list(self.labels),
        }


IssueFetcher = Callable[[str, str, int], object]


@dataclass(frozen=True)
class ExceptionDiffResult:
    added_open: tuple[PolicyException, ...]
    reopened: tuple[PolicyException, ...]
    extended: tuple[tuple[PolicyException, datetime], ...]
    broadened: tuple[PolicyException, ...]
    closed_or_removed: tuple[str, ...]

    @property
    def requires_human_approval(self) -> bool:
        return bool(self.added_open or self.reopened or self.extended or self.broadened)


@dataclass(frozen=True)
class LedgerEvaluation:
    now: datetime
    max_concurrent_open: int
    exceptions: tuple[PolicyException, ...]
    open_exceptions: tuple[PolicyException, ...]
    violations: tuple[str, ...]
    diff: ExceptionDiffResult | None
    operator_notices: tuple[str, ...]
    github_issues_verified: bool = False
    verified_issues: tuple[VerifiedIssueInfo, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.violations

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "ok": self.ok,
            "now": _format_utc(self.now),
            "max_concurrent_open": self.max_concurrent_open,
            "open_count": len(self.open_exceptions),
            "total_count": len(self.exceptions),
            "github_issues_verified": self.github_issues_verified,
            "verified_issues": [info.to_dict() for info in self.verified_issues],
            "violations": list(self.violations),
            "operator_notices": list(self.operator_notices),
        }
        if self.diff is not None:
            payload["diff"] = {
                "requires_human_approval": self.diff.requires_human_approval,
                "added_open": [e.id for e in self.diff.added_open],
                "reopened": [e.id for e in self.diff.reopened],
                "extended": [e.id for e, _ in self.diff.extended],
                "broadened": [e.id for e in self.diff.broadened],
                "closed_or_removed": list(self.diff.closed_or_removed),
            }
        return payload


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_timestamp(raw: object, label: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{label} must be a non-empty UTC ISO-8601 string")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{label} is not valid ISO-8601 ({raw!r}): {exc}") from exc
    if dt.tzinfo is None:
        raise ValueError(f"{label} must include explicit UTC timezone ('Z' or '+00:00'): {raw!r}")
    return dt.astimezone(timezone.utc)


def _is_strict_int(val: object) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def parse_expected_repo(raw: str) -> str:
    cleaned = raw.strip()
    parts = cleaned.split("/")
    if len(parts) != 2:
        raise ValueError(f"--expected-repo must be '<owner>/<repo>', got {raw!r}")
    owner, repo = parts
    if (
        _GITHUB_OWNER_RE.fullmatch(owner) is None
        or _GITHUB_REPO_RE.fullmatch(repo) is None
        or repo in {".", ".."}
        or repo.lower().endswith(".git")
    ):
        raise ValueError(f"--expected-repo must be '<owner>/<repo>', got {raw!r}")
    return f"{owner}/{repo}"


def parse_tracking_issue_url(raw: object) -> tuple[str, str, int, str]:
    if not isinstance(raw, str):
        raise ValueError("must be a string")
    cleaned = raw.strip()
    match = _GITHUB_ISSUE_URL_RE.fullmatch(cleaned)
    if match is None:
        raise ValueError("must match https://github.com/<owner>/<repo>/issues/<number>")
    owner, repo, number_raw = match.groups()
    if repo in {".", ".."} or repo.lower().endswith(".git"):
        raise ValueError(f"invalid repository segment {repo!r}")
    number = int(number_raw)
    canonical = f"https://github.com/{owner}/{repo}/issues/{number}"
    return owner, repo, number, canonical


def validate_github_api_url(raw: str) -> str:
    cleaned = raw.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            f"--github-api-url must be an https:// base URL without credentials, params, query, or fragment, got {raw!r}"
        )
    return cleaned


def validate_ledger_data(
    raw_doc: object,
    *,
    now: datetime | None = None,
    enforce_expiry: bool = True,
    require_tracking_issue: bool = True,
    expected_repo: str | None = None,
) -> tuple[int, tuple[PolicyException, ...], list[str]]:
    current_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    violations: list[str] = []

    expected_repo_norm: str | None = None
    if expected_repo is not None:
        try:
            expected_repo_norm = parse_expected_repo(expected_repo)
        except ValueError as exc:
            return HARD_MAX_CONCURRENT_OPEN, (), [str(exc)]

    if not isinstance(raw_doc, dict):
        return HARD_MAX_CONCURRENT_OPEN, (), ["policy/exceptions.json root must be a JSON object"]

    raw_sv = raw_doc.get("schema_version")
    if not _is_strict_int(raw_sv) or raw_sv != SCHEMA_VERSION:
        violations.append(f"schema_version must be integer {SCHEMA_VERSION}, got {raw_sv!r}")

    raw_cap = raw_doc.get("max_concurrent_open", HARD_MAX_CONCURRENT_OPEN)
    if not _is_strict_int(raw_cap) or raw_cap < 1 or raw_cap > HARD_MAX_CONCURRENT_OPEN:
        violations.append(
            f"max_concurrent_open must be integer in 1..{HARD_MAX_CONCURRENT_OPEN}, got {raw_cap!r}"
        )
        effective_cap = HARD_MAX_CONCURRENT_OPEN
    else:
        effective_cap = int(raw_cap)

    raw_items = raw_doc.get("exceptions")
    if not isinstance(raw_items, list):
        violations.append("exceptions must be a JSON list")
        return effective_cap, (), violations

    required_fields = (
        REQUIRED_FIELDS
        if require_tracking_issue
        else tuple(field for field in REQUIRED_FIELDS if field != "tracking_issue")
    )

    parsed: list[PolicyException] = []
    seen_ids: set[str] = set()
    seen_open_issues: dict[str, str] = {}
    open_items: list[PolicyException] = []

    for idx, entry in enumerate(raw_items):
        prefix = f"exceptions[{idx}]"
        if not isinstance(entry, dict):
            violations.append(f"{prefix} must be an object")
            continue

        missing = [field for field in required_fields if field not in entry]
        if missing:
            detail = ", ".join(missing)
            if "tracking_issue" in missing:
                violations.append(
                    f"{prefix} missing required field(s): {detail} "
                    "(every waiver requires an individual GitHub issue URL in tracking_issue "
                    "with label 'policy-waiver' and a milestone due on expires_at)"
                )
            else:
                violations.append(f"{prefix} missing required field(s): {detail}")
            continue

        exc_id = entry["id"]
        if not isinstance(exc_id, str) or not exc_id.strip():
            violations.append(f"{prefix}.id must be a non-empty string")
            continue
        exc_id = exc_id.strip()
        if exc_id in seen_ids:
            violations.append(f"{prefix}.id {exc_id!r} is duplicated")
            continue
        seen_ids.add(exc_id)

        item_ok = True
        for str_field in ("scope", "check", "reason", "rectification_plan"):
            val = entry[str_field]
            if not isinstance(val, str) or not val.strip():
                violations.append(f"{exc_id}: {str_field} must be a non-empty string")
                item_ok = False

        status = entry["status"]
        if not isinstance(status, str) or status not in VALID_STATUSES:
            violations.append(
                f"{exc_id}: status {status!r} must be one of {sorted(VALID_STATUSES)}"
            )
            item_ok = False

        tracking_issue_canonical = ""
        if "tracking_issue" in entry or require_tracking_issue:
            raw_issue = entry.get("tracking_issue")
            try:
                owner, repo, number, tracking_issue_canonical = parse_tracking_issue_url(raw_issue)
            except ValueError as exc:
                violations.append(
                    f"{exc_id}: tracking_issue ({raw_issue!r}) {exc}; "
                    "file an individual GitHub issue with label 'policy-waiver' and a milestone due on expires_at"
                )
                item_ok = False
            else:
                issue_repo = f"{owner}/{repo}"
                if (
                    expected_repo_norm is not None
                    and issue_repo.lower() != expected_repo_norm.lower()
                ):
                    violations.append(
                        f"{exc_id}: tracking_issue repository {issue_repo!r} != expected {expected_repo_norm!r}"
                    )
                    item_ok = False
                norm_issue_key = f"https://github.com/{owner.lower()}/{repo.lower()}/issues/{number}"
                if status == "open":
                    prior_id = seen_open_issues.get(norm_issue_key)
                    if prior_id is not None:
                        violations.append(
                            f"{exc_id}: open waivers require individual GitHub issues; "
                            f"tracking_issue {tracking_issue_canonical!r} is already used by {prior_id}"
                        )
                        item_ok = False
                    else:
                        seen_open_issues[norm_issue_key] = exc_id

        owner_notified = entry["owner_notified"]
        if type(owner_notified) is not bool:
            violations.append(f"{exc_id}: owner_notified must be a boolean")
            item_ok = False
        elif status == "open" and owner_notified is not True:
            violations.append(f"{exc_id}: open exception requires owner_notified == true")
            item_ok = False

        created_dt: datetime | None = None
        expires_dt: datetime | None = None
        try:
            created_dt = parse_utc_timestamp(entry["created_at"], f"{exc_id}.created_at")
        except ValueError as exc:
            violations.append(str(exc))
            item_ok = False
        try:
            expires_dt = parse_utc_timestamp(entry["expires_at"], f"{exc_id}.expires_at")
        except ValueError as exc:
            violations.append(str(exc))
            item_ok = False

        if created_dt is not None and expires_dt is not None:
            if expires_dt < created_dt:
                violations.append(
                    f"{exc_id}: expires_at ({_format_utc(expires_dt)}) precedes created_at ({_format_utc(created_dt)})"
                )
                item_ok = False
            elif expires_dt - created_dt > MAX_DURATION:
                violations.append(
                    f"{exc_id}: duration exceeds strict 14-day maximum "
                    f"({_format_utc(created_dt)} -> {_format_utc(expires_dt)})"
                )
                item_ok = False

            if enforce_expiry and status == "open" and current_now > expires_dt:
                violations.append(
                    f"{exc_id}: open exception expired at {_format_utc(expires_dt)} "
                    f"(now={_format_utc(current_now)})"
                )
                item_ok = False

        if item_ok and created_dt is not None and expires_dt is not None:
            item = PolicyException(
                id=exc_id,
                scope=str(entry["scope"]).strip(),
                check=str(entry["check"]).strip(),
                reason=str(entry["reason"]).strip(),
                owner_notified=bool(owner_notified),
                created_at=created_dt,
                expires_at=expires_dt,
                rectification_plan=str(entry["rectification_plan"]).strip(),
                status=str(status),
                tracking_issue=tracking_issue_canonical,
            )
            parsed.append(item)
            if item.status == "open":
                open_items.append(item)

    if len(open_items) > effective_cap:
        open_ids = ", ".join(item.id for item in open_items)
        violations.append(
            f"open exception count {len(open_items)} exceeds max_concurrent_open ({effective_cap}): {open_ids}"
        )

    return effective_cap, tuple(parsed), violations


def _find_symlink_component(anchor: Path, rel_path: Path) -> Path | None:
    cur = anchor
    for part in rel_path.parts:
        if part in {"", "."}:
            continue
        cur = cur / part
        if is_link_or_junction(cur):
            return cur
    return None


def _match_repo_root(abs_ledger: Path, repo_root: Path) -> tuple[Path, Path, Path] | None:
    logical_root = Path(os.path.abspath(repo_root))
    try:
        resolved_root = repo_root.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"unable to resolve --repo-root {repo_root}: {exc}") from exc

    if abs_ledger.is_relative_to(logical_root):
        return resolved_root, logical_root, abs_ledger.relative_to(logical_root)
    if abs_ledger.is_relative_to(resolved_root):
        return resolved_root, resolved_root, abs_ledger.relative_to(resolved_root)
    for cand in reversed(abs_ledger.parents):
        if is_link_or_junction(cand):
            continue
        try:
            cand_resolved = cand.resolve()
        except (OSError, RuntimeError):
            continue
        if cand_resolved == resolved_root:
            return resolved_root, cand, abs_ledger.relative_to(cand)
    return None


def _resolve_repo_relative_ledger(ledger_path: Path, repo_root: Path) -> tuple[Path, str]:
    if ".." in ledger_path.parts:
        raise ValueError(f"exceptions ledger path must not contain '..': {ledger_path}")
    abs_ledger = Path(os.path.abspath(ledger_path))
    matched = _match_repo_root(abs_ledger, repo_root)
    if matched is None:
        try:
            resolved_root = repo_root.resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"unable to resolve --repo-root {repo_root}: {exc}") from exc
        raise ValueError(f"ledger {ledger_path} must reside inside --repo-root {resolved_root}")
    resolved_root, base, rel = matched
    if not rel.parts:
        raise ValueError(f"ledger {ledger_path} must reside inside --repo-root {resolved_root}")
    bad = _find_symlink_component(base, rel)
    if bad is not None:
        raise ValueError(
            f"exceptions ledger must not traverse a symlink or junction ({bad}): {ledger_path}"
        )
    try:
        resolved_ledger = ledger_path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"unable to resolve ledger path {ledger_path}: {exc}") from exc
    if not resolved_ledger.is_relative_to(resolved_root):
        raise ValueError(f"ledger {ledger_path} must reside inside --repo-root {resolved_root}")
    return resolved_root, rel.as_posix()


def _check_ledger_path_symlinks(path: Path) -> None:
    if ".." in path.parts:
        raise ValueError(f"exceptions ledger path must not contain '..': {path}")
    if is_link_or_junction(path):
        raise ValueError(f"exceptions ledger must not be a symlink or junction: {path}")

    abs_path = Path(os.path.abspath(path if path.is_absolute() else (Path.cwd() / path)))
    if is_link_or_junction(abs_path):
        raise ValueError(f"exceptions ledger must not be a symlink or junction: {path}")

    anchors: list[Path] = []
    for base_dir in (Path.cwd(), Path(tempfile.gettempdir()), Path(__file__).resolve().parents[2]):
        logical_base = Path(os.path.abspath(base_dir))
        try:
            resolved_base = base_dir.resolve()
        except (OSError, RuntimeError):
            resolved_base = logical_base
        for cand in (logical_base, resolved_base):
            if cand.parent != cand and cand not in anchors:
                anchors.append(cand)

    check_base: Path | None = None
    for anchor in sorted(anchors, key=lambda p: len(p.parts), reverse=True):
        if abs_path == anchor or abs_path.is_relative_to(anchor):
            check_base = anchor
            break

    if check_base is not None:
        rel_path = abs_path.relative_to(check_base)
        bad = _find_symlink_component(check_base, rel_path)
        if bad is not None:
            raise ValueError(
                f"exceptions ledger must not traverse a symlink or junction ({bad}): {path}"
            )


def validate_exceptions_bytes(
    raw_bytes: bytes,
    *,
    source_label: str = "policy/exceptions.json",
) -> object:
    try:
        return json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid exceptions ledger JSON in {source_label}: {exc}") from exc


def load_ledger_file(path: Path) -> object:
    _check_ledger_path_symlinks(path)
    if not path.is_file():
        raise FileNotFoundError(f"missing exceptions ledger: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid exceptions ledger JSON in {path}: {exc}") from exc


def format_operator_notice(
    exc: PolicyException,
    *,
    kind: str = "ACTIVE WAIVER",
    previous_expires_at: datetime | None = None,
) -> str:
    extra = (
        f" (extended from {_format_utc(previous_expires_at)})"
        if previous_expires_at is not None
        else ""
    )
    issue_part = f" | issue={exc.tracking_issue}" if exc.tracking_issue else ""
    return (
        f"[{kind}] {exc.id} | scope={exc.scope} | check={exc.check} | "
        f"expires={_format_utc(exc.expires_at)}{extra}{issue_part} | owner_notified={exc.owner_notified} | "
        f"reason={exc.reason} | plan={exc.rectification_plan}"
    )


def diff_exceptions(
    base_items: Sequence[PolicyException],
    cur_items: Sequence[PolicyException],
) -> ExceptionDiffResult:
    base_by_id = {item.id: item for item in base_items}
    cur_by_id = {item.id: item for item in cur_items}

    added_open: list[PolicyException] = []
    reopened: list[PolicyException] = []
    extended: list[tuple[PolicyException, datetime]] = []
    broadened: list[PolicyException] = []
    closed_or_removed: list[str] = []

    for exc_id, cur in sorted(cur_by_id.items()):
        prev = base_by_id.get(exc_id)
        if prev is None:
            if cur.status == "open":
                added_open.append(cur)
            continue
        if prev.status != "open" and cur.status == "open":
            reopened.append(cur)
            continue
        if cur.status == "open":
            if cur.expires_at > prev.expires_at:
                extended.append((cur, prev.expires_at))
            if cur.scope != prev.scope or cur.check != prev.check:
                broadened.append(cur)

    for exc_id, prev in sorted(base_by_id.items()):
        cur = cur_by_id.get(exc_id)
        if cur is None or (prev.status == "open" and cur.status != "open"):
            closed_or_removed.append(exc_id)

    return ExceptionDiffResult(
        added_open=tuple(added_open),
        reopened=tuple(reopened),
        extended=tuple(extended),
        broadened=tuple(broadened),
        closed_or_removed=tuple(closed_or_removed),
    )


def _read_git_base_ledger(repo_root: Path, base_ref: str, rel_path: str) -> object | None:
    probe = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", f"{base_ref}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        raise ValueError(f"invalid --base-ref {base_ref!r}: {probe.stderr.strip()}")
    ls_proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-tree", base_ref, "--", rel_path],
        capture_output=True,
        text=True,
        check=False,
    )
    if ls_proc.returncode != 0:
        raise ValueError(
            f"failed inspecting base ref {base_ref}:{rel_path}: {ls_proc.stderr.strip()}"
        )
    if not ls_proc.stdout.strip():
        return None
    show = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{base_ref}:{rel_path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if show.returncode != 0:
        raise ValueError(
            f"failed reading base exceptions ledger at {base_ref}:{rel_path}: {show.stderr.strip()}"
        )
    try:
        return json.loads(show.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid base exceptions JSON at {base_ref}:{rel_path}: {exc}") from exc


def _fetch_github_issue(
    owner: str,
    repo: str,
    number: int,
    *,
    api_url: str,
    token: str,
    timeout: int = GITHUB_API_TIMEOUT_SECONDS,
) -> object:
    validated_api_url = validate_github_api_url(api_url)
    endpoint = f"{validated_api_url}/repos/{owner}/{repo}/issues/{number}"
    req = urllib.request.Request(
        endpoint,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agystack-policy-exceptions",
        },
        method="GET",
    )
    try:
        with urlopen_no_redirect(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if isinstance(status, int) and 300 <= status < 400:
                raise ValueError(
                    f"GitHub API HTTP {status} redirect refused fetching {owner}/{repo}#{number}"
                )
            raw_body = resp.read()
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            raise ValueError(
                f"GitHub API HTTP {exc.code} redirect refused fetching {owner}/{repo}#{number} "
                "(transferred or redirected issues must be updated in policy/exceptions.json)"
            ) from exc
        raise ValueError(f"GitHub API HTTP {exc.code} fetching {owner}/{repo}#{number}") from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise ValueError(f"GitHub API request failed fetching {owner}/{repo}#{number}: {exc}") from exc
    try:
        return json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"GitHub API returned invalid JSON for {owner}/{repo}#{number}: {exc}"
        ) from exc


def verify_open_waiver_issues(
    open_items: Sequence[PolicyException],
    *,
    required_label: str = DEFAULT_REQUIRED_LABEL,
    github_api_url: str = DEFAULT_GITHUB_API_URL,
    github_token: str | None = None,
    issue_fetcher: IssueFetcher | None = None,
) -> tuple[tuple[VerifiedIssueInfo, ...], list[str]]:
    violations: list[str] = []
    verified: list[VerifiedIssueInfo] = []

    clean_label = required_label.strip()
    if not clean_label:
        return (), ["--required-label must be a non-empty string"]

    fetcher = issue_fetcher
    if fetcher is None:
        try:
            validated_api_url = validate_github_api_url(github_api_url)
        except ValueError as exc:
            return (), [str(exc)]
        resolved_token = (
            github_token
            if github_token is not None
            else (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "")
        ).strip()
        if not resolved_token:
            return (), [
                "--verify-github-issues requires GH_TOKEN or GITHUB_TOKEN with issues:read permission"
            ]

        def _default_fetcher(owner: str, repo: str, number: int) -> object:
            return _fetch_github_issue(
                owner,
                repo,
                number,
                api_url=validated_api_url,
                token=resolved_token,
            )

        fetcher = _default_fetcher

    for exc in open_items:
        try:
            owner, repo, number, canonical_url = parse_tracking_issue_url(exc.tracking_issue)
        except ValueError as err:
            violations.append(f"{exc.id}: invalid tracking_issue ({exc.tracking_issue!r}): {err}")
            continue

        try:
            payload = fetcher(owner, repo, number)
        except Exception as err:  # noqa: BLE001
            violations.append(f"{exc.id}: failed verifying {canonical_url}: {err}")
            continue

        if not isinstance(payload, dict):
            violations.append(f"{exc.id}: GitHub API payload for {canonical_url} must be a JSON object")
            continue

        if "pull_request" in payload:
            violations.append(
                f"{exc.id}: tracking_issue {canonical_url} is a Pull Request, not a GitHub Issue"
            )
            continue

        item_ok = True
        raw_num = payload.get("number")
        if not _is_strict_int(raw_num) or raw_num != number:
            violations.append(
                f"{exc.id}: tracking_issue {canonical_url} returned mismatched issue number {raw_num!r}"
            )
            item_ok = False

        raw_html_url = payload.get("html_url")
        if not isinstance(raw_html_url, str) or raw_html_url.strip().lower() != canonical_url.lower():
            violations.append(
                f"{exc.id}: tracking_issue {canonical_url} resolved to different URL {raw_html_url!r} "
                "(transferred or redirected issues must be updated in policy/exceptions.json)"
            )
            item_ok = False

        state = payload.get("state")
        if state != "open":
            violations.append(
                f"{exc.id}: tracking_issue {canonical_url} has state {state!r}, expected 'open'"
            )
            item_ok = False

        raw_labels = payload.get("labels")
        label_names: list[str] = []
        if isinstance(raw_labels, list):
            for lbl in raw_labels:
                if isinstance(lbl, dict) and isinstance(lbl.get("name"), str):
                    label_names.append(lbl["name"])
                elif isinstance(lbl, str):
                    label_names.append(lbl)
        if clean_label not in label_names:
            violations.append(
                f"{exc.id}: tracking_issue {canonical_url} is missing required label {clean_label!r} "
                f"(found: {label_names})"
            )
            item_ok = False

        milestone = payload.get("milestone")
        milestone_title = ""
        milestone_due_on = ""
        if not isinstance(milestone, dict):
            violations.append(
                f"{exc.id}: tracking_issue {canonical_url} must be assigned to an open milestone "
                f"due on {exc.expires_at.date().isoformat()}"
            )
            item_ok = False
        else:
            milestone_title = str(milestone.get("title") or "").strip()
            ms_state = milestone.get("state")
            if ms_state != "open":
                violations.append(
                    f"{exc.id}: tracking_issue {canonical_url} milestone {milestone_title!r} "
                    f"has state {ms_state!r}, expected 'open'"
                )
                item_ok = False
            raw_due = milestone.get("due_on")
            try:
                due_dt = parse_utc_timestamp(raw_due, f"{exc.id}.milestone.due_on")
            except ValueError as err:
                violations.append(
                    f"{exc.id}: tracking_issue {canonical_url} milestone missing valid due_on ({err})"
                )
                item_ok = False
            else:
                milestone_due_on = _format_utc(due_dt)
                if due_dt.date() != exc.expires_at.date():
                    violations.append(
                        f"{exc.id}: tracking_issue {canonical_url} milestone due date "
                        f"{due_dt.date().isoformat()} != waiver expires_at date "
                        f"{exc.expires_at.date().isoformat()}"
                    )
                    item_ok = False

        if item_ok:
            verified.append(
                VerifiedIssueInfo(
                    exception_id=exc.id,
                    tracking_issue=canonical_url,
                    repo=f"{owner}/{repo}",
                    number=number,
                    state=str(state),
                    milestone_title=milestone_title,
                    milestone_due_on=milestone_due_on,
                    labels=tuple(sorted(set(label_names))),
                )
            )

    return tuple(verified), violations


def evaluate_ledger(
    ledger_path: Path,
    *,
    now: datetime | None = None,
    base_ref: str | None = None,
    repo_root: Path | None = None,
    approved: bool = False,
    allow_initial_ledger: bool = False,
    verify_id: str | None = None,
    expected_check: str | None = None,
    expected_scope: str | None = None,
    expected_repo: str | None = None,
    verify_github_issues: bool = False,
    required_label: str = DEFAULT_REQUIRED_LABEL,
    github_api_url: str = DEFAULT_GITHUB_API_URL,
    github_token: str | None = None,
    issue_fetcher: IssueFetcher | None = None,
    staged: bool = False,
    staged_index: StagedIndexSnapshot | None = None,
) -> LedgerEvaluation:
    current_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    violations: list[str] = []

    use_staged = staged or staged_index is not None
    resolved_root: Path | None = None
    rel_posix: str | None = None
    effective_root = (
        repo_root
        if repo_root is not None
        else (
            Path(__file__).resolve().parents[2]
            if (base_ref is not None or use_staged)
            else None
        )
    )
    if use_staged:
        assert effective_root is not None
        try:
            resolved_root = effective_root.resolve()
        except (OSError, RuntimeError) as exc:
            return LedgerEvaluation(
                now=current_now,
                max_concurrent_open=HARD_MAX_CONCURRENT_OPEN,
                exceptions=(),
                open_exceptions=(),
                violations=(f"unable to resolve --repo-root {effective_root}: {exc}",),
                diff=None,
                operator_notices=(),
            )
        if ".." in ledger_path.parts:
            return LedgerEvaluation(
                now=current_now,
                max_concurrent_open=HARD_MAX_CONCURRENT_OPEN,
                exceptions=(),
                open_exceptions=(),
                violations=(f"exceptions ledger path must not contain '..': {ledger_path}",),
                diff=None,
                operator_notices=(),
            )
        if not ledger_path.is_absolute():
            rel_posix = ledger_path.as_posix().lstrip("./")
        else:
            try:
                matched = _match_repo_root(Path(os.path.abspath(ledger_path)), effective_root)
            except ValueError as exc:
                return LedgerEvaluation(
                    now=current_now,
                    max_concurrent_open=HARD_MAX_CONCURRENT_OPEN,
                    exceptions=(),
                    open_exceptions=(),
                    violations=(str(exc),),
                    diff=None,
                    operator_notices=(),
                )
            if matched is None:
                return LedgerEvaluation(
                    now=current_now,
                    max_concurrent_open=HARD_MAX_CONCURRENT_OPEN,
                    exceptions=(),
                    open_exceptions=(),
                    violations=(f"ledger {ledger_path} must reside inside --repo-root {resolved_root}",),
                    diff=None,
                    operator_notices=(),
                )
            rel_posix = matched[2].as_posix()
        if not rel_posix or rel_posix == ".":
            return LedgerEvaluation(
                now=current_now,
                max_concurrent_open=HARD_MAX_CONCURRENT_OPEN,
                exceptions=(),
                open_exceptions=(),
                violations=(f"ledger {ledger_path} must reside inside --repo-root {resolved_root}",),
                diff=None,
                operator_notices=(),
            )
        ctx: contextlib.AbstractContextManager[StagedIndexSnapshot] = (
            contextlib.nullcontext(staged_index)
            if staged_index is not None
            else StagedIndexSnapshot.from_repo(resolved_root)
        )
        try:
            with ctx as active_index:
                if active_index.is_staged_symlink(rel_posix):
                    raise ValueError(
                        f"exceptions ledger must not be or traverse a staged symlink: {rel_posix}"
                    )
                raw_bytes = active_index.read_blob(rel_posix)
                if raw_bytes is None:
                    raise FileNotFoundError(f"missing staged exceptions ledger: {rel_posix}")
                raw_doc = validate_exceptions_bytes(raw_bytes, source_label=rel_posix)
        except (FileNotFoundError, RuntimeError, ValueError) as exc:
            return LedgerEvaluation(
                now=current_now,
                max_concurrent_open=HARD_MAX_CONCURRENT_OPEN,
                exceptions=(),
                open_exceptions=(),
                violations=(str(exc),),
                diff=None,
                operator_notices=(),
            )
    else:
        if effective_root is not None:
            try:
                abs_ledger = Path(os.path.abspath(ledger_path))
                if base_ref is not None or _match_repo_root(abs_ledger, effective_root) is not None:
                    resolved_root, rel_posix = _resolve_repo_relative_ledger(
                        ledger_path, effective_root
                    )
            except ValueError as exc:
                return LedgerEvaluation(
                    now=current_now,
                    max_concurrent_open=HARD_MAX_CONCURRENT_OPEN,
                    exceptions=(),
                    open_exceptions=(),
                    violations=(str(exc),),
                    diff=None,
                    operator_notices=(),
                )

        try:
            raw_doc = load_ledger_file(ledger_path)
        except (FileNotFoundError, ValueError) as exc:
            return LedgerEvaluation(
                now=current_now,
                max_concurrent_open=HARD_MAX_CONCURRENT_OPEN,
                exceptions=(),
                open_exceptions=(),
                violations=(str(exc),),
                diff=None,
                operator_notices=(),
            )

    cap, items, schema_violations = validate_ledger_data(
        raw_doc,
        now=current_now,
        require_tracking_issue=True,
        expected_repo=expected_repo,
    )
    violations.extend(schema_violations)
    open_items = tuple(item for item in items if item.status == "open")
    notices: list[str] = [format_operator_notice(item) for item in open_items]

    diff_result: ExceptionDiffResult | None = None
    if base_ref is not None:
        assert resolved_root is not None and rel_posix is not None
        try:
            base_raw = _read_git_base_ledger(resolved_root, base_ref, rel_posix)
        except ValueError as exc:
            violations.append(str(exc))
        else:
            is_initial_ledger = base_raw is None
            if base_raw is None:
                base_items: tuple[PolicyException, ...] = ()
            else:
                _, base_items, base_errs = validate_ledger_data(
                    base_raw,
                    now=current_now,
                    enforce_expiry=False,
                    require_tracking_issue=False,
                )
                if base_errs:
                    notices.extend(
                        f"[BASE LEDGER CORRUPT] base({base_ref}): {err}" for err in base_errs
                    )
                    base_items = ()
            diff_result = diff_exceptions(base_items, items)
            if diff_result.requires_human_approval:
                for item in diff_result.added_open:
                    notices.append(format_operator_notice(item, kind="NEW OPEN WAIVER"))
                for item in diff_result.reopened:
                    notices.append(format_operator_notice(item, kind="REOPENED WAIVER"))
                for item, prev_exp in diff_result.extended:
                    notices.append(
                        format_operator_notice(
                            item,
                            kind="EXTENDED WAIVER",
                            previous_expires_at=prev_exp,
                        )
                    )
                for item in diff_result.broadened:
                    notices.append(format_operator_notice(item, kind="BROADENED WAIVER"))
                if not approved and not (allow_initial_ledger and is_initial_ledger):
                    changed_ids = sorted(
                        {
                            *(e.id for e in diff_result.added_open),
                            *(e.id for e in diff_result.reopened),
                            *(e.id for e, _ in diff_result.extended),
                            *(e.id for e in diff_result.broadened),
                        }
                    )
                    violations.append(
                        f"new or extended open waiver(s) require explicit human approval (--approved): "
                        f"{', '.join(changed_ids)}"
                    )

    if verify_id is not None:
        matched = next((item for item in open_items if item.id == verify_id), None)
        if matched is None:
            violations.append(
                f"no active unexpired open exception matching id {verify_id!r}"
            )
        else:
            if expected_check is not None and matched.check != expected_check:
                violations.append(
                    f"exception {verify_id!r} check {matched.check!r} != expected {expected_check!r}"
                )
            if expected_scope is not None and matched.scope != expected_scope:
                violations.append(
                    f"exception {verify_id!r} scope {matched.scope!r} != expected {expected_scope!r}"
                )

    github_issues_verified = False
    verified_issues: tuple[VerifiedIssueInfo, ...] = ()
    if verify_github_issues:
        verified_issues, issue_violations = verify_open_waiver_issues(
            open_items,
            required_label=required_label,
            github_api_url=github_api_url,
            github_token=github_token,
            issue_fetcher=issue_fetcher,
        )
        violations.extend(issue_violations)
        github_issues_verified = not violations

    return LedgerEvaluation(
        now=current_now,
        max_concurrent_open=cap,
        exceptions=items,
        open_exceptions=open_items,
        violations=tuple(violations),
        diff=diff_result,
        operator_notices=tuple(dict.fromkeys(notices)),
        github_issues_verified=github_issues_verified,
        verified_issues=verified_issues,
    )


def find_matching_open_exception(
    ledger_path: Path,
    *,
    now: datetime | None = None,
    checks: Sequence[str] = (),
    scopes: Sequence[str] = (),
) -> tuple[PolicyException | None, list[str]]:
    evaluation = evaluate_ledger(ledger_path, now=now)
    if not evaluation.ok:
        return None, list(evaluation.violations)
    check_set = set(checks)
    scope_set = set(scopes)
    for item in evaluation.open_exceptions:
        check_ok = (not check_set) or (item.check in check_set)
        scope_ok = (not scope_set) or (item.scope in scope_set)
        if check_ok and scope_ok:
            return item, []
    return None, []


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate FAA MEL-style policy/exceptions.json ledger."
    )
    parser.add_argument(
        "--file",
        type=Path,
        default=Path("policy/exceptions.json"),
        help="Path to policy/exceptions.json.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[2],
        help="Repository root for --base-ref and --staged lookups.",
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Validate staged git index blob for policy/exceptions.json.",
    )
    parser.add_argument(
        "--now",
        default=None,
        help="Deterministic UTC ISO-8601 timestamp (e.g. 2026-12-17T00:00:00Z).",
    )
    parser.add_argument(
        "--base-ref",
        default=None,
        help="Git ref to detect newly added or extended open waivers.",
    )
    parser.add_argument(
        "--approved",
        action="store_true",
        help="Acknowledge human approval for new/extended waivers detected by --base-ref.",
    )
    parser.add_argument(
        "--allow-initial-ledger",
        action="store_true",
        help="Allow new open waivers without --approved when the ledger did not exist on --base-ref.",
    )
    parser.add_argument(
        "--verify-id",
        default=None,
        help="Verify that an active unexpired open waiver with this ID exists.",
    )
    parser.add_argument(
        "--expected-check",
        default=None,
        help="Expected check name when using --verify-id.",
    )
    parser.add_argument(
        "--expected-scope",
        default=None,
        help="Expected scope when using --verify-id.",
    )
    parser.add_argument(
        "--expected-repo",
        default=None,
        help="Optional '<owner>/<repo>' that every tracking_issue URL must belong to.",
    )
    parser.add_argument(
        "--verify-github-issues",
        action="store_true",
        help="Verify open waiver tracking_issue metadata live via GitHub REST API (open state, label, milestone due date).",
    )
    parser.add_argument(
        "--required-label",
        default=DEFAULT_REQUIRED_LABEL,
        help=f"Required GitHub issue label for --verify-github-issues (default: {DEFAULT_REQUIRED_LABEL!r}).",
    )
    parser.add_argument(
        "--github-api-url",
        default=os.environ.get("GITHUB_API_URL", DEFAULT_GITHUB_API_URL),
        help=f"GitHub REST API base URL for --verify-github-issues (default: {DEFAULT_GITHUB_API_URL}).",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        parsed_now = (
            parse_utc_timestamp(args.now, "--now")
            if args.now is not None
            else datetime.now(timezone.utc)
        )
    except ValueError as exc:
        sys.stderr.write(f"policy_exceptions error: {exc}\n")
        return 2

    evaluation = evaluate_ledger(
        args.file,
        now=parsed_now,
        base_ref=args.base_ref,
        repo_root=args.repo_root,
        approved=bool(args.approved),
        allow_initial_ledger=bool(args.allow_initial_ledger),
        verify_id=args.verify_id,
        expected_check=args.expected_check,
        expected_scope=args.expected_scope,
        expected_repo=args.expected_repo,
        verify_github_issues=bool(args.verify_github_issues),
        required_label=args.required_label,
        github_api_url=args.github_api_url,
        staged=bool(args.staged),
    )
    if args.json_output:
        sys.stdout.write(json.dumps(evaluation.to_dict(), indent=2) + "\n")
    else:
        status = "PASS" if evaluation.ok else "FAIL"
        sys.stdout.write(
            f"[{status}] policy_exceptions: open={len(evaluation.open_exceptions)}/"
            f"{evaluation.max_concurrent_open} total={len(evaluation.exceptions)}\n"
        )
        for notice in evaluation.operator_notices:
            sys.stdout.write(f"  {notice}\n")
        for violation in evaluation.violations:
            sys.stderr.write(f"  - {violation}\n")
    return 0 if evaluation.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
