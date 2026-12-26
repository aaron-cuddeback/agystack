#!/usr/bin/env python3
"""Check and proof-gated update for agystack behavioral and formal verification manifests."""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence, Set as AbstractSet
from pathlib import Path
from typing import TYPE_CHECKING, TypeAlias

if TYPE_CHECKING:
    from tools.guardrails.git_index import StagedIndexSnapshot

REPO_ROOT = Path(__file__).resolve().parents[1]
if (REPO_ROOT / "tools" / "guardrails" / "win_compat.py").is_file() and str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    from tools.guardrails.win_compat import atomic_replace, is_link_or_junction
except ImportError:
    import stat
    import time

    def is_junction(path: Path) -> bool:
        if os.name == "nt":
            is_junc = getattr(os.path, "isjunction", None)
            if callable(is_junc):
                try:
                    return bool(is_junc(path))
                except (OSError, ValueError):
                    return False
            try:
                st = os.lstat(path)
                return bool(
                    getattr(st, "st_reparse_tag", 0)
                    == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
                )
            except (OSError, ValueError):
                return False
        return False

    def is_link_or_junction(path: Path) -> bool:
        return path.is_symlink() or is_junction(path)

    def atomic_replace(src: Path | str, dst: Path | str) -> None:
        attempts = 5 if os.name == "nt" else 1
        for attempt in range(attempts):
            try:
                os.replace(src, dst)
                return
            except PermissionError:
                if os.name != "nt" or attempt >= attempts - 1:
                    raise
                time.sleep(0.05 * (attempt + 1))

BEHAVIORAL_MANIFEST_REL = ".agents/skills/verify-agystack/coverage-manifest.json"
FORMAL_TRACEABILITY_REL = "formal/traceability.json"
FORMAL_SKILL_REL = ".agents/skills/verify-agystack-formal/SKILL.md"
CONTROL_VERIFY_REL = ".agents/skills/verify-agystack/scripts/verify_agystack.py"
FORMAL_ROOT_REL = "formal"

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
HEAD_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
UPDATE_CMD = "uv run python scripts/verification_manifest.py --update --proof <proof.json>"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
HARDCODED_COUNT_RE = re.compile(
    r"(?i)\b\d+\s+(?:tests?|specs?|assertions?|checks?|cases?)\s+(?:passed|passing|failed|failing)\b"
    r"|\b\d+\s*/\s*\d+\s+(?:tests?|passed|passing|checks?)\b"
    r"|\b\d+\s+(?:passed|failed)\b"
)
TLA_DECL_RE = re.compile(r"^(INVARIANT|INVARIANTS|PROPERTY|PROPERTIES)\b(.*)$")
TLA_SECTION_RE = re.compile(
    r"^(SPECIFICATION|INIT|NEXT|CONSTANTS|CONSTANT|INVARIANT|INVARIANTS|"
    r"PROPERTY|PROPERTIES|CONSTRAINT|CONSTRAINTS|ACTION_CONSTRAINT|"
    r"ACTION_CONSTRAINTS|SYMMETRY|VIEW|ALIAS|POSTCONDITION|CHECK_DEADLOCK)\b"
)
TLA_IDENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
EXCLUDED_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "venv",
    }
)

JsonScalar: TypeAlias = str | int | float | bool | None
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]


def _has_symlink_component(root: Path, rel_posix: str) -> bool:
    cur = root
    for part in Path(rel_posix).parts:
        cur = cur / part
        if is_link_or_junction(cur):
            return True
    return False


def _path_exists(
    root: Path,
    rel_posix: str,
    staged_index: StagedIndexSnapshot | None = None,
) -> bool:
    if staged_index is not None:
        return staged_index.has_path(rel_posix)
    return (root / rel_posix).exists() or is_link_or_junction(root / rel_posix)


def _dir_exists(
    root: Path,
    rel_prefix: str,
    staged_index: StagedIndexSnapshot | None = None,
) -> bool:
    if staged_index is not None:
        return staged_index.has_prefix(rel_prefix) and not staged_index.is_staged_symlink(rel_prefix)
    return (root / rel_prefix).is_dir()


def _read_regular_text(
    root: Path,
    rel_posix: str,
    *,
    staged_index: StagedIndexSnapshot | None = None,
) -> tuple[str | None, str | None]:
    if staged_index is not None:
        if staged_index.is_staged_symlink(rel_posix):
            return None, f"{rel_posix} must not be or traverse a symlink"
        if not staged_index.has_path(rel_posix):
            return None, f"missing {rel_posix}"
        blob = staged_index.read_blob(rel_posix)
        if blob is None:
            return None, f"{rel_posix} must be a regular file"
        try:
            return blob.decode("utf-8"), None
        except UnicodeDecodeError as exc:
            return None, f"unreadable {rel_posix} ({exc})"
    if _has_symlink_component(root, rel_posix):
        return None, f"{rel_posix} must not be or traverse a symlink"
    path = root / rel_posix
    if not path.exists():
        return None, f"missing {rel_posix}"
    if not path.is_file():
        return None, f"{rel_posix} must be a regular file"
    try:
        return path.read_text(encoding="utf-8"), None
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"unreadable {rel_posix} ({exc})"


def _normalize_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def sha256_lf_text(text: str) -> str:
    return hashlib.sha256(_normalize_lf(text).encode("utf-8")).hexdigest()


def sha256_lf_file(path: Path) -> str:
    return sha256_lf_text(path.read_text(encoding="utf-8"))


def _is_safe_rel_path(rel: str) -> bool:
    if not rel or rel.startswith("/") or "\\" in rel:
        return False
    parts = rel.split("/")
    return all(part not in {"", ".", ".."} for part in parts)


def _as_strict_int(val: JsonValue) -> int | None:
    if isinstance(val, bool) or not isinstance(val, int) or type(val) is not int:
        return None
    return val


def _strip_tla_block_comments(raw: str) -> str:
    out: list[str] = []
    i = 0
    n = len(raw)
    depth = 0
    while i < n:
        if raw[i : i + 2] == "(*":
            depth += 1
            i += 2
            continue
        if depth > 0 and raw[i : i + 2] == "*)":
            depth -= 1
            i += 2
            continue
        if depth == 0:
            out.append(raw[i])
        elif raw[i] == "\n":
            out.append("\n")
        i += 1
    return "".join(out)


def parse_tla_cfg_properties(cfg_text: str) -> tuple[list[str], list[str]]:
    cleaned = _strip_tla_block_comments(_normalize_lf(cfg_text))
    invariants: list[str] = []
    properties: list[str] = []
    section: str | None = None

    for raw_line in cleaned.splitlines():
        line = raw_line.split("\\*", 1)[0].strip()
        if not line:
            continue
        decl = TLA_DECL_RE.match(line)
        if decl is not None:
            keyword = decl.group(1)
            section = "INVARIANT" if keyword.startswith("INVARIANT") else "PROPERTY"
            rest = decl.group(2).strip()
            tokens = rest.split() if rest else []
        elif TLA_SECTION_RE.match(line) is not None:
            section = None
            continue
        elif section is not None:
            tokens = line.split()
        else:
            continue

        target = invariants if section == "INVARIANT" else properties
        for tok in tokens:
            if TLA_IDENT_RE.fullmatch(tok) is not None and tok not in target:
                target.append(tok)

    return invariants, properties


def _extract_attr_chain(node: ast.AST) -> list[str] | None:
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute):
        prefix = _extract_attr_chain(node.value)
        if prefix is not None:
            return [*prefix, node.attr]
    return None


def _unpack_assign_targets(target: ast.AST) -> list[ast.AST]:
    if isinstance(target, (ast.Tuple, ast.List)):
        items: list[ast.AST] = []
        for elt in target.elts:
            items.extend(_unpack_assign_targets(elt))
        return items
    return [target]


def _iter_scope_exprs(node: ast.AST) -> list[ast.AST]:
    exprs: list[ast.AST] = []
    stack: list[ast.AST] = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        exprs.append(cur)
        stack.extend(ast.iter_child_nodes(cur))
    return exprs


