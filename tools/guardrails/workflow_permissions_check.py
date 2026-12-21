#!/usr/bin/env python3
"""Pure-stdlib verifier that caller workflows grant permissions required by reusable-guardrails.yml."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

_PERM_RANK: dict[str, int] = {"none": 0, "read": 1, "write": 2}
_DEFAULT_REQUIRED_PERMISSIONS: dict[str, str] = {"contents": "read", "issues": "read"}


@dataclass(frozen=True)
class CallerViolation:
    workflow: str
    job: str
    permission: str
    required: str
    actual: str

    def to_dict(self) -> dict[str, str]:
        return {
            "workflow": self.workflow,
            "job": self.job,
            "permission": self.permission,
            "required": self.required,
            "actual": self.actual,
        }


def _strip_yaml_comment(raw: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(raw):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return raw[:idx]
    return raw


def _parse_kv(line: str) -> tuple[str, str] | None:
    stripped = _strip_yaml_comment(line).strip()
    if not stripped or ":" not in stripped or stripped.startswith("-"):
        return None
    key, val = stripped.split(":", 1)
    return key.strip().strip('"').strip("'"), val.strip().strip('"').strip("'")


def _leading_spaces(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _parse_workflow_structure(text: str) -> tuple[dict[str, str] | str | None, dict[str, dict[str, object]]]:
    """Extract top-level permissions and jobs -> {permissions, uses} from GitHub Actions YAML."""
    lines = text.splitlines()
    top_perms: dict[str, str] | str | None = None
    jobs: dict[str, dict[str, object]] = {}

    idx = 0
    while idx < len(lines):
        raw = lines[idx]
        cleaned = _strip_yaml_comment(raw)
        if not cleaned.strip():
            idx += 1
            continue
        indent = _leading_spaces(raw)
        if indent == 0:
            kv = _parse_kv(raw)
            if kv is None:
                idx += 1
                continue
            key, val = kv
            if key == "permissions":
                if val in ("read-all", "write-all"):
                    top_perms = val
                    idx += 1
                    continue
                if val == "{}":
                    top_perms = {}
                    idx += 1
                    continue
                block: dict[str, str] = {}
                idx += 1
                while idx < len(lines):
                    sub = lines[idx]
                    sub_clean = _strip_yaml_comment(sub)
                    if not sub_clean.strip():
                        idx += 1
                        continue
                    if _leading_spaces(sub) <= indent:
                        break
                    skv = _parse_kv(sub)
                    if skv is not None and skv[1]:
                        block[skv[0]] = skv[1]
                    idx += 1
                top_perms = block
                continue
            if key == "jobs":
                idx += 1
                cur_job: str | None = None
                job_indent: int | None = None
                while idx < len(lines):
                    jraw = lines[idx]
                    jclean = _strip_yaml_comment(jraw)
                    if not jclean.strip():
                        idx += 1
                        continue
                    jind = _leading_spaces(jraw)
                    if jind == 0:
                        break
                    if job_indent is None or jind == job_indent:
                        jkv = _parse_kv(jraw)
                        if jkv is not None and jkv[1] == "":
                            job_indent = jind
                            cur_job = jkv[0]
                            jobs[cur_job] = {"uses": "", "permissions": None}
                            idx += 1
                            continue
                    if cur_job is not None and job_indent is not None and jind > job_indent:
                        skv = _parse_kv(jraw)
                        if skv is not None:
                            skey, sval = skv
                            if skey == "uses":
                                jobs[cur_job]["uses"] = sval
                            elif skey == "permissions":
                                if sval in ("read-all", "write-all"):
                                    jobs[cur_job]["permissions"] = sval
                                elif sval == "{}":
                                    jobs[cur_job]["permissions"] = {}
                                else:
                                    pblock: dict[str, str] = {}
                                    idx += 1
                                    while idx < len(lines):
                                        praw = lines[idx]
                                        pclean = _strip_yaml_comment(praw)
                                        if not pclean.strip():
                                            idx += 1
                                            continue
                                        if _leading_spaces(praw) <= jind:
                                            break
                                        pkv = _parse_kv(praw)
                                        if pkv is not None and pkv[1]:
                                            pblock[pkv[0]] = pkv[1]
                                        idx += 1
                                    jobs[cur_job]["permissions"] = pblock
                                    continue
                    idx += 1
                continue
        idx += 1

    return top_perms, jobs


def extract_required_permissions(reusable_workflow: Path | None) -> dict[str, str]:
    required = dict(_DEFAULT_REQUIRED_PERMISSIONS)
    if reusable_workflow is None or not reusable_workflow.is_file():
        return required
    top_perms, jobs = _parse_workflow_structure(reusable_workflow.read_text(encoding="utf-8"))
    sources: list[dict[str, str] | str | None] = [top_perms]
    checks_job = jobs.get("checks")
    if checks_job is not None:
        sources.append(checks_job.get("permissions"))  # type: ignore[arg-type]
    for src in sources:
        if isinstance(src, dict):
            for perm, level in src.items():
                if level not in _PERM_RANK:
                    continue
                cur = required.get(perm, "none")
                if _PERM_RANK[level] > _PERM_RANK.get(cur, 0):
                    required[perm] = level
    return required


def _effective_permission(
    perm: str,
    job_perms: dict[str, str] | str | None,
    top_perms: dict[str, str] | str | None,
) -> str:
    chosen = job_perms if job_perms is not None else top_perms
    if chosen == "write-all":
        return "write"
    if chosen == "read-all":
        return "read"
    if isinstance(chosen, dict):
        return chosen.get(perm, "none")
    return "missing"


def check_caller_workflows(
    repo_root: Path,
    *,
    reusable_workflow: Path | None = None,
) -> dict[str, object]:
    resolved_root = repo_root.resolve()
    required = extract_required_permissions(reusable_workflow)
    workflows_dir = resolved_root / ".github" / "workflows"
    violations: list[CallerViolation] = []
    checked_callers: list[str] = []

    if workflows_dir.is_dir():
        candidates = sorted(
            p for p in workflows_dir.iterdir() if p.is_file() and p.suffix in (".yml", ".yaml")
        )
        for wf in candidates:
            if wf.name == "reusable-guardrails.yml":
                continue
            top_perms, jobs = _parse_workflow_structure(wf.read_text(encoding="utf-8"))
            for job_id, meta in sorted(jobs.items()):
                uses = str(meta.get("uses") or "")
                if "reusable-guardrails.yml" not in uses:
                    continue
                rel_wf = wf.relative_to(resolved_root).as_posix()
                checked_callers.append(f"{rel_wf}:{job_id}")
                raw_jp = meta.get("permissions")
                job_perms: dict[str, str] | str | None = (
                    raw_jp if isinstance(raw_jp, (dict, str)) else None
                )
                for perm, req_level in sorted(required.items()):
                    actual = _effective_permission(perm, job_perms, top_perms)
                    if actual == "missing" or _PERM_RANK.get(actual, -1) < _PERM_RANK[req_level]:
                        violations.append(
                            CallerViolation(
                                workflow=rel_wf,
                                job=job_id,
                                permission=perm,
                                required=req_level,
                                actual=actual,
                            )
                        )

    return {
        "ok": len(violations) == 0,
        "repo_root": str(resolved_root),
        "required_permissions": required,
        "checked_callers": checked_callers,
        "violations": [v.to_dict() for v in violations],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify caller workflows grant permissions required by reusable-guardrails.yml."
    )
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--reusable-workflow", type=Path, default=None)
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)

    default_reusable = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "reusable-guardrails.yml"
    reusable_path = args.reusable_workflow if args.reusable_workflow is not None else default_reusable
    report = check_caller_workflows(args.repo_root, reusable_workflow=reusable_path)

    if args.json_output:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
    else:
        tag = "PASS" if report["ok"] else "FAIL"
        sys.stdout.write(
            f"[{tag}] workflow_permissions_check: callers={len(report['checked_callers'])}\n"  # type: ignore[arg-type]
        )
        for item in report["violations"]:  # type: ignore[attr-defined]
            sys.stdout.write(
                f"  - {item['workflow']}:{item['job']} permission '{item['permission']}' "
                f"required={item['required']} actual={item['actual']}\n"
            )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
