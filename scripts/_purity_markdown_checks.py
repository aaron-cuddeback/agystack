#!/usr/bin/env python3

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

from _git_sync_common import display_path as _display_path
from _purity_git_objects import (
    _LAYER2_SKILL_TOP_DIRS,
    CheckResult,
    CheckStatus,
    _GitBatchObjectReader,
    _run_git,
    _use_object_reader,
    is_exempt_skill_path,
)
from tools.guardrails.git_index import StagedIndexSnapshot

BANNED_CURSOR_RE = re.compile(
    r"\.cursor/rules"
    r"|pstack-models\.mdc"
    r"|cursor-team-kit"
    r"|api2\.cursor\.sh"
    r"|SendToUser"
    r"|SendSlackMessage"
    r"|update_state"
    r"|claude-opus-5-5"
    r"|-xhigh-fast"
    r"|\bStrReplace\b"
    r"|\bReadLints\b"
    r"|\bTodoWrite\b"
    r"|\bSemanticSearch\b"
)
DOT_CURSOR_RE = re.compile(r"\.cursor")
NEGATIVE_CURSOR_GLOB_RE = re.compile(
    r"(?:Do not|Don't) glob(?:\s+across)?\s+`?~/\.cursor/projects/\*/`?"
)
LEGACY_TOOL_ARG_RE = re.compile(
    r"\b(?:AskQuestion|subagent_type|generalPurpose|run_in_background)\b"
    r"|readonly:\s*(?:true|false)"
)
_CURSOR_LEAKAGE_PREFILTER_TOKENS: tuple[str, ...] = (
    ".cursor",
    "pstack-models.mdc",
    "cursor-team-kit",
    "SendToUser",
    "SendSlackMessage",
    "update_state",
    "claude-opus-5-5",
    "-xhigh-fast",
    "StrReplace",
    "ReadLints",
    "TodoWrite",
    "SemanticSearch",
    "AskQuestion",
    "subagent_type",
    "generalPurpose",
    "run_in_background",
    "readonly:",
)

ANTIGRAVITY_TOOL_ALLOWLIST: frozenset[str] = frozenset(
    {
        "view_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
        "grep_search",
        "find_by_name",
        "list_dir",
        "view_file_outline",
        "view_code_item",
        "run_command",
        "manage_task",
        "command_status",
        "send_command_input",
        "read_terminal",
        "invoke_subagent",
        "manage_subagents",
        "define_subagent",
        "send_message",
        "swarm",
        "ask_question",
        "generate_image",
        "google_search",
        "browse",
        "read_url_content",
        "view_content_chunk",
        "browser_subagent",
        "run_workflow",
        "create_trigger",
        "delete_trigger",
        "get_trigger",
        "list_triggers",
        "update_trigger",
        "list_skills",
        "lookup_skill",
        "lookup_skills",
        "get_skill_resources",
        "save_skill",
        "update_skill",
        "delete_skill",
        "create_github_repository",
        "fork_github_repository",
        "detach_github_repository",
        "attach_project_resource",
        "list_resources",
        "read_resource",
    }
)

BANNED_ANTIGRAVITY_TOOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("phantom_schedule_call", re.compile(r"(?<!/)\bschedule\(")),
    (
        "phantom_schedule_spaced_call",
        re.compile(r"(?<!/)\bschedule\s+\(\s*(?:\)|[A-Za-z_][A-Za-z0-9_]*\s*[:=])"),
    ),
    ("phantom_schedule_backtick", re.compile(r"(?<!/)`schedule`")),
    (
        "deprecated_schedule_arg",
        re.compile(r"\b(?:TimerCondition|DurationSeconds|CronExpression)\b"),
    ),
    (
        "legacy_file_or_search_tool",
        re.compile(
            r"\b(?:edit_file|write_file|search_web|multi_edit|apply_patch|todo_write|str_replace_editor|bash_tool)\b"
        ),
    ),
    ("legacy_read_file_tool", re.compile(r"\bread_file\b")),
)
_ANTIGRAVITY_TOOL_PREFILTER_TOKENS: tuple[str, ...] = (
    "schedule",
    "TimerCondition",
    "DurationSeconds",
    "CronExpression",
    "edit_file",
    "write_file",
    "search_web",
    "multi_edit",
    "apply_patch",
    "todo_write",
    "str_replace_editor",
    "bash_tool",
    "read_file",
)