def _iter_scope_stmts(stmts: Sequence[ast.stmt]) -> list[ast.stmt]:
    out: list[ast.stmt] = []
    for stmt in stmts:
        out.append(stmt)
        if isinstance(stmt, ast.If):
            out.extend(_iter_scope_stmts(stmt.body))
            out.extend(_iter_scope_stmts(stmt.orelse))
        elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            out.extend(_iter_scope_stmts(stmt.body))
            out.extend(_iter_scope_stmts(stmt.orelse))
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            out.extend(_iter_scope_stmts(stmt.body))
        elif isinstance(stmt, ast.Try):
            out.extend(_iter_scope_stmts(stmt.body))
            for handler in stmt.handlers:
                out.extend(_iter_scope_stmts(handler.body))
            out.extend(_iter_scope_stmts(stmt.orelse))
            out.extend(_iter_scope_stmts(stmt.finalbody))
        elif hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar):
            out.extend(_iter_scope_stmts(stmt.body))
            for handler in stmt.handlers:
                out.extend(_iter_scope_stmts(handler.body))
            out.extend(_iter_scope_stmts(stmt.orelse))
            out.extend(_iter_scope_stmts(stmt.finalbody))
        elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
            for case in stmt.cases:
                out.extend(_iter_scope_stmts(case.body))
    return out


def _detect_symbol_rebinding(
    tree: ast.Module,
    parts: list[str],
    resolved_nodes: list[ast.stmt],
) -> str | None:
    symbol = ".".join(parts)
    resolved_ids = {id(n) for n in resolved_nodes}

    for stmt in _iter_scope_stmts(tree.body):
        if id(stmt) in resolved_ids:
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if stmt.name == parts[0]:
                return f"symbol {symbol!r} has duplicate or conditional definition at line {stmt.lineno}"
            continue
        if isinstance(stmt, ast.Assign):
            targets: list[ast.AST] = []
            for raw_t in stmt.targets:
                targets.extend(_unpack_assign_targets(raw_t))
        elif isinstance(stmt, ast.AnnAssign):
            targets = _unpack_assign_targets(stmt.target) if stmt.value is not None else []
        elif isinstance(stmt, ast.AugAssign):
            targets = _unpack_assign_targets(stmt.target)
        elif isinstance(stmt, ast.Delete):
            targets = []
            for raw_t in stmt.targets:
                targets.extend(_unpack_assign_targets(raw_t))
        else:
            targets = []

        for t in targets:
            chain = _extract_attr_chain(t)
            if chain is not None and 1 <= len(chain) <= len(parts) and chain == parts[: len(chain)]:
                return f"symbol {symbol!r} is rebound or deleted at line {stmt.lineno}"

        for expr in _iter_scope_exprs(stmt):
            if (
                isinstance(expr, ast.Call)
                and isinstance(expr.func, ast.Name)
                and expr.func.id in ("setattr", "delattr")
                and len(expr.args) >= 2
            ):
                obj_chain = _extract_attr_chain(expr.args[0])
                attr_arg = expr.args[1]
                if (
                    obj_chain is not None
                    and isinstance(attr_arg, ast.Constant)
                    and isinstance(attr_arg.value, str)
                ):
                    full_chain = [*obj_chain, attr_arg.value]
                    if len(full_chain) <= len(parts) and full_chain == parts[: len(full_chain)]:
                        return f"symbol {symbol!r} mutated via {expr.func.id} at line {expr.lineno}"

    for depth, parent_node in enumerate(resolved_nodes[:-1]):
        if not isinstance(parent_node, ast.ClassDef):
            continue
        child_name = parts[depth + 1]
        for stmt in _iter_scope_stmts(parent_node.body):
            if id(stmt) in resolved_ids:
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if stmt.name == child_name:
                    return (
                        f"symbol {symbol!r} has duplicate or conditional definition "
                        f"in class at line {stmt.lineno}"
                    )
                continue
            if isinstance(stmt, ast.Assign):
                c_targets: list[ast.AST] = []
                for raw_t in stmt.targets:
                    c_targets.extend(_unpack_assign_targets(raw_t))
            elif isinstance(stmt, ast.AnnAssign):
                c_targets = _unpack_assign_targets(stmt.target) if stmt.value is not None else []
            elif isinstance(stmt, ast.AugAssign):
                c_targets = _unpack_assign_targets(stmt.target)
            elif isinstance(stmt, ast.Delete):
                c_targets = []
                for raw_t in stmt.targets:
                    c_targets.extend(_unpack_assign_targets(raw_t))
            else:
                c_targets = []
            for t in c_targets:
                if isinstance(t, ast.Name) and t.id == child_name:
                    return f"symbol {symbol!r} is rebound inside class at line {stmt.lineno}"

    return None


def extract_python_symbol_source(text: str, symbol: str) -> tuple[str | None, str | None]:
    normalized = _normalize_lf(text)
    if not symbol or any(not part for part in symbol.split(".")):
        return None, f"invalid Python symbol {symbol!r}"
    try:
        tree = ast.parse(normalized)
    except SyntaxError as exc:
        return None, f"syntax error parsing Python source ({exc})"

    parts = symbol.split(".")
    container_body: list[ast.stmt] = tree.body
    resolved_nodes: list[ast.stmt] = []
    for idx, part in enumerate(parts):
        is_last = idx == len(parts) - 1
        allowed_types = (
            (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            if is_last
            else (ast.ClassDef,)
        )
        matches = [
            node
            for node in container_body
            if isinstance(node, allowed_types) and node.name == part
        ]
        if not matches:
            return None, f"symbol {symbol!r} not found"
        if len(matches) != 1:
            return None, f"symbol {symbol!r} matched {len(matches)} definitions"
        target = matches[0]
        resolved_nodes.append(target)
        if is_last:
            rebind_err = _detect_symbol_rebinding(tree, parts, resolved_nodes)
            if rebind_err is not None:
                return None, rebind_err
            end_line = target.end_lineno
            if end_line is None:
                return None, f"symbol {symbol!r} missing end_lineno"
            decs = getattr(target, "decorator_list", [])
            start_line = min([d.lineno for d in decs] + [target.lineno])
            lines = normalized.splitlines()
            return "\n".join(lines[start_line - 1 : end_line]), None
        assert isinstance(target, ast.ClassDef)
        container_body = target.body
    return None, f"symbol {symbol!r} not found"


def _is_test_module_filename(name: str) -> bool:
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or name.endswith(".test.ts")
        or name.endswith(".test-helper.ts")
        or name.endswith(".compile.ts")
    )


def discover_runtime_modules(
    root: Path,
    *,
    staged_index: StagedIndexSnapshot | None = None,
) -> list[str]:
    modules: set[str] = set()

    if staged_index is not None:
        for rel in staged_index.entries:
            parts = rel.split("/")
            if len(parts) < 2:
                continue
            if any(part in EXCLUDED_DIRS for part in parts[:-1]):
                continue
            name = parts[-1]
            if _is_test_module_filename(name):
                continue
            if staged_index.is_staged_symlink(rel):
                continue
            suffix = Path(name).suffix
            if rel.startswith("scripts/") and suffix in {".py", ".sh"}:
                modules.add(rel)
            elif rel.startswith("skills/setup-agystack/scripts/") and suffix == ".py":
                modules.add(rel)
            elif rel.startswith("skills/cloud-swarm/scripts/"):
                sub = rel[len("skills/cloud-swarm/scripts/") :]
                top = sub.split("/", 1)[0]
                if top not in {"skills", "rules", "agents"} and suffix == ".py":
                    modules.add(rel)
            elif rel.startswith("skills/poteto-mode/scripts/watch-pr/") and (
                suffix == ".ts" or name == "watch-pr"
            ):
                modules.add(rel)
            elif rel.startswith("skills/poteto-mode/scripts/hooks/") and suffix == ".py":
                modules.add(rel)
            elif rel.startswith("tools/guardrails/") and suffix in {".py", ".sh"}:
                modules.add(rel)
        return sorted(modules)

    def _walk_dir(
        rel_base: str,
        exts: set[str],
        extra_excluded: set[str] | None = None,
        exact_names: set[str] | None = None,
    ) -> None:
        excluded_top = extra_excluded or set()
        allowed_names = exact_names or set()
        base = root / rel_base
        if is_link_or_junction(base) or not base.is_dir():
            return
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            cur = Path(dirpath)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in EXCLUDED_DIRS
                and not (cur == base and d in excluded_top)
                and not is_link_or_junction(cur / d)
            )
            for name in sorted(filenames):
                if _is_test_module_filename(name):
                    continue
                fp = cur / name
                if is_link_or_junction(fp) or not fp.is_file():
                    continue
                if fp.suffix in exts or name in allowed_names:
                    modules.add(fp.relative_to(root).as_posix())

    _walk_dir("scripts", {".py", ".sh"})
    _walk_dir("skills/setup-agystack/scripts", {".py"})
    _walk_dir(
        "skills/cloud-swarm/scripts",
        {".py"},
        extra_excluded={"skills", "rules", "agents"},
    )
    _walk_dir(
        "skills/poteto-mode/scripts/watch-pr",
        {".ts"},
        exact_names={"watch-pr"},
    )
    _walk_dir("skills/poteto-mode/scripts/hooks", {".py"})
    _walk_dir("tools/guardrails", {".py", ".sh"})
    return sorted(modules)


