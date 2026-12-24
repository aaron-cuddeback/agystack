#!/usr/bin/env python3
"""Continuous dual-upstream sync engine for aaron-cuddeback/agystack.

Tracks both jtaroreh/agystack (upstream fork parent) and cursor/plugins (pstack
upstream subdirectory) via .agystack-sync/manifest.json. Zero external deps.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

_SCRIPTS_DIR_PATH = Path(__file__).resolve().parent
_SCRIPTS_DIR = str(_SCRIPTS_DIR_PATH)
for _mod_name in ("_git_sync_common",):
    _loaded = sys.modules.get(_mod_name)
    if _loaded is not None:
        _loaded_file = getattr(_loaded, "__file__", None)
        _same_dir = False
        if isinstance(_loaded_file, str) and bool(_loaded_file):
            try:
                _same_dir = Path(_loaded_file).resolve().parent == _SCRIPTS_DIR_PATH
            except (OSError, ValueError):
                _same_dir = False
        if not _same_dir:
            sys.modules.pop(_mod_name, None)
if _SCRIPTS_DIR in sys.path:
    sys.path.remove(_SCRIPTS_DIR)
sys.path.insert(0, _SCRIPTS_DIR)

from _git_sync_common import TRAILER_COMMIT_RE as _TRAILER_COMMIT_RE, run_git, shas_match as _shas_match

FORK_ONLY_PATHS = (
    ".agystack-sync/",
    "scripts/upstream_sync.py",
    "scripts/check_upstream_purity.py",
    "scripts/_git_sync_common.py",
    "scripts/_purity_git_objects.py",
    "scripts/_purity_markdown_checks.py",
    "scripts/_purity_model_overlay.py",
    ".github/workflows/upstream-sync.yml",
    "tests/test_upstream_sync.py",
    "tests/test_upstream_purity.py",
)

SYNC_COMMIT_PREFIX = "chore(sync): reconcile manifest"
DEFAULT_MANIFEST_REL = ".agystack-sync/manifest.json"
DEFAULT_AGYSTACK_REF = "upstream/main"
DEFAULT_PSTACK_REF = "HEAD"

_NORMALIZATION_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"pstack-models\.mdc"), "agystack-models.md"),
    (re.compile(r"/setup-pstack\b"), "/setup-agystack"),
    (re.compile(r"\bsetup-pstack\b"), "setup-agystack"),
    (re.compile(r"/poteto-help\b"), "/agystack-help"),
    (re.compile(r"\bpoteto-help\b"), "agystack-help"),
    (re.compile(r"\.cursor/rules\b"), ".agents/rules"),
    (re.compile(r"\.cursor/skills\b"), ".agents/skills"),
    (re.compile(r"~/\.cursor/plugins/"), "~/.gemini/config/plugins/"),
    (re.compile(r"\bpstack\b"), "agystack"),
)

_PR_REF_RE = re.compile(r"#(\d+)")
_SUBJECT_PR_RE = re.compile(r"\(#(\d+)\)\s*$")
_TRAILER_PR_LINE_RE = re.compile(r"^\s*Upstream-Pstack-PR:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_PULL_URL_PR_RE = re.compile(r"\bpull/(\d+)\b", re.IGNORECASE)
_BARE_INT_RE = re.compile(r"^\s*(\d+)\b")
_UPSTREAM_CONTEXT_PR_GROUP_RE = re.compile(
    r"\b(?:pstack|cursor/plugins)\b"
    r"(?:\s+PRs?\s*:?\s*#?|\s*:\s*#|\s*#)"
    r"\d+\b"
    r"(?:\s*(?:,|/|&|\band\b)\s*#\d+\b)*",
    re.IGNORECASE,
)
_CURSOR_PLUGINS_PULL_RE = re.compile(r"\bcursor/plugins/pull/(\d+)\b", re.IGNORECASE)
_HEX_TOKEN_RE = re.compile(r"\b([0-9a-fA-F]{7,40})\b")


class SyncError(RuntimeError):
    """Raised on actionable git, manifest, or hygiene errors."""


def is_fork_only_path(rel_path: str) -> bool:
    """Return True if rel_path belongs to fork-only infrastructure."""
    normalized = rel_path.strip()
    while normalized.startswith("./"):
        normalized = normalized.removeprefix("./")
    for pattern in FORK_ONLY_PATHS:
        if pattern.endswith("/"):
            if normalized.startswith(pattern) or normalized == pattern.rstrip("/"):
                return True
        elif normalized == pattern:
            return True
    return False


def normalize_pstack_text(text: str) -> str:
    """Apply minimal mechanical pstack -> agystack / Cursor -> Antigravity normalization."""
    result = text
    for pattern, replacement in _NORMALIZATION_RULES:
        result = pattern.sub(replacement, result)
    return result


def _run_git(
    repo: Path,
    args: Sequence[str],
    *,
    check: bool = True,
    extra_config: Sequence[str] = (),
) -> subprocess.CompletedProcess[str]:
    return run_git(repo, args, check=check, extra_config=extra_config, error_cls=SyncError)


def _resolve_repo_root(manifest_path: Path | None = None, repo_arg: str | None = None) -> Path:
    if repo_arg:
        probe = Path(repo_arg).resolve()
        proc = _run_git(probe, ["rev-parse", "--show-toplevel"])
        return Path(proc.stdout.strip()).resolve()

    candidates: list[Path] = []
    if manifest_path is not None:
        cur = manifest_path.resolve()
        while not cur.exists() and cur.parent != cur:
            cur = cur.parent
        if cur.exists():
            candidates.append(cur if cur.is_dir() else cur.parent)
    candidates.append(Path.cwd().resolve())

    for cand in candidates:
        proc = _run_git(cand, ["rev-parse", "--show-toplevel"], check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            return Path(proc.stdout.strip()).resolve()

    raise SyncError("Could not locate a git repository root.")


def _resolve_manifest_path(manifest_arg: str, repo_arg: str | None = None) -> tuple[Path, Path]:
    raw = Path(manifest_arg)
    if raw.is_absolute():
        manifest_path = raw.resolve()
        repo_root = _resolve_repo_root(manifest_path, repo_arg)
        return repo_root, manifest_path

    cwd_candidate = (Path.cwd() / raw).resolve()
    if cwd_candidate.is_file():
        repo_root = _resolve_repo_root(cwd_candidate, repo_arg)
        return repo_root, cwd_candidate

    repo_root = _resolve_repo_root(None, repo_arg)
    repo_candidate = (repo_root / raw).resolve()
    if repo_candidate.is_file():
        return repo_root, repo_candidate

    return repo_root, cwd_candidate


def _load_manifest(manifest_path: Path) -> dict[str, Any]:
    if not manifest_path.is_file():
        raise SyncError(f"Manifest file not found: {manifest_path}")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SyncError(f"Invalid JSON in manifest {manifest_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SyncError(f"Manifest root must be a JSON object: {manifest_path}")
    for key in ("agystack_sha", "pstack_sha"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise SyncError(f"Manifest missing required non-empty string {key!r}")
    return data


def _serialize_manifest(manifest: dict[str, Any]) -> str:
    return json.dumps(manifest, indent=2) + "\n"


def _rev_parse(repo: Path, ref: str) -> str:
    proc = _run_git(repo, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
    return proc.stdout.strip()


def _parse_iso_datetime(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    dt = datetime.fromisoformat(value.strip())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_pr_number(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        match = re.fullmatch(r"#?(\d+)", value.strip())
        if match:
            return int(match.group(1))
    return None


def _is_revert_commit(subject: str) -> bool:
    return subject.lstrip().lower().startswith("revert ")


def _extract_pr_numbers(text: str) -> list[int]:
    seen: set[int] = set()
    ordered: list[int] = []
    for raw in _PR_REF_RE.findall(text):
        num = int(raw)
        if num not in seen:
            seen.add(num)
            ordered.append(num)
    return ordered


def _extract_primary_pr(subject: str, body: str) -> int | None:
    if _is_revert_commit(subject):
        return None
    subject_end = _SUBJECT_PR_RE.search(subject)
    if subject_end:
        return int(subject_end.group(1))
    subject_prs = _extract_pr_numbers(subject)
    if subject_prs:
        return subject_prs[0]
    body_prs = _extract_pr_numbers(body)
    return body_prs[0] if body_prs else None


def _extract_sha_tokens(text: str) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for tok in _TRAILER_COMMIT_RE.findall(text):
        lower = tok.lower()
        if lower not in seen:
            seen.add(lower)
            ordered.append(lower)
    for tok in _HEX_TOKEN_RE.findall(text):
        lower = tok.lower()
        if (len(lower) >= 12 or any(ch.isdigit() for ch in lower)) and lower not in seen:
            seen.add(lower)
            ordered.append(lower)
    return ordered


def _extract_trailers(message: str) -> dict[str, Any]:
    commits: list[str] = []
    seen_commits: set[str] = set()
    for match in _TRAILER_COMMIT_RE.findall(message):
        lower = match.lower()
        if lower not in seen_commits:
            seen_commits.add(lower)
            commits.append(lower)

    prs: list[int] = []
    seen_prs: set[int] = set()
    for line_val in _TRAILER_PR_LINE_RE.findall(message):
        matched_line: list[int] = []
        for match in _PR_REF_RE.findall(line_val):
            matched_line.append(int(match))
        for match in _PULL_URL_PR_RE.findall(line_val):
            matched_line.append(int(match))
        if not matched_line:
            bare = _BARE_INT_RE.match(line_val)
            if bare:
                matched_line.append(int(bare.group(1)))
        for num in matched_line:
            if num not in seen_prs:
                seen_prs.add(num)
                prs.append(num)

    return {"commits": commits, "prs": prs}


def _extract_upstream_pstack_prs(text: str) -> list[int]:
    seen: set[int] = set()
    ordered: list[int] = []

    def _add(num: int) -> None:
        if num not in seen:
            seen.add(num)
            ordered.append(num)

    for num in _extract_trailers(text)["prs"]:
        _add(num)
    for raw in _CURSOR_PLUGINS_PULL_RE.findall(text):
        _add(int(raw))
    for group_match in _UPSTREAM_CONTEXT_PR_GROUP_RE.finditer(text):
        for raw in re.findall(r"\d+", group_match.group(0)):
            _add(int(raw))
    return ordered


def _git_log_commits(
    repo: Path,
    rev_range: str,
    *,
    pathspec: str | None = None,
    no_merges: bool = False,
    not_refs: Sequence[str] = (),
) -> list[dict[str, Any]]:
    args: list[str] = [
        "log",
        "--reverse",
        "--format=%H%x1f%ct%x1f%cI%x1f%s%x1f%b%x1e",
    ]
    if no_merges:
        args.append("--no-merges")
    args.append(rev_range)
    if not_refs:
        args.append("--not")
        args.extend(not_refs)
    if pathspec:
        args.extend(["--", pathspec])

    proc = _run_git(repo, args)
    commits: list[dict[str, Any]] = []
    for record in proc.stdout.split("\x1e"):
        cleaned = record.lstrip("\r\n")
        if not cleaned.strip():
            continue
        parts = cleaned.split("\x1f", 4)
        if len(parts) != 5:
            continue
        sha, ct_raw, ci_raw, subject, body = parts
        body = body.rstrip("\r\n")
        commits.append(
            {
                "sha": sha.strip(),
                "short_sha": sha.strip()[:7],
                "timestamp": int(ct_raw.strip()),
                "committed_at": ci_raw.strip(),
                "subject": subject.strip(),
                "body": body,
                "message": f"{subject.strip()}\n\n{body}".strip() if body else subject.strip(),
            }
        )
    return commits


def _resolve_git_common_dir(repo: Path) -> Path:
    proc = _run_git(repo, ["rev-parse", "--git-common-dir"])
    raw = Path(proc.stdout.strip())
    return raw if raw.is_absolute() else (repo / raw).resolve()


def _resolve_pstack_repo_and_ref(
    repo_root: Path,
    manifest: dict[str, Any],
    pstack_repo_arg: str | None,
    pstack_ref_arg: str,
) -> tuple[Path, str]:
    if pstack_repo_arg:
        pstack_repo = Path(pstack_repo_arg).resolve()
        if not pstack_repo.exists():
            raise SyncError(f"Specified --pstack-repo does not exist: {pstack_repo}")
        _rev_parse(pstack_repo, pstack_ref_arg)
        return pstack_repo, pstack_ref_arg

    remotes = set(_run_git(repo_root, ["remote"]).stdout.split())
    if "pstack" in remotes:
        fetch_proc = _run_git(repo_root, ["fetch", "--prune", "pstack"], check=False)
        candidates = (
            ["pstack/HEAD", "pstack/main", "pstack/master"]
            if pstack_ref_arg == DEFAULT_PSTACK_REF
            else [pstack_ref_arg]
        )
        for cand in candidates:
            probe = _run_git(repo_root, ["rev-parse", "--verify", f"{cand}^{{commit}}"], check=False)
            if probe.returncode == 0:
                if fetch_proc.returncode != 0:
                    print(
                        f"Warning: failed to fetch pstack remote ({fetch_proc.stderr.strip()}); using cached {cand}",
                        file=sys.stderr,
                    )
                return repo_root, cand
        detail = fetch_proc.stderr.strip() or "unable to resolve pstack remote ref"
        raise SyncError(f"Failed to resolve pstack ref via 'pstack' remote: {detail}")

    pstack_upstream = manifest.get("pstack_upstream")
    if not isinstance(pstack_upstream, str) or not pstack_upstream.strip():
        raise SyncError("Manifest missing 'pstack_upstream' and neither --pstack-repo nor 'pstack' remote was found.")

    cache_dir = _resolve_git_common_dir(repo_root) / "agystack-sync-cache" / "pstack.git"
    if not (cache_dir / "HEAD").exists():
        cache_dir.parent.mkdir(parents=True, exist_ok=True)
        clone_proc = subprocess.run(
            ["git", "clone", "--bare", "--filter=blob:none", pstack_upstream, str(cache_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if clone_proc.returncode != 0:
            raise SyncError(f"Failed to clone pstack cache from {pstack_upstream}: {clone_proc.stderr.strip()}")
    else:
        fetch_proc = _run_git(
            cache_dir,
            ["fetch", "--update-head-ok", "--prune", "origin", "+refs/heads/*:refs/heads/*"],
            check=False,
        )
        if fetch_proc.returncode != 0:
            print(
                f"Warning: failed to refresh pstack cache ({fetch_proc.stderr.strip()}); using cached commits",
                file=sys.stderr,
            )

    _rev_parse(cache_dir, pstack_ref_arg)
    return cache_dir, pstack_ref_arg


def detect_drift(
    *,
    manifest_path: Path,
    repo_root: Path,
    agystack_ref: str = DEFAULT_AGYSTACK_REF,
    pstack_repo: str | None = None,
    pstack_ref: str = DEFAULT_PSTACK_REF,
    now: str | None = None,
) -> dict[str, Any]:
    manifest = _load_manifest(manifest_path)
    agystack_sha = _rev_parse(repo_root, manifest["agystack_sha"])
    target_agystack_sha = _rev_parse(repo_root, agystack_ref)
    resolved_pstack_repo, resolved_pstack_ref = _resolve_pstack_repo_and_ref(
        repo_root, manifest, pstack_repo, pstack_ref
    )
    pstack_sha = _rev_parse(resolved_pstack_repo, manifest["pstack_sha"])
    target_pstack_sha = _rev_parse(resolved_pstack_repo, resolved_pstack_ref)
    pstack_subdir = manifest.get("pstack_subdir", "pstack")
    raw_cooldown = manifest.get("cooldown_days", 0)
    cooldown_days: int | float = (
        int(raw_cooldown) if float(raw_cooldown).is_integer() else float(raw_cooldown)
    )
    now_dt = _parse_iso_datetime(now)

    upstream_commits = (
        []
        if agystack_sha == target_agystack_sha
        else _git_log_commits(repo_root, f"{agystack_sha}..{target_agystack_sha}")
    )

    upstream_mentioned_prs: set[int] = set()
    upstream_mentioned_shas: list[str] = []
    new_agystack_commits: list[dict[str, Any]] = []
    for commit in upstream_commits:
        is_revert = _is_revert_commit(commit["subject"])
        prs = [] if is_revert else _extract_upstream_pstack_prs(commit["message"])
        shas = [] if is_revert else _extract_sha_tokens(commit["message"])
        upstream_mentioned_prs.update(prs)
        upstream_mentioned_shas.extend(shas)
        new_agystack_commits.append(
            {
                "sha": commit["sha"],
                "short_sha": commit["short_sha"],
                "subject": commit["subject"],
                "committed_at": commit["committed_at"],
                "prs": prs,
            }
        )

    recorded_shas: list[str] = []
    recorded_prs: set[int] = set()
    for entry in manifest.get("ported_pstack_commits", []):
        if isinstance(entry, str):
            recorded_shas.append(entry)
            continue
        if not isinstance(entry, dict):
            continue
        status = entry.get("status", "ported")
        if status not in ("ported", "absorbed"):
            continue
        entry_sha = entry.get("sha") or entry.get("pstack_sha") or entry.get("commit")
        if isinstance(entry_sha, str) and entry_sha.strip():
            recorded_shas.append(entry_sha.strip())
        entry_pr = _normalize_pr_number(entry.get("pr"))
        if entry_pr is not None:
            recorded_prs.add(entry_pr)

    raw_pstack_commits = (
        []
        if pstack_sha == target_pstack_sha
        else _git_log_commits(
            resolved_pstack_repo,
            f"{pstack_sha}..{target_pstack_sha}",
            pathspec=pstack_subdir,
        )
    )

    pending_pstack_commits: list[dict[str, Any]] = []
    cooling_down_pstack_commits: list[dict[str, Any]] = []
    filtered_pstack_commits: list[dict[str, Any]] = []

    cooldown_delta = timedelta(days=cooldown_days)
    for commit in raw_pstack_commits:
        pr = _extract_primary_pr(commit["subject"], commit["body"])
        all_prs = _extract_pr_numbers(commit["message"])

        filter_reason: str | None = None
        if any(_shas_match(commit["sha"], rec) for rec in recorded_shas) or (
            pr is not None and pr in recorded_prs
        ):
            filter_reason = "manifest"
        elif (pr is not None and pr in upstream_mentioned_prs) or any(
            _shas_match(commit["sha"], up_sha) for up_sha in upstream_mentioned_shas
        ):
            filter_reason = "upstream_agystack"

        item: dict[str, Any] = {
            "sha": commit["sha"],
            "short_sha": commit["short_sha"],
            "pr": pr,
            "prs": all_prs,
            "subject": commit["subject"],
            "committed_at": commit["committed_at"],
        }

        if filter_reason:
            item["filtered_reason"] = filter_reason
            filtered_pstack_commits.append(item)
            continue

        commit_dt = datetime.fromtimestamp(commit["timestamp"], tz=timezone.utc)
        age = now_dt - commit_dt
        if cooldown_days > 0 and age < cooldown_delta:
            item["eligible_at"] = (commit_dt + cooldown_delta).isoformat()
            cooling_down_pstack_commits.append(item)
        else:
            pending_pstack_commits.append(item)

    drift_count = len(new_agystack_commits) + len(pending_pstack_commits)
    return {
        "schema_version": manifest.get("schema_version", 1),
        "agystack_sha": agystack_sha,
        "target_agystack_sha": target_agystack_sha,
        "agystack_ref": agystack_ref,
        "pstack_sha": pstack_sha,
        "target_pstack_sha": target_pstack_sha,
        "pstack_ref": resolved_pstack_ref,
        "pstack_subdir": pstack_subdir,
        "cooldown_days": cooldown_days,
        "now": now_dt.isoformat(),
        "new_agystack_commits": new_agystack_commits,
        "pending_pstack_commits": pending_pstack_commits,
        "cooling_down_pstack_commits": cooling_down_pstack_commits,
        "filtered_pstack_commits": filtered_pstack_commits,
        "drift_count": drift_count,
        "has_drift": drift_count > 0,
    }


def _format_drift_report(report: dict[str, Any]) -> str:
    lines = [
        f"agystack: {report['agystack_sha'][:7]} -> {report['target_agystack_sha'][:7]} "
        f"({len(report['new_agystack_commits'])} new)",
        f"pstack ({report['pstack_subdir']}/): {report['pstack_sha'][:7]} -> {report['target_pstack_sha'][:7]} "
        f"({len(report['pending_pstack_commits'])} pending, "
        f"{len(report['cooling_down_pstack_commits'])} cooling down, "
        f"{len(report['filtered_pstack_commits'])} filtered)",
    ]
    if report["new_agystack_commits"]:
        lines.append("")
        lines.append("New upstream agystack commits:")
        for c in report["new_agystack_commits"]:
            lines.append(f"  - {c['short_sha']} {c['subject']}")
    if report["pending_pstack_commits"]:
        lines.append("")
        lines.append("Pending pstack commits:")
        for c in report["pending_pstack_commits"]:
            pr_tag = f"#{c['pr']}" if c["pr"] is not None else "no-pr"
            lines.append(f"  - {c['short_sha']} ({pr_tag}) {c['subject']}")
    if report["cooling_down_pstack_commits"]:
        lines.append("")
        lines.append(f"Cooling down (cooldown_days={report['cooldown_days']}):")
        for c in report["cooling_down_pstack_commits"]:
            pr_tag = f"#{c['pr']}" if c["pr"] is not None else "no-pr"
            lines.append(f"  - {c['short_sha']} ({pr_tag}) {c['subject']} [eligible {c['eligible_at']}]")
    return "\n".join(lines)


def _git_commit_changed_files(repo: Path, commit_sha: str) -> list[str]:
    proc = _run_git(repo, ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", commit_sha])
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _ensure_git_identity_config(repo: Path) -> list[str]:
    cfg: list[str] = []
    name_proc = _run_git(repo, ["config", "--get", "user.name"], check=False)
    if name_proc.returncode != 0 or not name_proc.stdout.strip():
        cfg.append("user.name=agystack-sync")
    email_proc = _run_git(repo, ["config", "--get", "user.email"], check=False)
    if email_proc.returncode != 0 or not email_proc.stdout.strip():
        cfg.append("user.email=agystack-sync@users.noreply.github.com")
    return cfg


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    proc = _run_git(repo, ["merge-base", "--is-ancestor", ancestor, descendant], check=False)
    return proc.returncode == 0


def _find_manifest_entry(
    entries: list[Any],
    *,
    pr: int | None,
    sha: str | None,
) -> dict[str, Any] | None:
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        entry_pr = _normalize_pr_number(entry.get("pr"))
        entry_sha = entry.get("sha") or entry.get("pstack_sha") or entry.get("commit")
        has_entry_sha = isinstance(entry_sha, str) and bool(entry_sha.strip())
        if sha and has_entry_sha and _shas_match(sha, str(entry_sha)):
            if pr is None or entry_pr is None or entry_pr == pr:
                return entry
        if pr is not None and entry_pr == pr:
            if not sha or not has_entry_sha:
                return entry
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        entry_pr = _normalize_pr_number(entry.get("pr"))
        entry_sha = entry.get("sha") or entry.get("pstack_sha") or entry.get("commit")
        has_entry_sha = isinstance(entry_sha, str) and bool(entry_sha.strip())
        if sha and has_entry_sha and _shas_match(sha, str(entry_sha)):
            return entry
        if pr is not None and entry_pr == pr and (not sha or not has_entry_sha):
            return entry
    return None


def _normalize_manifest_entries(entries: list[Any]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for entry in entries:
        if isinstance(entry, str):
            normalized.append({"sha": entry, "status": "ported"})
        elif isinstance(entry, dict):
            normalized.append(copy.deepcopy(entry))
    return normalized


def _pair_trailers(
    shas: Sequence[str],
    prs: Sequence[int],
    manifest_entries: Sequence[dict[str, Any]],
) -> list[tuple[str | None, int | None]]:
    if not shas and not prs:
        return []
    if len(shas) == len(prs):
        return [(shas[i], prs[i]) for i in range(len(shas))]
    if shas and not prs:
        return [(sha, None) for sha in shas]
    if prs and not shas:
        return [(None, pr) for pr in prs]
    if len(shas) > 1 and len(prs) == 1:
        return [(sha, prs[0]) for sha in shas]

    remaining_shas = list(shas)
    remaining_prs = list(prs)
    paired: list[tuple[str | None, int | None]] = []

    for sha in list(remaining_shas):
        for entry in manifest_entries:
            entry_sha = entry.get("sha") or entry.get("pstack_sha") or entry.get("commit")
            entry_pr = _normalize_pr_number(entry.get("pr"))
            if (
                isinstance(entry_sha, str)
                and _shas_match(sha, entry_sha)
                and entry_pr is not None
                and entry_pr in remaining_prs
            ):
                paired.append((sha, entry_pr))
                remaining_shas.remove(sha)
                remaining_prs.remove(entry_pr)
                break

    if len(remaining_shas) == 1 and len(remaining_prs) > 1:
        paired.append((remaining_shas[0], remaining_prs[0]))
        for pr in remaining_prs[1:]:
            paired.append((None, pr))
        return paired

    if len(remaining_shas) == len(remaining_prs) and remaining_shas:
        for sha, pr in zip(remaining_shas, remaining_prs, strict=True):
            paired.append((sha, pr))
        return paired

    if len(remaining_shas) > 1 and len(remaining_prs) == 1:
        for sha in remaining_shas:
            paired.append((sha, remaining_prs[0]))
        return paired

    pair_count = min(len(remaining_shas), len(remaining_prs))
    for i in range(pair_count):
        paired.append((remaining_shas[i], remaining_prs[i]))
    for sha in remaining_shas[pair_count:]:
        paired.append((sha, None))
    for pr in remaining_prs[pair_count:]:
        paired.append((None, pr))
    return paired


def _resolve_item_absorber(
    psha: str | None,
    pr: int | None,
    absorbed_pr_to_upstream: dict[int, str],
    absorbed_sha_to_upstream: Sequence[tuple[str, str]],
    manifest_entries: Sequence[dict[str, Any]],
) -> str | None:
    if pr is not None and pr in absorbed_pr_to_upstream:
        return absorbed_pr_to_upstream[pr]
    if psha:
        for u_tok, u_sha in absorbed_sha_to_upstream:
            if _shas_match(psha, u_tok):
                return u_sha
    existing = _find_manifest_entry(list(manifest_entries), pr=pr, sha=psha)
    if existing is not None and existing.get("status") == "absorbed":
        absorbed_by = existing.get("absorbed_by")
        return str(absorbed_by) if absorbed_by else "upstream"
    return None


def _upsert_manifest_entry(
    entries: list[dict[str, Any]],
    *,
    psha: str | None,
    pr: int | None,
    status: str,
    absorbed_by: str | None = None,
) -> None:
    if psha is None and pr is None:
        return
    existing = _find_manifest_entry(entries, pr=pr, sha=psha)
    if existing is not None:
        if psha and not existing.get("sha"):
            existing["sha"] = psha
        if pr is not None and existing.get("pr") is None:
            existing["pr"] = pr
        if status == "absorbed":
            was_absorbed = existing.get("status") == "absorbed"
            existing["status"] = "absorbed"
            if absorbed_by and (not was_absorbed or not existing.get("absorbed_by")):
                existing["absorbed_by"] = absorbed_by
    else:
        new_entry: dict[str, Any] = {}
        if psha:
            new_entry["sha"] = psha
        if pr is not None:
            new_entry["pr"] = pr
        new_entry["status"] = status
        if status == "absorbed" and absorbed_by:
            new_entry["absorbed_by"] = absorbed_by
        entries.append(new_entry)


def _cherry_pick_commit(repo: Path, commit_sha: str, git_cfg: Sequence[str]) -> None:
    proc = _run_git(repo, ["cherry-pick", commit_sha], check=False, extra_config=git_cfg)
    if proc.returncode == 0:
        return

    combined = f"{proc.stdout}\n{proc.stderr}".lower()
    unmerged = _run_git(repo, ["diff", "--name-only", "--diff-filter=U"], check=False).stdout.strip()
    staged = _run_git(repo, ["diff", "--cached", "--name-only"], check=False).stdout.strip()
    if not unmerged and not staged and (
        "empty" in combined or "nothing to commit" in combined or "already exists" in combined
    ):
        skip_proc = _run_git(repo, ["cherry-pick", "--skip"], check=False, extra_config=git_cfg)
        if skip_proc.returncode == 0:
            return

    _run_git(repo, ["cherry-pick", "--abort"], check=False)
    detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
    raise SyncError(f"Cherry-pick conflict while replaying {commit_sha[:7]}: {detail}")


def reconcile(
    *,
    manifest_path: Path,
    repo_root: Path,
    agystack_ref: str = DEFAULT_AGYSTACK_REF,
    pstack_sha: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    manifest = _load_manifest(manifest_path)
    current_agystack_sha = _rev_parse(repo_root, manifest["agystack_sha"])
    target_agystack_sha = _rev_parse(repo_root, agystack_ref)
    if not _is_ancestor(repo_root, current_agystack_sha, target_agystack_sha):
        raise SyncError(
            f"Target agystack ref {agystack_ref!r} ({target_agystack_sha[:7]}) is not a descendant of "
            f"manifest agystack_sha ({current_agystack_sha[:7]})."
        )
    current_pstack_sha = manifest["pstack_sha"]
    target_pstack_sha = pstack_sha.strip() if pstack_sha else current_pstack_sha
    head_sha = _rev_parse(repo_root, "HEAD")

    upstream_commits = (
        []
        if current_agystack_sha == target_agystack_sha
        else _git_log_commits(repo_root, f"{current_agystack_sha}..{target_agystack_sha}")
    )

    absorbed_pr_to_upstream: dict[int, str] = {}
    absorbed_sha_to_upstream: list[tuple[str, str]] = []
    for u_commit in upstream_commits:
        if _is_revert_commit(u_commit["subject"]):
            continue
        for pr in _extract_upstream_pstack_prs(u_commit["message"]):
            absorbed_pr_to_upstream.setdefault(pr, u_commit["sha"])
        for tok in _extract_sha_tokens(u_commit["message"]):
            absorbed_sha_to_upstream.append((tok, u_commit["sha"]))

    new_ported = _normalize_manifest_entries(manifest.get("ported_pstack_commits", []))

    for entry in new_ported:
        if entry.get("status") == "absorbed":
            continue
        entry_pr = _normalize_pr_number(entry.get("pr"))
        entry_sha = entry.get("sha") or entry.get("pstack_sha") or entry.get("commit")
        if entry_pr is not None and entry_pr in absorbed_pr_to_upstream:
            entry["status"] = "absorbed"
            entry["absorbed_by"] = absorbed_pr_to_upstream[entry_pr]
        elif isinstance(entry_sha, str):
            for u_tok, u_sha in absorbed_sha_to_upstream:
                if _shas_match(entry_sha, u_tok):
                    entry["status"] = "absorbed"
                    entry["absorbed_by"] = u_sha
                    break

    local_commits = _git_log_commits(
        repo_root,
        f"{current_agystack_sha}..HEAD",
        no_merges=True,
        not_refs=(target_agystack_sha,),
    )

    kept_commits: list[dict[str, Any]] = []
    dropped_commits: list[dict[str, Any]] = []
    superseded_manifest_commits: list[dict[str, Any]] = []
    commit_item_results: dict[str, list[tuple[str | None, int | None, str | None]]] = {}

    try:
        rel_manifest = manifest_path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError as exc:
        raise SyncError(
            f"Manifest path {manifest_path} must reside inside repository root {repo_root}."
        ) from exc

    for commit in local_commits:
        changed_files = _git_commit_changed_files(repo_root, commit["sha"])
        is_fork_only = bool(changed_files) and all(is_fork_only_path(f) for f in changed_files)
        is_manifest_only = changed_files == [rel_manifest]
        trailers = _extract_trailers(commit["message"])

        absorbed_by: str | None = None
        item_results: list[tuple[str | None, int | None, str | None]] = []
        if not is_fork_only:
            items = _pair_trailers(trailers["commits"], trailers["prs"], new_ported)
            if items:
                item_results = [
                    (
                        psha,
                        pr,
                        _resolve_item_absorber(
                            psha,
                            pr,
                            absorbed_pr_to_upstream,
                            absorbed_sha_to_upstream,
                            new_ported,
                        ),
                    )
                    for psha, pr in items
                ]
                if all(absorber is not None for _, _, absorber in item_results):
                    absorbed_by = item_results[0][2]

        record = {
            "sha": commit["sha"],
            "short_sha": commit["short_sha"],
            "subject": commit["subject"],
            "trailers": trailers,
            "changed_files": changed_files,
            "is_fork_only": is_fork_only,
        }
        if item_results:
            commit_item_results[commit["sha"]] = item_results

        if absorbed_by is not None:
            record["absorbed_by"] = absorbed_by
            dropped_commits.append(record)
        elif is_manifest_only:
            superseded_manifest_commits.append(record)
        else:
            kept_commits.append(record)

    for dropped in dropped_commits:
        for psha, pr, absorber in commit_item_results.get(dropped["sha"], []):
            _upsert_manifest_entry(
                new_ported,
                psha=psha,
                pr=pr,
                status="absorbed",
                absorbed_by=absorber or dropped["absorbed_by"],
            )

    for kept in kept_commits:
        for psha, pr, absorber in commit_item_results.get(kept["sha"], []):
            if absorber is not None:
                _upsert_manifest_entry(
                    new_ported,
                    psha=psha,
                    pr=pr,
                    status="absorbed",
                    absorbed_by=absorber,
                )
            else:
                _upsert_manifest_entry(
                    new_ported,
                    psha=psha,
                    pr=pr,
                    status="ported",
                )

    for u_commit in upstream_commits:
        if _is_revert_commit(u_commit["subject"]):
            continue
        u_trailers = _extract_trailers(u_commit["message"])
        u_prs = _extract_upstream_pstack_prs(u_commit["message"])
        u_items = _pair_trailers(u_trailers["commits"], u_prs, new_ported)
        for u_psha, u_pr in u_items:
            _upsert_manifest_entry(
                new_ported,
                psha=u_psha,
                pr=u_pr,
                status="absorbed",
                absorbed_by=u_commit["sha"],
            )

    new_manifest = copy.deepcopy(manifest)
    new_manifest["agystack_sha"] = target_agystack_sha
    new_manifest["pstack_sha"] = target_pstack_sha
    new_manifest["ported_pstack_commits"] = new_ported

    target_already_ancestor = _is_ancestor(repo_root, target_agystack_sha, head_sha)
    manifest_changed = new_manifest != manifest
    needs_rebuild = (
        current_agystack_sha != target_agystack_sha
        or len(dropped_commits) > 0
        or not target_already_ancestor
    )

    if not needs_rebuild and not manifest_changed:
        return {
            "changed": False,
            "dry_run": dry_run,
            "agystack_sha": target_agystack_sha,
            "pstack_sha": target_pstack_sha,
            "head_sha": head_sha,
            "kept_commits": kept_commits,
            "dropped_commits": dropped_commits,
            "manifest": new_manifest,
        }

    if dry_run:
        return {
            "changed": True,
            "dry_run": True,
            "needs_rebuild": needs_rebuild,
            "manifest_changed": manifest_changed,
            "agystack_sha": target_agystack_sha,
            "pstack_sha": target_pstack_sha,
            "head_sha": head_sha,
            "kept_commits": kept_commits,
            "dropped_commits": dropped_commits,
            "manifest": new_manifest,
        }

    if _run_git(repo_root, ["diff", "--quiet"], check=False).returncode != 0:
        raise SyncError("Working tree has unstaged modifications to tracked files; commit or stash before reconcile.")
    if _run_git(repo_root, ["diff", "--cached", "--quiet"], check=False).returncode != 0:
        raise SyncError("Index has staged uncommitted changes; commit or reset before reconcile.")

    git_cfg = _ensure_git_identity_config(repo_root)
    new_manifest_text = _serialize_manifest(new_manifest)
    orig_manifest_bytes = manifest_path.read_bytes()
    manifest_tracked = (
        _run_git(repo_root, ["ls-files", "--error-unmatch", rel_manifest], check=False).returncode == 0
    )

    if not needs_rebuild and manifest_changed:
        try:
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(new_manifest_text, encoding="utf-8")
            _run_git(repo_root, ["add", rel_manifest])
            head_subject = _run_git(repo_root, ["log", "-1", "--format=%s", "HEAD"]).stdout.strip()
            head_files = _git_commit_changed_files(repo_root, head_sha)
            if head_subject.startswith(SYNC_COMMIT_PREFIX) and head_files == [rel_manifest]:
                _run_git(
                    repo_root,
                    ["commit", "--amend", "-m", f"{SYNC_COMMIT_PREFIX} to {target_agystack_sha[:7]}"],
                    extra_config=git_cfg,
                )
            else:
                _run_git(
                    repo_root,
                    ["commit", "-m", f"{SYNC_COMMIT_PREFIX} to {target_agystack_sha[:7]}"],
                    extra_config=git_cfg,
                )
        except BaseException:
            _run_git(repo_root, ["reset", "--hard", head_sha], check=False)
            if not manifest_tracked:
                manifest_path.parent.mkdir(parents=True, exist_ok=True)
                manifest_path.write_bytes(orig_manifest_bytes)
            raise
        final_head = _rev_parse(repo_root, "HEAD")
        return {
            "changed": True,
            "dry_run": False,
            "agystack_sha": target_agystack_sha,
            "pstack_sha": target_pstack_sha,
            "head_sha": final_head,
            "kept_commits": kept_commits,
            "dropped_commits": dropped_commits,
            "manifest": new_manifest,
        }

    branch_proc = _run_git(repo_root, ["symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
    orig_branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else None
    temp_branch = f"_agystack-reconcile-{os.getpid()}"

    try:
        _run_git(repo_root, ["checkout", "-B", temp_branch, target_agystack_sha])
        for commit in kept_commits:
            _cherry_pick_commit(repo_root, commit["sha"], git_cfg)

        existing_disk_text = manifest_path.read_text(encoding="utf-8") if manifest_path.is_file() else ""
        if existing_disk_text != new_manifest_text:
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(new_manifest_text, encoding="utf-8")
            _run_git(repo_root, ["add", rel_manifest])
            if _run_git(repo_root, ["diff", "--cached", "--quiet"], check=False).returncode != 0:
                _run_git(
                    repo_root,
                    ["commit", "-m", f"{SYNC_COMMIT_PREFIX} to {target_agystack_sha[:7]}"],
                    extra_config=git_cfg,
                )

        new_head = _rev_parse(repo_root, "HEAD")
        if orig_branch:
            _run_git(repo_root, ["checkout", "-B", orig_branch, new_head])
        else:
            _run_git(repo_root, ["checkout", "--detach", new_head])
    except BaseException:
        _run_git(repo_root, ["cherry-pick", "--abort"], check=False)
        _run_git(repo_root, ["reset", "--hard"], check=False)
        if orig_branch:
            restore_proc = _run_git(
                repo_root, ["checkout", "-f", "-B", orig_branch, head_sha], check=False
            )
        else:
            restore_proc = _run_git(
                repo_root, ["checkout", "-f", "--detach", head_sha], check=False
            )
        if restore_proc.returncode != 0:
            detail = (restore_proc.stderr or restore_proc.stdout).strip()
            print(
                f"Warning: failed to restore HEAD {head_sha[:7]} during rollback: {detail}",
                file=sys.stderr,
            )
        if not manifest_tracked:
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_bytes(orig_manifest_bytes)
        raise
    finally:
        del_proc = _run_git(repo_root, ["branch", "-D", temp_branch], check=False)
        if del_proc.returncode != 0 and _run_git(
            repo_root, ["show-ref", "--verify", "--quiet", f"refs/heads/{temp_branch}"], check=False
        ).returncode == 0:
            detail = (del_proc.stderr or del_proc.stdout).strip()
            print(
                f"Warning: failed to delete temporary branch {temp_branch}: {detail}",
                file=sys.stderr,
            )

    final_head = _rev_parse(repo_root, "HEAD")
    return {
        "changed": True,
        "dry_run": False,
        "agystack_sha": target_agystack_sha,
        "pstack_sha": target_pstack_sha,
        "head_sha": final_head,
        "kept_commits": kept_commits,
        "dropped_commits": dropped_commits,
        "manifest": new_manifest,
    }


def _format_reconcile_report(result: dict[str, Any]) -> str:
    prefix = "[dry-run] " if result["dry_run"] else ""
    if not result["changed"]:
        return (
            f"{prefix}Already reconciled at agystack={result['agystack_sha'][:7]}, "
            f"pstack={result['pstack_sha'][:7]} (HEAD={result['head_sha'][:7]})."
        )
    lines = [
        f"{prefix}Reconciled onto agystack={result['agystack_sha'][:7]}, "
        f"pstack={result['pstack_sha'][:7]} (HEAD={result['head_sha'][:7]})",
        f"  kept={len(result['kept_commits'])}, dropped_absorbed={len(result['dropped_commits'])}",
    ]
    for c in result["dropped_commits"]:
        lines.append(f"  - dropped {c['short_sha']} ({c['subject']}) absorbed by {c['absorbed_by'][:7]}")
    for c in result["kept_commits"]:
        lines.append(f"  + kept {c['short_sha']} ({c['subject']})")
    return "\n".join(lines)


def verify_branch_hygiene(
    *,
    repo_root: Path,
    upstream_ref: str = DEFAULT_AGYSTACK_REF,
) -> list[str]:
    _rev_parse(repo_root, upstream_ref)
    proc = _run_git(repo_root, ["diff", "--name-only", f"{upstream_ref}..HEAD"])
    changed = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return [path for path in changed if is_fork_only_path(path)]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Dual-upstream sync engine for agystack.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    detect_p = subparsers.add_parser("detect-drift", help="Detect upstream agystack and pstack drift.")
    detect_p.add_argument("--manifest", default=DEFAULT_MANIFEST_REL)
    detect_p.add_argument("--agystack-ref", default=DEFAULT_AGYSTACK_REF)
    detect_p.add_argument("--pstack-repo", default=None)
    detect_p.add_argument("--pstack-ref", default=DEFAULT_PSTACK_REF)
    detect_p.add_argument("--dry-run", action="store_true")
    detect_p.add_argument("--json", action="store_true", dest="json_output")
    detect_p.add_argument("--fail-on-drift", action="store_true")
    detect_p.add_argument("--now", default=None)
    detect_p.add_argument("--repo", default=None)

    norm_p = subparsers.add_parser("normalize", help="Normalize raw pstack markdown to agystack conventions.")
    norm_p.add_argument("--in", dest="input_path", default=None)
    norm_p.add_argument("--out", dest="output_path", default=None)

    rec_p = subparsers.add_parser("reconcile", help="Reconcile fork branch onto upstream agystack ref.")
    rec_p.add_argument("--manifest", default=DEFAULT_MANIFEST_REL)
    rec_p.add_argument("--agystack-ref", default=DEFAULT_AGYSTACK_REF)
    rec_p.add_argument("--pstack-sha", default=None)
    rec_p.add_argument("--dry-run", action="store_true")
    rec_p.add_argument("--json", action="store_true", dest="json_output")
    rec_p.add_argument("--repo", default=None)

    hyg_p = subparsers.add_parser("verify-branch-hygiene", help="Reject fork-only files on upstream port branches.")
    hyg_p.add_argument("--upstream-ref", default=DEFAULT_AGYSTACK_REF)
    hyg_p.add_argument("--repo", default=None)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "normalize":
            if args.input_path and args.input_path != "-":
                raw = Path(args.input_path).read_text(encoding="utf-8")
            else:
                raw = sys.stdin.read()
            normalized = normalize_pstack_text(raw)
            if args.output_path and args.output_path != "-":
                out_path = Path(args.output_path)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(normalized, encoding="utf-8")
            else:
                sys.stdout.write(normalized)
            return 0

        if args.command == "detect-drift":
            repo_root, manifest_path = _resolve_manifest_path(args.manifest, args.repo)
            report = detect_drift(
                manifest_path=manifest_path,
                repo_root=repo_root,
                agystack_ref=args.agystack_ref,
                pstack_repo=args.pstack_repo,
                pstack_ref=args.pstack_ref,
                now=args.now,
            )
            if args.json_output:
                print(json.dumps(report, indent=2))
            else:
                print(_format_drift_report(report))
            if args.fail_on_drift and report["drift_count"] > 0:
                return 1
            return 0

        if args.command == "reconcile":
            repo_root, manifest_path = _resolve_manifest_path(args.manifest, args.repo)
            result = reconcile(
                manifest_path=manifest_path,
                repo_root=repo_root,
                agystack_ref=args.agystack_ref,
                pstack_sha=args.pstack_sha,
                dry_run=args.dry_run,
            )
            if args.json_output:
                print(json.dumps(result, indent=2))
            else:
                print(_format_reconcile_report(result))
            return 0

        if args.command == "verify-branch-hygiene":
            repo_root = _resolve_repo_root(None, args.repo)
            violations = verify_branch_hygiene(repo_root=repo_root, upstream_ref=args.upstream_ref)
            if violations:
                print(
                    f"Branch hygiene violation: fork-only paths differ from {args.upstream_ref}:",
                    file=sys.stderr,
                )
                for path in violations:
                    print(f"  - {path}", file=sys.stderr)
                return 1
            print(f"Branch hygiene OK (no fork-only paths in {args.upstream_ref}..HEAD).")
            return 0
    except SyncError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