def _is_excluded_doc(rel_path: Path) -> bool:
    parts = rel_path.parts
    if "node_modules" in parts:
        return True
    return any(
        parts[idx : idx + 2] == ("scripts", "test") for idx in range(len(parts) - 1)
    )


def _is_allowed_legacy_mapping_row(rel_posix: str, line: str) -> bool:
    if rel_posix != "skills/poteto-mode/references/antigravity-tools.md":
        return False
    stripped = line.strip()
    if not stripped.startswith("|"):
        return False
    return any(
        token in stripped
        for token in ("`TypeName:", "`ask_question`", "Default. Antigravity subagents")
    )


def _walk_markdown_rel_paths(
    repo_root: Path, top_dir: str, *, layer2_only: bool = False
) -> list[str]:
    root = repo_root / top_dir
    if not root.is_dir():
        return []
    is_windows = os.name == "nt"
    rel_paths: list[str] = []
    repo_str = str(repo_root)
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, repo_str).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
        is_skills_root = layer2_only and rel_dir == "skills"
        in_scripts_dir = rel_dir == "scripts" or rel_dir.endswith("/scripts")
        dirnames[:] = [
            dname
            for dname in dirnames
            if dname != "node_modules"
            and not (dname == "test" and in_scripts_dir)
            and not (is_skills_root and dname not in _LAYER2_SKILL_TOP_DIRS)
        ]
        for fname in filenames:
            if not (
                fname.lower().endswith(".md") if is_windows else fname.endswith(".md")
            ):
                continue
            rel_posix = f"{rel_dir}/{fname}" if rel_dir else fname
            if (
                layer2_only
                and top_dir == "skills"
                and not is_exempt_skill_path(rel_posix)
            ):
                continue
            rel_paths.append(rel_posix)
    if is_windows:
        rel_paths.sort(key=lambda p: p.lower().split("/"))
    else:
        rel_paths.sort(key=lambda p: p.split("/"))
    return rel_paths


def _iter_markdown_docs(
    repo_root: Path,
    target_ref: str | None,
    *,
    object_reader: _GitBatchObjectReader | None = None,
    staged_index: StagedIndexSnapshot | None = None,
) -> list[tuple[str, str]]:
    docs: list[tuple[str, str]] = []
    if staged_index is not None:
        rel_paths = [
            rel_posix
            for rel_posix in staged_index.iter_paths(
                prefixes=("skills", "rules", "agents"), suffixes=(".md",)
            )
            if not _is_excluded_doc(Path(rel_posix))
        ]
        for rel_posix in rel_paths:
            if staged_index.is_staged_symlink(rel_posix):
                raise RuntimeError(
                    f"Unable to read markdown blob staged:{_display_path(rel_posix)}"
                )
            blob = staged_index.read_blob(rel_posix)
            if blob is None:
                raise RuntimeError(
                    f"Unable to read markdown blob staged:{_display_path(rel_posix)}"
                )
            docs.append((rel_posix, blob.decode("utf-8")))
        return docs

    if target_ref is None:
        for top_dir in ("skills", "rules", "agents"):
            for rel_posix in _walk_markdown_rel_paths(repo_root, top_dir):
                docs.append(
                    (rel_posix, (repo_root / rel_posix).read_text(encoding="utf-8"))
                )
        return docs

    proc = _run_git(
        repo_root,
        [
            "-c",
            "core.quotePath=false",
            "ls-tree",
            "-r",
            "-z",
            "--name-only",
            target_ref,
            "--",
            "skills",
            "rules",
            "agents",
        ],
    )
    rel_paths = [
        rel_posix
        for rel_posix in sorted(p for p in proc.stdout.split("\x00") if p)
        if rel_posix.endswith(".md") and not _is_excluded_doc(Path(rel_posix))
    ]
    if not rel_paths:
        return docs
    with _use_object_reader(repo_root, object_reader) as active_reader:
        for rel_posix in rel_paths:
            blob = active_reader.read_blob(target_ref, rel_posix)
            if blob is None:
                raise RuntimeError(
                    f"Unable to read markdown blob {target_ref}:{_display_path(rel_posix)}"
                )
            docs.append((rel_posix, blob.decode("utf-8")))
    return docs