def discover_formal_model_dirs(
    root: Path,
    *,
    staged_index: StagedIndexSnapshot | None = None,
) -> list[str]:
    if staged_index is not None:
        if staged_index.is_staged_symlink(FORMAL_ROOT_REL):
            return []
        slugs_set: set[str] = set()
        prefix = f"{FORMAL_ROOT_REL}/"
        for rel in staged_index.entries:
            if not rel.startswith(prefix):
                continue
            parts = rel.split("/")
            if len(parts) != 3:
                continue
            slug, fname = parts[1], parts[2]
            if slug in EXCLUDED_DIRS or slug == "lib" or not fname.endswith(".tla"):
                continue
            if staged_index.is_staged_symlink(f"{FORMAL_ROOT_REL}/{slug}") or staged_index.is_staged_symlink(rel):
                continue
            slugs_set.add(slug)
        return sorted(slugs_set)

    formal_root = root / FORMAL_ROOT_REL
    if is_link_or_junction(formal_root) or not formal_root.is_dir():
        return []
    slugs: list[str] = []
    for child in sorted(formal_root.iterdir()):
        if is_link_or_junction(child) or not child.is_dir() or child.name in EXCLUDED_DIRS:
            continue
        if child.name == "lib":
            continue
        has_tla = any(
            not is_link_or_junction(item) and item.is_file() and item.suffix == ".tla"
            for item in child.iterdir()
        )
        if has_tla:
            slugs.append(child.name)
    return slugs


def _extract_verify_features_and_drivers(
    verify_py_text: str,
) -> tuple[list[str], list[str], str | None]:
    try:
        tree = ast.parse(_normalize_lf(verify_py_text))
    except SyntaxError as exc:
        return [], [], f"syntax error in {CONTROL_VERIFY_REL}: {exc}"

    def _extract_seq_strs(node: ast.AST) -> list[str] | None:
        if not isinstance(node, (ast.Tuple, ast.List)):
            return None
        out: list[str] = []
        for elt in node.elts:
            if not isinstance(elt, ast.Constant) or not isinstance(elt.value, str) or not elt.value:
                return None
            out.append(elt.value)
        return out

    def _extract_dict_keys(node: ast.AST) -> list[str] | None:
        if not isinstance(node, ast.Dict):
            return None
        out: list[str] = []
        for key in node.keys:
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str) or not key.value:
                return None
            out.append(key.value)
        return out

    found_features: list[str] | None = None
    found_drivers: list[str] | None = None

    for stmt in tree.body:
        targets: list[ast.AST] = []
        value_node: ast.AST | None = None
        if isinstance(stmt, ast.Assign):
            targets = list(stmt.targets)
            value_node = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
            value_node = stmt.value
        if value_node is None:
            continue
        for target in targets:
            if not isinstance(target, ast.Name):
                continue
            if target.id == "FEATURES":
                seq = _extract_seq_strs(value_node)
                if seq is None or not seq or len(seq) != len(set(seq)):
                    return [], [], f"{CONTROL_VERIFY_REL} FEATURES must be a non-empty unique string tuple/list"
                found_features = seq
            elif target.id == "FEATURE_DRIVERS":
                keys = _extract_dict_keys(value_node)
                if keys is None or not keys or len(keys) != len(set(keys)):
                    return [], [], f"{CONTROL_VERIFY_REL} FEATURE_DRIVERS must be a non-empty string-keyed dict"
                found_drivers = keys

    if found_features is None or found_drivers is None:
        return (
            [],
            [],
            f"{CONTROL_VERIFY_REL} must declare non-empty FEATURES and FEATURE_DRIVERS",
        )
    if set(found_features) != set(found_drivers):
        return (
            [],
            [],
            f"{CONTROL_VERIFY_REL} FEATURES {sorted(found_features)!r} != FEATURE_DRIVERS {sorted(found_drivers)!r}",
        )
    return found_features, found_drivers, None


def _extract_makefile_target_recipe(makefile_text: str, target_name: str) -> list[str]:
    lines = _normalize_lf(makefile_text).splitlines()
    in_target = False
    recipe: list[str] = []
    header_re = re.compile(rf"^{re.escape(target_name)}\s*:(?![=:])")
    for line in lines:
        if not in_target:
            if header_re.match(line):
                in_target = True
            continue
        if line.startswith((">", "\t")):
            recipe.append(line[1:].strip())
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        break
    return recipe


def _load_json_object(
    root: Path,
    rel_posix: str,
    prefix: str,
    violations: list[str],
    *,
    staged_index: StagedIndexSnapshot | None = None,
) -> dict[str, JsonValue] | None:
    text, err = _read_regular_text(root, rel_posix, staged_index=staged_index)
    if err is not None or text is None:
        violations.append(f"{prefix}: {err}")
        return None
    try:
        parsed: JsonValue = json.loads(text)
    except json.JSONDecodeError as exc:
        violations.append(f"{prefix}: invalid JSON in {rel_posix} ({exc})")
        return None
    if not isinstance(parsed, dict):
        violations.append(f"{prefix}: {rel_posix} root must be a JSON object")
        return None
    return parsed


def _require_string_list(
    obj: dict[str, JsonValue],
    key: str,
    label: str,
    prefix: str,
    violations: list[str],
    *,
    allow_empty: bool = False,
) -> list[str] | None:
    val = obj.get(key)
    if not isinstance(val, list):
        violations.append(f"{prefix}: {label}.{key} must be a list of strings")
        return None
    out: list[str] = []
    for item in val:
        if not isinstance(item, str) or not item:
            violations.append(f"{prefix}: {label}.{key} contains non-string or empty entry")
            return None
        if item in out:
            violations.append(f"{prefix}: {label}.{key} contains duplicate entry {item!r}")
            return None
        out.append(item)
    if not allow_empty and not out:
        violations.append(f"{prefix}: {label}.{key} must not be empty")
        return None
    return out


def check_behavioral_manifest(
    root: Path,
    violations: list[str],
    *,
    expected_feature_slugs: Sequence[str] | None = None,
    staged_index: StagedIndexSnapshot | None = None,
) -> dict[str, JsonValue] | None:
    manifest_exists = _path_exists(root, BEHAVIORAL_MANIFEST_REL, staged_index)
    has_verify_skill = _dir_exists(root, ".agents/skills/verify-agystack", staged_index)
    has_runtime_tree = (
        _dir_exists(root, "scripts", staged_index)
        or _dir_exists(root, "skills", staged_index)
        or has_verify_skill
        or manifest_exists
    )

    if not manifest_exists:
        if has_runtime_tree:
            violations.append(
                f"verify-manifest-missing: missing {BEHAVIORAL_MANIFEST_REL}; run {UPDATE_CMD}"
            )
        return None

    doc = _load_json_object(
        root,
        BEHAVIORAL_MANIFEST_REL,
        "verify-manifest-schema",
        violations,
        staged_index=staged_index,
    )
    if doc is None:
        return None

    if _as_strict_int(doc.get("schema_version")) != 1:
        violations.append(
            f"verify-manifest-schema: {BEHAVIORAL_MANIFEST_REL} schema_version must be 1"
        )
        return None

    features_raw = doc.get("features")
    modules_raw = doc.get("modules")
    if not isinstance(features_raw, dict) or not features_raw:
        violations.append(
            f"verify-manifest-schema: {BEHAVIORAL_MANIFEST_REL} features must be a non-empty object"
        )
        return None
    if not isinstance(modules_raw, dict) or not modules_raw:
        violations.append(
            f"verify-manifest-schema: {BEHAVIORAL_MANIFEST_REL} modules must be a non-empty object"
        )
        return None

    feature_slugs = set(features_raw.keys())
    for slug in sorted(feature_slugs):
        if SLUG_RE.fullmatch(slug) is None:
            violations.append(
                f"verify-manifest-schema: invalid feature slug {slug!r} in {BEHAVIORAL_MANIFEST_REL}"
            )

    if expected_feature_slugs is not None:
        drive_slugs = list(expected_feature_slugs)
        for slug in sorted(set(drive_slugs) - feature_slugs):
            violations.append(
                f"verify-manifest-feature-parity: {BEHAVIORAL_MANIFEST_REL} missing feature {slug!r} from verify_agystack.py"
            )
        for slug in sorted(feature_slugs - set(drive_slugs)):
            violations.append(
                f"verify-manifest-feature-parity: {BEHAVIORAL_MANIFEST_REL} lists unknown feature {slug!r} not in verify_agystack.py"
            )
    elif has_runtime_tree:
        ctrl_text, ctrl_err = _read_regular_text(
            root, CONTROL_VERIFY_REL, staged_index=staged_index
        )
        if ctrl_err is not None or ctrl_text is None:
            violations.append(
                f"verify-manifest-feature-parity: {ctrl_err}"
            )
        else:
            drive_slugs, _driver_keys, parity_err = _extract_verify_features_and_drivers(ctrl_text)
            if parity_err is not None:
                violations.append(f"verify-manifest-feature-parity: {parity_err}")
            else:
                for slug in sorted(set(drive_slugs) - feature_slugs):
                    violations.append(
                        f"verify-manifest-feature-parity: {BEHAVIORAL_MANIFEST_REL} missing feature {slug!r} from verify_agystack.py"
                    )
                for slug in sorted(feature_slugs - set(drive_slugs)):
                    violations.append(
                        f"verify-manifest-feature-parity: {BEHAVIORAL_MANIFEST_REL} lists unknown feature {slug!r} not in verify_agystack.py"
                    )

    for rel_path, entry in sorted(modules_raw.items()):
        if not _is_safe_rel_path(rel_path):
            violations.append(
                f"verify-manifest-schema: unsafe module path {rel_path!r} in {BEHAVIORAL_MANIFEST_REL}"
            )
            continue
        if _is_test_module_filename(Path(rel_path).name):
            violations.append(
                f"verify-manifest-schema: test file {rel_path!r} must not be mapped as a runtime module"
            )
            continue
        if not isinstance(entry, dict):
            violations.append(
                f"verify-manifest-schema: module entry {rel_path!r} must be an object"
            )
            continue
        digest = entry.get("sha256")
        if not isinstance(digest, str) or HEX64_RE.fullmatch(digest) is None:
            violations.append(
                f"verify-manifest-schema: module {rel_path!r} sha256 must be 64 lowercase hex chars"
            )
            continue
        mod_features = _require_string_list(
            entry, "features", f"modules[{rel_path!r}]", "verify-manifest-schema", violations
        )
        if mod_features is not None:
            for feat in mod_features:
                if feat not in feature_slugs:
                    violations.append(
                        f"verify-manifest-schema: module {rel_path!r} references unknown feature {feat!r}"
                    )
        _require_string_list(
            entry,
            "formal_models",
            f"modules[{rel_path!r}]",
            "verify-manifest-schema",
            violations,
            allow_empty=True,
        )

        mod_text, mod_err = _read_regular_text(root, rel_path, staged_index=staged_index)
        if mod_err is not None or mod_text is None:
            violations.append(f"verify-manifest-missing-module: {mod_err}")
            continue
        actual = sha256_lf_text(mod_text)
        if actual != digest:
            violations.append(
                f"verify-manifest-stale-module: {rel_path} changed since last behavioral verification "
                f"(expected {digest[:12]}, got {actual[:12]}); re-run verify_agystack.py and {UPDATE_CMD}"
            )

    discovered = set(discover_runtime_modules(root, staged_index=staged_index))
    covered = set(modules_raw.keys())
    for missing_mod in sorted(discovered - covered):
        violations.append(
            f"verify-manifest-uncovered-module: runtime module {missing_mod} is not covered in "
            f"{BEHAVIORAL_MANIFEST_REL}; add verification coverage and update the manifest"
        )

    return doc


def _check_dangling_behavioral_formal_backlinks(
    behavioral_doc: dict[str, JsonValue] | None,
    model_to_sources: Mapping[str, AbstractSet[str]],
    violations: list[str],
) -> None:
    if behavioral_doc is None:
        return
    b_modules_raw = behavioral_doc.get("modules")
    if not isinstance(b_modules_raw, dict):
        return
    for src, mod_entry in sorted(b_modules_raw.items()):
        if not isinstance(mod_entry, dict):
            continue
        mod_formals = mod_entry.get("formal_models")
        if not isinstance(mod_formals, list):
            continue
        for model_ref in mod_formals:
            if not isinstance(model_ref, str):
                continue
            if model_ref not in model_to_sources:
                violations.append(
                    f"traceability-bidirectional: {BEHAVIORAL_MANIFEST_REL} module {src} references unknown formal model {model_ref!r}"
                )
            elif src not in model_to_sources[model_ref]:
                violations.append(
                    f"traceability-bidirectional: {BEHAVIORAL_MANIFEST_REL} module {src} claims formal model {model_ref!r} which does not list {src}"
                )