def check_cursor_leakage(
    *,
    repo_root: Path,
    target_ref: str | None = None,
    object_reader: _GitBatchObjectReader | None = None,
    staged_index: StagedIndexSnapshot | None = None,
) -> CheckResult:
    try:
        docs = _iter_markdown_docs(
            repo_root,
            target_ref,
            object_reader=object_reader,
            staged_index=staged_index,
        )
    except RuntimeError as exc:
        return CheckResult(
            name="cursor_token_leakage",
            status=CheckStatus.FAIL,
            summary=str(exc),
            violations=[str(exc)],
        )
    violations: list[str] = []
    for rel_posix, content in docs:
        if not any(tok in content for tok in _CURSOR_LEAKAGE_PREFILTER_TOKENS):
            continue
        display_rel = _display_path(rel_posix)
        for lineno, line in enumerate(content.splitlines(), 1):
            if not any(tok in line for tok in _CURSOR_LEAKAGE_PREFILTER_TOKENS):
                continue
            banned_match = BANNED_CURSOR_RE.search(line)
            if banned_match:
                violations.append(
                    f"{display_rel}:{lineno}: banned token {banned_match.group(0)!r}"
                )
                continue
            if ".cursor" in line:
                sanitized = NEGATIVE_CURSOR_GLOB_RE.sub("", line)
                if DOT_CURSOR_RE.search(sanitized):
                    violations.append(
                        f"{display_rel}:{lineno}: unguarded '.cursor' reference"
                    )
                    continue
            legacy_match = LEGACY_TOOL_ARG_RE.search(line)
            if legacy_match and not _is_allowed_legacy_mapping_row(rel_posix, line):
                violations.append(
                    f"{display_rel}:{lineno}: banned legacy Cursor token {legacy_match.group(0)!r}"
                )

    if violations:
        return CheckResult(
            name="cursor_token_leakage",
            status=CheckStatus.FAIL,
            summary=f"{len(violations)} Cursor token leakage violation(s)",
            violations=violations,
        )

    return CheckResult(
        name="cursor_token_leakage",
        status=CheckStatus.PASS,
        summary=f"Scanned {len(docs)} markdown files with 0 Cursor token leaks",
    )


_FRONTMATTER_OPEN_RE = re.compile(r"\A---[ \t]*(?:\r?\n|\Z)")
_FRONTMATTER_DELIM_LINE_RE = re.compile(r"---[ \t]*")

_BROWSER_SANDBOX_REFERENCES_RE = re.compile(r"\bbrowser_sandbox/references(?:/|\b)")
_BROWSER_SUBAGENT_RE = re.compile(
    r"\bbrowser(?:_subagent|\W+subagent)\b|\bsandboxed\s+browser\b",
    re.IGNORECASE,
)
_REFERENCE_STAGING_RE = re.compile(r"\breferences?\b", re.IGNORECASE)
_DISALLOWED_READ_FILE_CONTEXT_RE = re.compile(
    r"(?:^|\s)[\"']?tools[\"']?\s*:|\b(?:workspace|host|codebase|repo(?:sitory)?|arbitrary)\b|\blocal\s+files?\b",
    re.IGNORECASE,
)
_READ_FILE_RE = re.compile(r"\bread_file\b")


def _strip_yaml_inline_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line


def _strip_yaml_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and (
        (value.startswith('"') and value.endswith('"'))
        or (value.startswith("'") and value.endswith("'"))
    ):
        return value[1:-1]
    return value


def _split_frontmatter_lines(content: str) -> tuple[list[str] | None, str | None]:
    if not _FRONTMATTER_OPEN_RE.match(content):
        return None, None
    lines = content.splitlines()
    for close_idx in range(1, len(lines)):
        if _FRONTMATTER_DELIM_LINE_RE.fullmatch(lines[close_idx]):
            return lines[1:close_idx], None
    return None, "1: unclosed YAML frontmatter"