def check_formal_traceability(
    root: Path,
    violations: list[str],
    *,
    behavioral_doc: dict[str, JsonValue] | None = None,
    staged_index: StagedIndexSnapshot | None = None,
) -> dict[str, JsonValue] | None:
    discovered_models = discover_formal_model_dirs(root, staged_index=staged_index)
    trace_exists = _path_exists(root, FORMAL_TRACEABILITY_REL, staged_index)

    if not trace_exists:
        if discovered_models:
            violations.append(
                f"formal-traceability-missing: missing {FORMAL_TRACEABILITY_REL} for formal models "
                f"{discovered_models}; run {UPDATE_CMD}"
            )
        _check_dangling_behavioral_formal_backlinks(behavioral_doc, {}, violations)
        return None

    doc = _load_json_object(
        root,
        FORMAL_TRACEABILITY_REL,
        "formal-traceability-schema",
        violations,
        staged_index=staged_index,
    )
    if doc is None:
        _check_dangling_behavioral_formal_backlinks(behavioral_doc, {}, violations)
        return None

    if _as_strict_int(doc.get("schema_version")) != 1:
        violations.append(
            f"formal-traceability-schema: {FORMAL_TRACEABILITY_REL} schema_version must be 1"
        )
        _check_dangling_behavioral_formal_backlinks(behavioral_doc, {}, violations)
        return None

    models_raw = doc.get("models")
    if not isinstance(models_raw, dict) or not models_raw:
        violations.append(
            f"formal-traceability-schema: {FORMAL_TRACEABILITY_REL} models must be a non-empty object"
        )
        _check_dangling_behavioral_formal_backlinks(behavioral_doc, {}, violations)
        return None

    registered_slugs = set(models_raw.keys())
    discovered_set = set(discovered_models)
    for unregistered in sorted(discovered_set - registered_slugs):
        violations.append(
            f"formal-traceability-unregistered-model: {FORMAL_ROOT_REL}/{unregistered} is not listed in {FORMAL_TRACEABILITY_REL}"
        )
    for missing_dir in sorted(registered_slugs - discovered_set):
        violations.append(
            f"formal-traceability-missing-model: registered model {missing_dir!r} has no .tla directory under {FORMAL_ROOT_REL}/"
        )

    makefile_recipe: list[str] | None = None
    makefile_present = (
        (staged_index.has_path("Makefile") and not staged_index.is_staged_symlink("Makefile"))
        if staged_index is not None
        else ((root / "Makefile").is_file() and not is_link_or_junction(root / "Makefile"))
    )
    if makefile_present:
        mk_text, mk_err = _read_regular_text(root, "Makefile", staged_index=staged_index)
        if mk_err is None and mk_text is not None:
            makefile_recipe = _extract_makefile_target_recipe(mk_text, "test-formal")

    formal_skill_text: str | None = None
    if _dir_exists(root, ".agents/skills", staged_index):
        sk_text, sk_err = _read_regular_text(
            root, FORMAL_SKILL_REL, staged_index=staged_index
        )
        if sk_err is not None or sk_text is None:
            violations.append(f"formal-skill-missing: {sk_err}")
        else:
            formal_skill_text = sk_text
            count_hit = HARDCODED_COUNT_RE.search(sk_text)
            if count_hit is not None:
                violations.append(
                    f"formal-skill-hardcoded-counts: {FORMAL_SKILL_REL} contains hardcoded count {count_hit.group(0)!r}"
                )

    model_to_sources: dict[str, set[str]] = {}
    model_to_features: dict[str, list[str]] = {}

    for slug, model_raw in sorted(models_raw.items()):
        if SLUG_RE.fullmatch(slug) is None:
            violations.append(f"formal-traceability-schema: invalid model slug {slug!r}")
            continue
        if not isinstance(model_raw, dict):
            violations.append(f"formal-traceability-schema: models[{slug!r}] must be an object")
            continue

        model_prefix = f"{FORMAL_ROOT_REL}/{slug}/"
        spec_rel = model_raw.get("spec")
        check_rel = model_raw.get("check_script")
        trace_rel = model_raw.get("trace_validator")
        if not isinstance(spec_rel, str) or not _is_safe_rel_path(spec_rel) or not spec_rel.startswith(model_prefix):
            violations.append(
                f"formal-traceability-schema: models[{slug!r}].spec must be a safe path under {model_prefix}"
            )
            continue
        if not isinstance(check_rel, str) or not _is_safe_rel_path(check_rel) or check_rel != f"{model_prefix}check.sh":
            violations.append(
                f"formal-traceability-schema: models[{slug!r}].check_script must be {model_prefix}check.sh"
            )
            continue
        if not isinstance(trace_rel, str) or not _is_safe_rel_path(trace_rel) or not trace_rel.startswith(model_prefix):
            violations.append(
                f"formal-traceability-schema: models[{slug!r}].trace_validator must be a safe path under {model_prefix}"
            )
            continue

        _, spec_err = _read_regular_text(root, spec_rel, staged_index=staged_index)
        if spec_err is not None:
            violations.append(f"formal-traceability-artifact: {spec_err}")
        check_text, check_err = _read_regular_text(root, check_rel, staged_index=staged_index)
        if check_err is not None or check_text is None:
            violations.append(f"formal-traceability-artifact: {check_err}")
        trace_text, trace_err = _read_regular_text(root, trace_rel, staged_index=staged_index)
        if trace_err is not None or trace_text is None:
            violations.append(f"formal-traceability-artifact: {trace_err}")
        else:
            if "tlc2.TLC" not in trace_text and "validate_tla_trace" not in trace_text:
                violations.append(
                    f"formal-conformance-missing: {trace_rel} must invoke TLC trace conformance"
                )
            if check_text is not None and Path(trace_rel).name not in check_text:
                violations.append(
                    f"formal-conformance-unwired: {check_rel} must run {Path(trace_rel).name}"
                )

        base_cfgs = _require_string_list(
            model_raw, "base_cfgs", f"models[{slug!r}]", "formal-traceability-schema", violations
        )
        safety_invariants = _require_string_list(
            model_raw,
            "safety_invariants",
            f"models[{slug!r}]",
            "formal-traceability-schema",
            violations,
        )
        liveness_props = _require_string_list(
            model_raw,
            "liveness_properties",
            f"models[{slug!r}]",
            "formal-traceability-schema",
            violations,
        )
        source_modules = _require_string_list(
            model_raw,
            "source_modules",
            f"models[{slug!r}]",
            "formal-traceability-schema",
            violations,
        )
        behavioral_features = _require_string_list(
            model_raw,
            "behavioral_features",
            f"models[{slug!r}]",
            "formal-traceability-schema",
            violations,
        )

        if base_cfgs is not None:
            cfg_invs: set[str] = set()
            cfg_props: set[str] = set()
            for cfg_rel in base_cfgs:
                if not _is_safe_rel_path(cfg_rel) or not cfg_rel.startswith(model_prefix):
                    violations.append(
                        f"formal-traceability-schema: {cfg_rel} must be a safe path under {model_prefix}"
                    )
                    continue
                cfg_text, cfg_err = _read_regular_text(root, cfg_rel, staged_index=staged_index)
                if cfg_err is not None or cfg_text is None:
                    violations.append(f"formal-traceability-artifact: {cfg_err}")
                    continue
                if check_text is not None and Path(cfg_rel).name not in check_text:
                    violations.append(
                        f"formal-base-cfg-unwired: {check_rel} must run base cfg {Path(cfg_rel).name}"
                    )
                invs, props = parse_tla_cfg_properties(cfg_text)
                cfg_invs.update(inv for inv in invs if inv != "TypeOK")
                cfg_props.update(props)
            if safety_invariants is not None:
                reg_invs = set(safety_invariants)
                for missing_inv in sorted(cfg_invs - reg_invs):
                    violations.append(
                        f"formal-property-drift: {slug} base cfg invariant {missing_inv!r} missing from safety_invariants"
                    )
                for extra_inv in sorted(reg_invs - cfg_invs):
                    violations.append(
                        f"formal-property-drift: {slug} safety_invariants lists {extra_inv!r} not enforced in base_cfgs"
                    )
            if liveness_props is not None:
                reg_props = set(liveness_props)
                for missing_prop in sorted(cfg_props - reg_props):
                    violations.append(
                        f"formal-property-drift: {slug} base cfg property {missing_prop!r} missing from liveness_properties"
                    )
                for extra_prop in sorted(reg_props - cfg_props):
                    violations.append(
                        f"formal-property-drift: {slug} liveness_properties lists {extra_prop!r} not enforced in base_cfgs"
                    )

        mut_raw = model_raw.get("mutation_cfgs")
        if not isinstance(mut_raw, dict) or not mut_raw:
            violations.append(
                f"formal-non-vacuity-missing: models[{slug!r}].mutation_cfgs must be a non-empty object"
            )
        elif safety_invariants is not None and liveness_props is not None:
            declared_rules = set(safety_invariants) | set(liveness_props)
            base_cfg_set = set(base_cfgs or [])
            for rule, mut_cfg in sorted(mut_raw.items()):
                if rule not in declared_rules:
                    violations.append(
                        f"formal-non-vacuity-invalid: {slug} mutation rule {rule!r} is not in safety_invariants or liveness_properties"
                    )
                    continue
                if (
                    not isinstance(mut_cfg, str)
                    or not _is_safe_rel_path(mut_cfg)
                    or not mut_cfg.startswith(model_prefix)
                ):
                    violations.append(
                        f"formal-non-vacuity-missing: {slug} rule {rule!r} missing safe mutation cfg under {model_prefix}"
                    )
                    continue
                if mut_cfg in base_cfg_set:
                    violations.append(
                        f"formal-non-vacuity-invalid: {slug} rule {rule!r} mutation cfg {mut_cfg} cannot be a base cfg"
                    )
                    continue
                _, mut_err = _read_regular_text(root, mut_cfg, staged_index=staged_index)
                if mut_err is not None:
                    violations.append(f"formal-non-vacuity-missing: {mut_err}")
                    continue
                if check_text is not None and Path(mut_cfg).name not in check_text:
                    violations.append(
                        f"formal-non-vacuity-unwired: {check_rel} must run mutation cfg {Path(mut_cfg).name} for {rule!r}"
                    )

        if makefile_recipe is not None:
            expected_fragment = f"{FORMAL_ROOT_REL}/{slug}/check.sh"
            if not any(expected_fragment in line for line in makefile_recipe):
                violations.append(
                    f"formal-makefile-unwired: Makefile test-formal target does not run {expected_fragment}"
                )

        if formal_skill_text is not None:
            slug_re = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(slug)}(?![A-Za-z0-9_-])")
            if slug_re.search(formal_skill_text) is None:
                violations.append(
                    f"formal-skill-parity: {FORMAL_SKILL_REL} missing formal model {slug!r}"
                )

        if source_modules is not None:
            model_to_sources[slug] = set(source_modules)
            for src in source_modules:
                if not _is_safe_rel_path(src):
                    violations.append(
                        f"formal-traceability-schema: unsafe source module path {src!r} in {slug}"
                    )
                    continue
                _, src_err = _read_regular_text(root, src, staged_index=staged_index)
                if src_err is not None:
                    violations.append(f"formal-traceability-source: {src_err}")

        if behavioral_features is not None:
            model_to_features[slug] = behavioral_features

        symbols_raw = model_raw.get("modeled_symbols")
        if not isinstance(symbols_raw, list) or not symbols_raw:
            violations.append(
                f"formal-traceability-schema: models[{slug!r}].modeled_symbols must be a non-empty list"
            )
        else:
            seen_syms: set[tuple[str, str]] = set()
            source_cache: dict[str, str] = {}
            for sym_item in symbols_raw:
                if not isinstance(sym_item, dict):
                    violations.append(
                        f"formal-traceability-schema: models[{slug!r}].modeled_symbols entries must be objects"
                    )
                    continue
                sym_file = sym_item.get("file")
                sym_name = sym_item.get("symbol")
                sym_sha = sym_item.get("sha256")
                if (
                    not isinstance(sym_file, str)
                    or not isinstance(sym_name, str)
                    or not _is_safe_rel_path(sym_file)
                    or not isinstance(sym_sha, str)
                    or HEX64_RE.fullmatch(sym_sha) is None
                ):
                    violations.append(
                        f"formal-traceability-schema: invalid modeled_symbols entry in {slug!r}"
                    )
                    continue
                if source_modules is not None and sym_file not in source_modules:
                    violations.append(
                        f"formal-traceability-schema: {slug} modeled symbol file {sym_file} must be listed in source_modules"
                    )
                key = (sym_file, sym_name)
                if key in seen_syms:
                    violations.append(
                        f"formal-traceability-schema: duplicate modeled symbol {sym_file}::{sym_name} in {slug}"
                    )
                    continue
                seen_syms.add(key)

                if sym_file not in source_cache:
                    file_text, file_err = _read_regular_text(
                        root, sym_file, staged_index=staged_index
                    )
                    if file_err is not None or file_text is None:
                        violations.append(f"formal-symbol-missing: {slug} {file_err}")
                        continue
                    source_cache[sym_file] = file_text
                extracted, ext_err = extract_python_symbol_source(source_cache[sym_file], sym_name)
                if ext_err is not None or extracted is None:
                    violations.append(
                        f"formal-symbol-missing: {slug} {sym_file}::{sym_name} ({ext_err})"
                    )
                    continue
                actual_sha = sha256_lf_text(extracted)
                if actual_sha != sym_sha:
                    violations.append(
                        f"formal-symbol-stale: {slug} modeled symbol {sym_file}::{sym_name} changed "
                        f"(expected {sym_sha[:12]}, got {actual_sha[:12]}); re-verify {FORMAL_ROOT_REL}/{slug}/check.sh "
                        f"and run {UPDATE_CMD} --formal-proof <{slug}.proof.json>"
                    )

    if behavioral_doc is not None:
        b_features_raw = behavioral_doc.get("features")
        b_modules_raw = behavioral_doc.get("modules")
        if isinstance(b_features_raw, dict) and isinstance(b_modules_raw, dict):
            b_features = set(b_features_raw.keys())
            for slug, srcs in sorted(model_to_sources.items()):
                for src in sorted(srcs):
                    mod_entry = b_modules_raw.get(src)
                    if not isinstance(mod_entry, dict):
                        violations.append(
                            f"traceability-bidirectional: formal model {slug!r} source {src} missing from {BEHAVIORAL_MANIFEST_REL}"
                        )
                        continue
                    mod_formals = mod_entry.get("formal_models")
                    if not isinstance(mod_formals, list) or slug not in mod_formals:
                        violations.append(
                            f"traceability-bidirectional: {BEHAVIORAL_MANIFEST_REL} module {src} missing back-link to formal model {slug!r}"
                        )
                for feat in model_to_features.get(slug, []):
                    if feat not in b_features:
                        violations.append(
                            f"traceability-bidirectional: formal model {slug!r} references unknown behavioral feature {feat!r}"
                        )
                        continue
                    linked = False
                    for src in srcs:
                        mod_entry = b_modules_raw.get(src)
                        if isinstance(mod_entry, dict):
                            m_feats = mod_entry.get("features")
                            if isinstance(m_feats, list) and feat in m_feats:
                                linked = True
                                break
                    if not linked:
                        violations.append(
                            f"traceability-bidirectional: formal model {slug!r} feature {feat!r} does not cover any of its source_modules"
                        )

            _check_dangling_behavioral_formal_backlinks(
                behavioral_doc, model_to_sources, violations
            )

    return doc


def check_verification_manifests(
    root: Path,
    *,
    expected_feature_slugs: Sequence[str] | None = None,
    staged: bool = False,
    staged_index: StagedIndexSnapshot | None = None,
) -> list[str]:
    violations: list[str] = []
    if staged and staged_index is None:
        from tools.guardrails.git_index import StagedIndexSnapshot

        ctx: contextlib.AbstractContextManager[StagedIndexSnapshot | None] = (
            StagedIndexSnapshot.from_repo(root)
        )
    else:
        ctx = contextlib.nullcontext(staged_index)
    with ctx as active_index:
        behavioral_doc = check_behavioral_manifest(
            root,
            violations,
            expected_feature_slugs=expected_feature_slugs,
            staged_index=active_index,
        )
        check_formal_traceability(
            root,
            violations,
            behavioral_doc=behavioral_doc,
            staged_index=active_index,
        )
    return violations


def _atomic_write_bytes(target: Path, payload: bytes) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()


def git_head_sha(root: Path) -> str | None:
    res = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return None
    sha = res.stdout.strip()
    if HEAD_SHA_RE.fullmatch(sha):
        return sha
    return None


def worktree_status_error(root: Path) -> str | None:
    res = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=all"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return "--update requires a readable git worktree"
    if res.stdout.strip():
        return "--update requires a clean worktree so the proof covers the hashed bytes"
    return None


def _has_symlink_in_path(path: Path) -> bool:
    if is_link_or_junction(path):
        return True
    system_prefixes = {
        Path("/"),
        Path("/tmp"),
        Path("/var"),
        Path("/private"),
        Path("/private/tmp"),
        Path("/private/var"),
    }
    for parent in path.parents:
        if parent in system_prefixes:
            break
        if is_link_or_junction(parent):
            return True
    if not path.is_absolute():
        cur_cwd = Path.cwd()
        for parent in (cur_cwd, *cur_cwd.parents):
            if parent in system_prefixes:
                break
            if is_link_or_junction(parent):
                return True
    return False


def _inspect_control_verify_proof(
    root: Path,
    proof_path: Path | None,
    *,
    head: str | None,
    known_features: AbstractSet[str] | None,
    check_clean_worktree: bool,
) -> tuple[str | None, list[str]]:
    if head is None:
        return None, ["--update requires a git HEAD to match a verification proof"]
    if proof_path is None:
        return None, [f"--update requires --proof from a passing run at HEAD {head}"]
    if _has_symlink_in_path(proof_path) or not proof_path.is_file():
        return None, [f"verification proof is not a regular file: {proof_path}"]
    try:
        raw = proof_path.read_text(encoding="utf-8")
        parsed: JsonValue = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, [f"verification proof is invalid JSON: {exc}"]
    if not isinstance(parsed, dict):
        return None, ["verification proof root must be an object"]

    errors: list[str] = []
    status = parsed.get("status")
    proof_sha = parsed.get("head_sha")
    run_id = parsed.get("run_id")
    feature = parsed.get("feature")
    net_attempts = parsed.get("network_attempts")
    verdict = parsed.get("verdict")

    if "manifest_bootstrap" not in parsed:
        errors.append("verification proof missing required boolean manifest_bootstrap")
    else:
        raw_mb = parsed.get("manifest_bootstrap")
        if type(raw_mb) is not bool or raw_mb is not False:
            errors.append(
                f"verification proof manifest_bootstrap must be explicit false, got {raw_mb!r}"
            )

    if "clean_worktree" not in parsed:
        errors.append("verification proof missing required boolean clean_worktree")
    else:
        raw_cw = parsed.get("clean_worktree")
        if type(raw_cw) is not bool or raw_cw is not True:
            errors.append(
                f"verification proof clean_worktree must be explicit true, got {raw_cw!r}"
            )

    if status != "PASS":
        errors.append(f"verification proof status {status!r} is not PASS")
    if not isinstance(proof_sha, str) or HEAD_SHA_RE.fullmatch(proof_sha) is None:
        errors.append("verification proof head_sha must be 40 lowercase hex")
    elif proof_sha != head:
        errors.append(
            f"verification proof head_sha {proof_sha} does not match HEAD {head}"
        )
    if not isinstance(run_id, str) or not run_id.strip():
        errors.append("verification proof run_id must be a non-empty string")
    if not isinstance(feature, str) or not feature.strip():
        errors.append("verification proof feature must be a non-empty string")
    elif known_features is not None and feature not in known_features:
        errors.append(
            f"verification proof feature {feature!r} is not listed in {BEHAVIORAL_MANIFEST_REL}"
        )

    net_val = _as_strict_int(net_attempts)
    if net_val is None or net_val != 0:
        errors.append(
            f"verification proof network_attempts must be integer 0, got {net_attempts!r}"
        )

    if not isinstance(verdict, dict):
        errors.append("verification proof verdict must be an object")
    else:
        parsed_verdict: dict[str, int] = {}
        for key in ("passed", "failed", "skipped", "xfail", "xpass"):
            raw_v = verdict.get(key)
            strict_v = _as_strict_int(raw_v)
            if strict_v is None:
                errors.append(
                    f"verification proof verdict.{key} must be strict int, got {raw_v!r}"
                )
            else:
                parsed_verdict[key] = strict_v
        if len(parsed_verdict) == 5:
            if parsed_verdict["passed"] <= 0:
                errors.append(
                    f"verification proof verdict.passed must be > 0, got {parsed_verdict['passed']!r}"
                )
            if parsed_verdict["failed"] != 0:
                errors.append(
                    f"verification proof verdict.failed must be 0, got {parsed_verdict['failed']!r}"
                )
            if parsed_verdict["skipped"] != 0:
                errors.append(
                    f"verification proof verdict.skipped must be 0, got {parsed_verdict['skipped']!r}"
                )
            if parsed_verdict["xpass"] != 0:
                errors.append(
                    f"verification proof verdict.xpass must be 0, got {parsed_verdict['xpass']!r}"
                )
            if parsed_verdict["xfail"] < 0:
                errors.append(
                    f"verification proof verdict.xfail must be >= 0, got {parsed_verdict['xfail']!r}"
                )

    if check_clean_worktree:
        dirty = worktree_status_error(root)
        if dirty is not None:
            errors.append(dirty)

    valid_feature = feature if isinstance(feature, str) and not errors else None
    return valid_feature, errors