def _extract_agent_tools(
    content: str,
) -> tuple[list[tuple[int, str]], set[int], str | None]:
    fm_lines, fm_err = _split_frontmatter_lines(content)
    if fm_err is not None:
        return [], set(), fm_err
    if fm_lines is None:
        return [], set(), None

    tools_with_lines: list[tuple[int, str]] = []
    tools_line_numbers: set[int] = set()
    parse_errors: list[str] = []
    mode: Literal["flow", "block"] | None = None
    saw_tools_key = False
    tools_key_lineno = 0
    current_block_tools = 0
    current_flow_lines: set[int] = set()

    def _check_non_empty() -> None:
        if current_block_tools == 0:
            parse_errors.append(
                f"{tools_key_lineno}: agent frontmatter 'tools' must be a non-empty list"
            )

    for idx, raw_line in enumerate(fm_lines):
        lineno = idx + 2
        cleaned = _strip_yaml_inline_comment(raw_line)
        stripped = cleaned.strip()
        if not stripped:
            if mode == "flow":
                current_flow_lines.add(lineno)
            elif mode == "block":
                tools_line_numbers.add(lineno)
            continue

        if mode == "flow":
            current_flow_lines.add(lineno)
            closing = stripped.endswith("]")
            chunk = stripped[:-1] if closing else stripped
            for piece in chunk.split(","):
                item = _strip_yaml_quotes(piece.strip())
                if item:
                    tools_with_lines.append((lineno, item))
                    current_block_tools += 1
            if closing:
                tools_line_numbers.update(current_flow_lines)
                current_flow_lines.clear()
                mode = None
                _check_non_empty()
            continue

        if mode == "block":
            if stripped == "-" or stripped.startswith("- "):
                tools_line_numbers.add(lineno)
                item = _strip_yaml_quotes(stripped[1:])
                if item:
                    tools_with_lines.append((lineno, item))
                    current_block_tools += 1
                continue
            mode = None
            _check_non_empty()

        if ":" in cleaned and not cleaned[0].isspace():
            key, val = cleaned.split(":", 1)
            if key.strip() == "tools":
                if saw_tools_key:
                    parse_errors.append(
                        f"{lineno}: duplicate tools: key in frontmatter"
                    )
                saw_tools_key = True
                tools_key_lineno = lineno
                current_block_tools = 0
                val_s = val.strip()
                if val_s.startswith("["):
                    if val_s.endswith("]"):
                        tools_line_numbers.add(lineno)
                        inner = val_s[1:-1].strip()
                        for piece in inner.split(","):
                            item = _strip_yaml_quotes(piece.strip())
                            if item:
                                tools_with_lines.append((lineno, item))
                                current_block_tools += 1
                        _check_non_empty()
                    else:
                        current_flow_lines = {lineno}
                        inner = val_s[1:].strip()
                        for piece in inner.split(","):
                            item = _strip_yaml_quotes(piece.strip())
                            if item:
                                tools_with_lines.append((lineno, item))
                                current_block_tools += 1
                        mode = "flow"
                elif not val_s:
                    tools_line_numbers.add(lineno)
                    mode = "block"
                else:
                    parse_errors.append(
                        f"{lineno}: agent frontmatter 'tools' must be a list"
                    )

    if mode == "flow":
        tools_line_numbers.update(current_flow_lines)
        parse_errors.append(
            f"{tools_key_lineno}: unclosed flow list for agent frontmatter 'tools'"
        )
    elif mode == "block":
        _check_non_empty()

    parse_err = "; ".join(parse_errors) if parse_errors else None
    return tools_with_lines, tools_line_numbers, parse_err


def _is_allowed_browser_sandbox_read_file(line: str) -> bool:
    if _DISALLOWED_READ_FILE_CONTEXT_RE.search(line):
        return False
    has_ref_anchor = bool(_BROWSER_SANDBOX_REFERENCES_RE.search(line)) or (
        "browser_sandbox" in line
        and bool(_BROWSER_SUBAGENT_RE.search(line))
        and bool(_REFERENCE_STAGING_RE.search(line))
    )
    if not has_ref_anchor:
        return False
    if _READ_FILE_RE.search(line):
        clauses = re.split(r"[,;.]\s+|\b(?:and|or|then)\b", line)
        if not all(
            "browser_sandbox" in clause
            for clause in clauses
            if _READ_FILE_RE.search(clause)
        ):
            return False
    return True