def _inspect_formal_proof(
    root: Path,
    proof_path: Path | None,
    *,
    head: str | None,
    known_models: AbstractSet[str] | None,
    model_requirements: Mapping[str, tuple[int, int]] | None,
    check_clean_worktree: bool,
) -> tuple[str | None, list[str]]:
    if head is None:
        return None, ["--update requires a git HEAD to match a formal-check proof"]
    if proof_path is None:
        return None, [
            f"--update requires --formal-proof from a passing formal check at HEAD {head}"
        ]
    if _has_symlink_in_path(proof_path) or not proof_path.is_file():
        return None, [f"formal-check proof is not a regular file: {proof_path}"]
    try:
        raw = proof_path.read_text(encoding="utf-8")
        parsed: JsonValue = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, [f"formal-check proof is invalid JSON: {exc}"]
    if not isinstance(parsed, dict):
        return None, ["formal-check proof root must be an object"]

    errors: list[str] = []
    kind = parsed.get("kind")
    model = parsed.get("model")
    status = parsed.get("status")
    proof_sha = parsed.get("head_sha")

    if kind != "formal-check":
        errors.append(f"formal-check proof kind {kind!r} is not 'formal-check'")
    if not isinstance(model, str) or not model.strip():
        errors.append("formal-check proof model must be a non-empty string")
    elif known_models is not None and model not in known_models:
        errors.append(
            f"formal-check proof model {model!r} is not listed in {FORMAL_TRACEABILITY_REL}"
        )
    if status != "PASS":
        errors.append(f"formal-check proof status {status!r} is not PASS")
    if not isinstance(proof_sha, str) or HEAD_SHA_RE.fullmatch(proof_sha) is None:
        errors.append("formal-check proof head_sha must be 40 lowercase hex")
    elif proof_sha != head:
        errors.append(
            f"formal-check proof head_sha {proof_sha} does not match HEAD {head}"
        )
    if "clean_worktree" not in parsed:
        errors.append("formal-check proof missing required boolean clean_worktree")
    else:
        raw_cw = parsed.get("clean_worktree")
        if type(raw_cw) is not bool or raw_cw is not True:
            errors.append(
                f"formal-check proof clean_worktree must be explicit true, got {raw_cw!r}"
            )

    parsed_counters: dict[str, int] = {}
    for counter_key in (
        "tlc_holds_passed",
        "mutation_checks_passed",
        "trace_checks_passed",
    ):
        raw_count = parsed.get(counter_key)
        strict_count = _as_strict_int(raw_count)
        if strict_count is None or strict_count <= 0:
            errors.append(
                f"formal-check proof {counter_key} must be strict int > 0, got {raw_count!r}"
            )
        else:
            parsed_counters[counter_key] = strict_count

    if (
        len(parsed_counters) == 3
        and model_requirements is not None
        and isinstance(model, str)
        and model in model_requirements
    ):
        min_holds, min_mutations = model_requirements[model]
        if parsed_counters["tlc_holds_passed"] < min_holds:
            errors.append(
                f"formal-check proof tlc_holds_passed ({parsed_counters['tlc_holds_passed']}) "
                f"< registered base_cfgs ({min_holds}) for model {model!r}"
            )
        if parsed_counters["mutation_checks_passed"] < min_mutations:
            errors.append(
                f"formal-check proof mutation_checks_passed ({parsed_counters['mutation_checks_passed']}) "
                f"< registered mutation_cfgs ({min_mutations}) for model {model!r}"
            )

    if check_clean_worktree:
        dirty = worktree_status_error(root)
        if dirty is not None:
            errors.append(dirty)

    valid_model = model if isinstance(model, str) and not errors else None
    return valid_model, errors


def refresh_manifest_hashes(
    root: Path,
    *,
    proof_paths: Sequence[Path] = (),
    formal_proof_paths: Sequence[Path] = (),
) -> list[str]:
    head = git_head_sha(root)
    if head is None:
        return ["--update requires a git HEAD to match verification proofs"]

    errors: list[str] = []
    dirty = worktree_status_error(root)
    if dirty is not None:
        errors.append(dirty)

    has_runtime_tree = (
        (root / "scripts").is_dir()
        or (root / "skills").is_dir()
        or (root / ".agents/skills/verify-agystack").is_dir()
    )
    b_path = root / BEHAVIORAL_MANIFEST_REL
    b_doc: dict[str, JsonValue] | None = None
    known_features: set[str] | None = None
    drifted_modules: dict[str, str] = {}
    required_features: set[str] = set()

    if _has_symlink_component(root, BEHAVIORAL_MANIFEST_REL) or (
        not b_path.exists() and (has_runtime_tree or bool(proof_paths))
    ):
        errors.append(f"behavioral update: missing or symlinked {BEHAVIORAL_MANIFEST_REL}")
    elif b_path.is_file():
        b_doc = _load_json_object(root, BEHAVIORAL_MANIFEST_REL, "behavioral update", errors)
        if b_doc is not None:
            if _as_strict_int(b_doc.get("schema_version")) != 1:
                errors.append(
                    f"behavioral update: {BEHAVIORAL_MANIFEST_REL} schema_version must be 1"
                )
            features_raw = b_doc.get("features")
            modules_raw = b_doc.get("modules")
            if not isinstance(features_raw, dict) or not features_raw:
                errors.append(
                    f"behavioral update: {BEHAVIORAL_MANIFEST_REL} features must be a non-empty object"
                )
            else:
                known_features = set(features_raw.keys())
            if not isinstance(modules_raw, dict):
                errors.append(
                    f"behavioral update: {BEHAVIORAL_MANIFEST_REL} modules must be an object"
                )
            else:
                discovered = set(discover_runtime_modules(root))
                uncovered = sorted(discovered - set(modules_raw.keys()))
                if uncovered:
                    errors.append(
                        f"behavioral update: uncovered runtime module(s) missing from "
                        f"{BEHAVIORAL_MANIFEST_REL}: {', '.join(uncovered)}"
                    )
                for rel_path, entry in sorted(modules_raw.items()):
                    if not _is_safe_rel_path(rel_path):
                        errors.append(f"behavioral update: unsafe module path {rel_path!r}")
                        continue
                    if not isinstance(entry, dict):
                        errors.append(
                            f"behavioral update: module entry {rel_path!r} must be an object"
                        )
                        continue
                    text, err = _read_regular_text(root, rel_path)
                    if err is not None or text is None:
                        errors.append(f"behavioral update: {err}")
                        continue
                    actual_sha = sha256_lf_text(text)
                    old_sha = entry.get("sha256")
                    mod_features = _require_string_list(
                        entry,
                        "features",
                        f"modules[{rel_path!r}]",
                        "behavioral update",
                        errors,
                    )
                    if mod_features is not None and known_features is not None:
                        for feat in mod_features:
                            if feat not in known_features:
                                errors.append(
                                    f"behavioral update: module {rel_path!r} references unknown feature {feat!r}"
                                )
                    if not isinstance(old_sha, str) or old_sha != actual_sha:
                        drifted_modules[rel_path] = actual_sha
                        if mod_features is not None:
                            required_features.update(mod_features)

    f_path = root / FORMAL_TRACEABILITY_REL
    f_doc: dict[str, JsonValue] | None = None
    known_models: set[str] | None = None
    model_requirements: dict[str, tuple[int, int]] = {}
    drifted_models: dict[str, list[tuple[int, str]]] = {}

    if is_link_or_junction(f_path):
        errors.append(f"formal update: {FORMAL_TRACEABILITY_REL} must not be a symlink")
    elif not f_path.exists():
        discovered_models = discover_formal_model_dirs(root)
        if discovered_models or formal_proof_paths:
            errors.append(f"formal update: missing {FORMAL_TRACEABILITY_REL}")
    elif f_path.is_file():
        f_doc = _load_json_object(root, FORMAL_TRACEABILITY_REL, "formal update", errors)
        if f_doc is not None:
            if _as_strict_int(f_doc.get("schema_version")) != 1:
                errors.append(
                    f"formal update: {FORMAL_TRACEABILITY_REL} schema_version must be 1"
                )
            models_raw = f_doc.get("models")
            if not isinstance(models_raw, dict) or not models_raw:
                errors.append(
                    f"formal update: {FORMAL_TRACEABILITY_REL} models must be a non-empty object"
                )
            else:
                known_models = set(models_raw.keys())
                unregistered = sorted(set(discover_formal_model_dirs(root)) - known_models)
                if unregistered:
                    errors.append(
                        f"formal update: unregistered formal model(s) not in {FORMAL_TRACEABILITY_REL}: "
                        f"{', '.join(unregistered)}"
                    )
                file_cache: dict[str, str] = {}
                for slug, model_raw in sorted(models_raw.items()):
                    if not isinstance(model_raw, dict):
                        errors.append(f"formal update: models[{slug!r}] must be an object")
                        continue
                    base_cfgs_raw = model_raw.get("base_cfgs")
                    mut_cfgs_raw = model_raw.get("mutation_cfgs")
                    if isinstance(base_cfgs_raw, list) and isinstance(mut_cfgs_raw, dict):
                        model_requirements[slug] = (len(base_cfgs_raw), len(mut_cfgs_raw))
                    symbols_raw = model_raw.get("modeled_symbols")
                    if not isinstance(symbols_raw, list) or not symbols_raw:
                        errors.append(
                            f"formal update ({slug}): modeled_symbols must be a non-empty list"
                        )
                        continue
                    sym_updates: list[tuple[int, str]] = []
                    for sym_idx, sym_item in enumerate(symbols_raw):
                        if not isinstance(sym_item, dict):
                            errors.append(
                                f"formal update ({slug}): modeled_symbols[{sym_idx}] must be an object"
                            )
                            continue
                        sym_file = sym_item.get("file")
                        sym_name = sym_item.get("symbol")
                        if not isinstance(sym_file, str) or not isinstance(sym_name, str):
                            errors.append(
                                f"formal update ({slug}): modeled_symbols[{sym_idx}] missing file/symbol"
                            )
                            continue
                        if not _is_safe_rel_path(sym_file):
                            errors.append(
                                f"formal update ({slug}): unsafe modeled symbol file path {sym_file!r}"
                            )
                            continue
                        if sym_file not in file_cache:
                            text, err = _read_regular_text(root, sym_file)
                            if err is not None or text is None:
                                errors.append(f"formal update ({slug}): {err}")
                                continue
                            file_cache[sym_file] = text
                        extracted, ext_err = extract_python_symbol_source(
                            file_cache[sym_file], sym_name
                        )
                        if ext_err is not None or extracted is None:
                            errors.append(
                                f"formal update ({slug}): {sym_file}::{sym_name} ({ext_err})"
                            )
                            continue
                        actual_sym_sha = sha256_lf_text(extracted)
                        if sym_item.get("sha256") != actual_sym_sha:
                            sym_updates.append((sym_idx, actual_sym_sha))
                    if sym_updates:
                        drifted_models[slug] = sym_updates

    provided_features: set[str] = set()
    for p_path in proof_paths:
        proof_feat, p_errs = _inspect_control_verify_proof(
            root,
            p_path,
            head=head,
            known_features=known_features,
            check_clean_worktree=False,
        )
        errors.extend(p_errs)
        if proof_feat is not None and not p_errs:
            provided_features.add(proof_feat)

    provided_models: set[str] = set()
    for fp_path in formal_proof_paths:
        model_slug, fp_errs = _inspect_formal_proof(
            root,
            fp_path,
            head=head,
            known_models=known_models,
            model_requirements=model_requirements,
            check_clean_worktree=False,
        )
        errors.extend(fp_errs)
        if model_slug is not None and not fp_errs:
            provided_models.add(model_slug)

    missing_features = sorted(required_features - provided_features)
    if missing_features:
        errors.append(
            f"--update requires --proof for affected behavioral feature(s): "
            f"{', '.join(missing_features)}"
        )
    missing_models = sorted(set(drifted_models.keys()) - provided_models)
    if missing_models:
        errors.append(
            f"--update requires --formal-proof for drifted formal model(s): "
            f"{', '.join(missing_models)}"
        )
    if not drifted_modules and not drifted_models and not provided_features:
        errors.append(f"--update requires --proof from a passing run at HEAD {head}")

    if errors:
        return errors

    orig_b_bytes = (
        b_path.read_bytes()
        if drifted_modules and b_doc is not None and b_path.is_file()
        else None
    )
    orig_f_bytes = (
        f_path.read_bytes()
        if drifted_models and f_doc is not None and f_path.is_file()
        else None
    )
    wrote_b = False
    wrote_f = False
    try:
        if drifted_modules and b_doc is not None:
            modules_obj = b_doc.get("modules")
            assert isinstance(modules_obj, dict)
            for rel_path, new_sha in drifted_modules.items():
                entry = modules_obj.get(rel_path)
                assert isinstance(entry, dict)
                entry["sha256"] = new_sha
            _atomic_write_bytes(
                b_path,
                (json.dumps(b_doc, indent=2, sort_keys=False) + "\n").encode("utf-8"),
            )
            wrote_b = True

        if drifted_models and f_doc is not None:
            models_obj = f_doc.get("models")
            assert isinstance(models_obj, dict)
            for slug, updates in drifted_models.items():
                model_raw = models_obj.get(slug)
                assert isinstance(model_raw, dict)
                symbols_raw = model_raw.get("modeled_symbols")
                assert isinstance(symbols_raw, list)
                for sym_idx, new_sym_sha in updates:
                    sym_item = symbols_raw[sym_idx]
                    assert isinstance(sym_item, dict)
                    sym_item["sha256"] = new_sym_sha
            _atomic_write_bytes(
                f_path,
                (json.dumps(f_doc, indent=2, sort_keys=False) + "\n").encode("utf-8"),
            )
            wrote_f = True

        if wrote_b or wrote_f:
            post_violations = check_verification_manifests(root)
            if post_violations:
                if wrote_b and orig_b_bytes is not None:
                    _atomic_write_bytes(b_path, orig_b_bytes)
                if wrote_f and orig_f_bytes is not None:
                    _atomic_write_bytes(f_path, orig_f_bytes)
                return [
                    f"post-update verification failed (rolled back): {item}"
                    for item in post_violations
                ]
    except OSError as exc:
        if wrote_b and orig_b_bytes is not None:
            _atomic_write_bytes(b_path, orig_b_bytes)
        if wrote_f and orig_f_bytes is not None:
            _atomic_write_bytes(f_path, orig_f_bytes)
        return [f"manifest write failed (rolled back): {exc}"]

    return []


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check or refresh behavioral and formal verification staleness manifests."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        metavar="DIR",
        help="Repository root directory.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="Validate behavioral and formal manifests and fail on drift or stale hashes.",
    )
    mode.add_argument(
        "--update",
        action="store_true",
        help=(
            "Recompute LF SHA-256 hashes for drifted modules and modeled symbols, then verify. "
            "Requires --proof (and --formal-proof when formal symbols drifted) from passing runs at HEAD."
        ),
    )
    parser.add_argument(
        "--proof",
        type=Path,
        action="append",
        default=[],
        metavar="PATH",
        help=(
            "verify_agystack proof.json with status PASS, head_sha == git HEAD, "
            "network_attempts == 0, manifest_bootstrap == false, and passing verdict."
        ),
    )
    parser.add_argument(
        "--formal-proof",
        type=Path,
        action="append",
        default=[],
        metavar="PATH",
        help=(
            "formal check <model>.proof.json with status PASS, head_sha == git HEAD, "
            "and positive TLC/mutation/trace counters."
        ),
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Validate staged git index blobs instead of the working tree (valid only with --check).",
    )
    args = parser.parse_args(argv)
    if args.staged and args.update:
        sys.stderr.write("verification-manifest error: --staged cannot be combined with --update\n")
        return 2
    root = args.root.resolve()

    if args.update:
        upd_errors = refresh_manifest_hashes(
            root,
            proof_paths=args.proof,
            formal_proof_paths=args.formal_proof,
        )
        if upd_errors:
            for item in upd_errors:
                sys.stderr.write(f"verification-manifest update error: {item}\n")
            return 1

    violations = check_verification_manifests(root, staged=bool(args.staged))
    summary = {
        "status": "PASS" if not violations else "FAIL",
        "violations": len(violations),
    }
    sys.stdout.write(f"verification-manifest summary: {json.dumps(summary)}\n")
    if violations:
        for item in violations:
            sys.stderr.write(f"  - {item}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