def _iter_layer2_markdown_docs(
    repo_root: Path,
    target_ref: str | None,
    *,
    object_reader: _GitBatchObjectReader | None = None,
    staged_index: StagedIndexSnapshot | None = None,
) -> list[tuple[str, str]]:
    docs: list[tuple[str, str]] = []
    if staged_index is not None:
        rel_paths = [
            rel_posix
            for rel_posix in staged_index.iter_paths(
                prefixes=("README.md", "rules", "agents", "docs", "skills"),
                suffixes=(".md",),
            )
            if not _is_excluded_doc(Path(rel_posix))
            and not (rel_posix.startswith("skills/") and not is_exempt_skill_path(rel_posix))
        ]
        for rel_posix in rel_paths:
            if staged_index.is_staged_symlink(rel_posix):
                raise RuntimeError(
                    f"Unable to read markdown blob staged:{_display_path(rel_posix)}"
                )
            blob = staged_index.read_blob(rel_posix)
            if blob is None:
                raise RuntimeError(
                    f"Unable to read markdown blob staged:{_display_path(rel_posix)}"
                )
            docs.append((rel_posix, blob.decode("utf-8")))
        return docs

    if target_ref is None:
        readme_path = repo_root / "README.md"
        if readme_path.is_file():
            docs.append(("README.md", readme_path.read_text(encoding="utf-8")))
        for top_dir in ("rules", "agents", "docs", "skills"):
            for rel_posix in _walk_markdown_rel_paths(
                repo_root, top_dir, layer2_only=True
            ):
                docs.append(
                    (rel_posix, (repo_root / rel_posix).read_text(encoding="utf-8"))
                )
        return docs

    proc = _run_git(
        repo_root,
        [
            "-c",
            "core.quotePath=false",
            "ls-tree",
            "-r",
            "-z",
            "--name-only",
            target_ref,
            "--",
            "README.md",
            "rules",
            "agents",
            "docs",
            "skills",
        ],
        check=True,
    )
    rel_paths = [
        rel_posix
        for rel_posix in sorted(p for p in proc.stdout.split("\x00") if p)
        if rel_posix.endswith(".md")
        and not _is_excluded_doc(Path(rel_posix))
        and not (rel_posix.startswith("skills/") and not is_exempt_skill_path(rel_posix))
    ]
    if not rel_paths:
        return docs
    with _use_object_reader(repo_root, object_reader) as active_reader:
        for rel_posix in rel_paths:
            blob = active_reader.read_blob(target_ref, rel_posix)
            if blob is None:
                raise RuntimeError(
                    f"Unable to read markdown blob {target_ref}:{_display_path(rel_posix)}"
                )
            docs.append((rel_posix, blob.decode("utf-8")))
    return docs


def check_antigravity_tool_allowlist(
    *,
    repo_root: Path,
    target_ref: str | None = None,
    object_reader: _GitBatchObjectReader | None = None,
    staged_index: StagedIndexSnapshot | None = None,
) -> CheckResult:
    try:
        docs = _iter_layer2_markdown_docs(
            repo_root,
            target_ref,
            object_reader=object_reader,
            staged_index=staged_index,
        )
    except RuntimeError as exc:
        return CheckResult(
            name="antigravity_tool_allowlist",
            status=CheckStatus.FAIL,
            summary=str(exc),
            violations=[str(exc)],
        )
    violations: list[str] = []

    for rel_posix, content in docs:
        display_rel = _display_path(rel_posix)
        tools_line_numbers: set[int] = set()
        if rel_posix.startswith("agents/"):
            tools_with_lines, tools_line_numbers, parse_err = _extract_agent_tools(
                content
            )
            if parse_err is not None:
                violations.append(f"{display_rel}:{parse_err}")
            for lineno, tool_name in tools_with_lines:
                if tool_name not in ANTIGRAVITY_TOOL_ALLOWLIST:
                    violations.append(
                        f"{display_rel}:{lineno}: agent frontmatter tool {tool_name!r} "
                        f"is not in ANTIGRAVITY_TOOL_ALLOWLIST"
                    )

        if not any(tok in content for tok in _ANTIGRAVITY_TOOL_PREFILTER_TOKENS):
            continue
        for lineno, line in enumerate(content.splitlines(), 1):
            if lineno in tools_line_numbers:
                continue
            if not any(tok in line for tok in _ANTIGRAVITY_TOOL_PREFILTER_TOKENS):
                continue
            for pattern_name, pattern in BANNED_ANTIGRAVITY_TOOL_PATTERNS:
                match = pattern.search(line)
                if not match:
                    continue
                if (
                    pattern_name == "legacy_read_file_tool"
                    and _is_allowed_browser_sandbox_read_file(line)
                ):
                    continue
                violations.append(
                    f"{display_rel}:{lineno}: disallowed {pattern_name} ({match.group(0)!r})"
                )
                break

    if violations:
        return CheckResult(
            name="antigravity_tool_allowlist",
            status=CheckStatus.FAIL,
            summary=f"{len(violations)} Antigravity tool allowlist violation(s)",
            violations=violations,
        )

    return CheckResult(
        name="antigravity_tool_allowlist",
        status=CheckStatus.PASS,
        summary=(
            f"Verified {len(docs)} Layer-2 markdown files against "
            f"{len(ANTIGRAVITY_TOOL_ALLOWLIST)} allowlisted Antigravity tools"
        ),
    )
