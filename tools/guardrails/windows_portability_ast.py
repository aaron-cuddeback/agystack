#!/usr/bin/env python3
"""Fast AST fitness scanner enforcing Windows portability invariants."""

from __future__ import annotations

import argparse
import ast
import contextlib
import io
import json
import os
import sys
import time
import tokenize
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.guardrails.git_index import StagedIndexSnapshot
from tools.guardrails.win_compat import is_link_or_junction

SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".slices",
    }
)
DEFAULT_ROOTS: tuple[str, ...] = ("tools", "scripts", "skills", ".agents", "formal", "tests")

_PATHLIB_CLASS_NAMES: frozenset[str] = frozenset(
    {"Path", "PurePath", "PosixPath", "WindowsPath", "PurePosixPath", "PureWindowsPath"}
)
_PATH_CHAIN_METHODS: frozenset[str] = frozenset(
    {"resolve", "absolute", "expanduser", "with_name", "with_stem", "with_suffix"}
)
_POSIX_ONLY_MODULES: frozenset[str] = frozenset({"pwd", "grp", "resource", "fcntl"})
_POSIX_ONLY_OS_CALLS: frozenset[str] = frozenset(
    {"getuid", "geteuid", "getgid", "getgroups", "fork"}
)
_SUBPROCESS_FUNCS: frozenset[str] = frozenset(
    {"run", "Popen", "call", "check_call", "check_output"}
)
_SCRIPT_SUFFIXES: tuple[str, ...] = (
    ".py",
    ".pyw",
    ".sh",
    ".bash",
    ".mjs",
    ".ts",
    ".js",
    ".ps1",
)
_BATCH_SUFFIXES: tuple[str, ...] = (".cmd", ".bat")
_WIN_SHIM_COMMANDS: frozenset[str] = frozenset(
    {"npm", "npx", "yarn", "pnpm", "corepack", "gcloud", "gsutil", "bq", "agy", "az", "mvn", "gradle"}
)


@dataclass(frozen=True)
class PortabilityViolation:
    rule: str
    file: str
    line: int
    symbol: str
    message: str

    def to_dict(self) -> dict[str, object]:
        return {
            "rule": self.rule,
            "file": self.file,
            "line": self.line,
            "symbol": self.symbol,
            "message": self.message,
        }


@dataclass(frozen=True)
class PortabilityReport:
    files_scanned: int
    elapsed_ms: float
    violations: tuple[PortabilityViolation, ...]

    @property
    def ok(self) -> bool:
        return not self.violations

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "files_scanned": self.files_scanned,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "violations": [v.to_dict() for v in self.violations],
        }


@dataclass(frozen=True)
class _ImportAliases:
    os_modules: frozenset[str]
    os_replaces: frozenset[str]
    os_posix_calls: dict[str, str]
    os_path_modules: frozenset[str]
    os_path_islinks: frozenset[str]
    pathlib_modules: frozenset[str]
    path_classes: frozenset[str]
    shutil_modules: frozenset[str]
    shutil_btrees: frozenset[str]
    subprocess_modules: frozenset[str]
    subprocess_calls: frozenset[str]
    fcntl_modules: frozenset[str]
    fcntl_locks: frozenset[str]
    posix_modules: dict[str, str]
    msvcrt_present: bool

    def extend_from_stmts(self, stmts: Sequence[ast.stmt]) -> _ImportAliases:
        os_mods = set(self.os_modules)
        os_reps = set(self.os_replaces)
        os_posix = dict(self.os_posix_calls)
        os_path_mods = set(self.os_path_modules)
        os_path_islinks = set(self.os_path_islinks)
        pl_mods = set(self.pathlib_modules)
        p_clss = set(self.path_classes)
        sh_mods = set(self.shutil_modules)
        sh_trees = set(self.shutil_btrees)
        sub_mods = set(self.subprocess_modules)
        sub_calls = set(self.subprocess_calls)
        fc_mods = set(self.fcntl_modules)
        fc_locks = set(self.fcntl_locks)
        pos_mods = dict(self.posix_modules)
        msvcrt_seen = self.msvcrt_present

        for stmt in _iter_scope_stmts(stmts):
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    bound = alias.asname or alias.name.split(".", 1)[0]
                    if alias.name == "os":
                        os_mods.add(bound)
                    elif alias.name == "os.path":
                        os_path_mods.add(bound)
                    elif alias.name == "pathlib":
                        pl_mods.add(bound)
                    elif alias.name == "shutil":
                        sh_mods.add(bound)
                    elif alias.name == "subprocess":
                        sub_mods.add(bound)
                    elif alias.name == "fcntl":
                        fc_mods.add(bound)
                        pos_mods[bound] = "fcntl"
                    elif alias.name in _POSIX_ONLY_MODULES:
                        pos_mods[bound] = alias.name
                    elif alias.name == "msvcrt":
                        msvcrt_seen = True
            elif isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module:
                mod = stmt.module
                if mod == "os":
                    for alias in stmt.names:
                        bound = alias.asname or alias.name
                        if alias.name == "replace":
                            os_reps.add(bound)
                        elif alias.name in _POSIX_ONLY_OS_CALLS:
                            os_posix[bound] = alias.name
                        elif alias.name == "path":
                            os_path_mods.add(bound)
                elif mod == "os.path":
                    for alias in stmt.names:
                        if alias.name == "islink":
                            os_path_islinks.add(alias.asname or alias.name)
                elif mod == "pathlib":
                    for alias in stmt.names:
                        if alias.name in _PATHLIB_CLASS_NAMES:
                            p_clss.add(alias.asname or alias.name)
                elif mod == "shutil":
                    for alias in stmt.names:
                        if alias.name == "rmtree":
                            sh_trees.add(alias.asname or alias.name)
                elif mod == "subprocess":
                    for alias in stmt.names:
                        if alias.name in _SUBPROCESS_FUNCS:
                            sub_calls.add(alias.asname or alias.name)
                elif mod == "fcntl":
                    for alias in stmt.names:
                        bound = alias.asname or alias.name
                        if alias.name in {"flock", "lockf"}:
                            fc_locks.add(bound)
                        pos_mods[bound] = f"fcntl.{alias.name}"
                elif mod in _POSIX_ONLY_MODULES:
                    for alias in stmt.names:
                        bound = alias.asname or alias.name
                        pos_mods[bound] = f"{mod}.{alias.name}"
                elif mod == "msvcrt":
                    msvcrt_seen = True

        return _ImportAliases(
            os_modules=frozenset(os_mods),
            os_replaces=frozenset(os_reps),
            os_posix_calls=os_posix,
            os_path_modules=frozenset(os_path_mods),
            os_path_islinks=frozenset(os_path_islinks),
            pathlib_modules=frozenset(pl_mods),
            path_classes=frozenset(p_clss),
            shutil_modules=frozenset(sh_mods),
            shutil_btrees=frozenset(sh_trees),
            subprocess_modules=frozenset(sub_mods),
            subprocess_calls=frozenset(sub_calls),
            fcntl_modules=frozenset(fc_mods),
            fcntl_locks=frozenset(fc_locks),
            posix_modules=pos_mods,
            msvcrt_present=msvcrt_seen,
        )


def _iter_scope_stmts(stmts: Sequence[ast.stmt]) -> list[ast.stmt]:
    out: list[ast.stmt] = []
    for stmt in stmts:
        out.append(stmt)
        if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            out.extend(_iter_scope_stmts(stmt.body))
            out.extend(_iter_scope_stmts(stmt.orelse))
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            out.extend(_iter_scope_stmts(stmt.body))
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            out.extend(_iter_scope_stmts(stmt.body))
            for handler in stmt.handlers:
                out.extend(_iter_scope_stmts(handler.body))
            out.extend(_iter_scope_stmts(stmt.orelse))
            out.extend(_iter_scope_stmts(stmt.finalbody))
        elif isinstance(stmt, ast.Match):
            for case in stmt.cases:
                out.extend(_iter_scope_stmts(case.body))
    return out


def _is_path_class_ref(expr: ast.expr, aliases: _ImportAliases) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id in aliases.path_classes
    return (
        isinstance(expr, ast.Attribute)
        and expr.attr in _PATHLIB_CLASS_NAMES
        and isinstance(expr.value, ast.Name)
        and expr.value.id in aliases.pathlib_modules
    )


def _is_path_expr(expr: ast.expr, aliases: _ImportAliases, path_vars: set[str]) -> bool:
    if isinstance(expr, ast.Call) and _is_path_class_ref(expr.func, aliases):
        return True
    if isinstance(expr, ast.Name):
        return expr.id in path_vars
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
        return _is_path_expr(expr.left, aliases, path_vars) or _is_path_expr(expr.right, aliases, path_vars)
    if isinstance(expr, ast.Attribute) and expr.attr == "parent":
        return _is_path_expr(expr.value, aliases, path_vars)
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr in _PATH_CHAIN_METHODS
    ):
        return _is_path_expr(expr.func.value, aliases, path_vars)
    return False


def _is_path_annotation(ann: ast.expr | None, aliases: _ImportAliases) -> bool:
    if ann is None:
        return False
    if _is_path_class_ref(ann, aliases):
        return True
    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        return _is_path_annotation(ann.left, aliases) or _is_path_annotation(ann.right, aliases)
    if isinstance(ann, ast.Subscript):
        val = ann.value
        sub_name = val.id if isinstance(val, ast.Name) else (val.attr if isinstance(val, ast.Attribute) else None)
        if sub_name in {"Optional", "Union"}:
            if isinstance(ann.slice, ast.Tuple):
                return any(_is_path_annotation(elt, aliases) for elt in ann.slice.elts)
            return _is_path_annotation(ann.slice, aliases)
    return False


def _collect_target_names(target: ast.AST) -> set[str]:
    names: set[str] = set()
    if isinstance(target, ast.Name):
        names.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.update(_collect_target_names(elt))
    elif isinstance(target, ast.Starred):
        names.update(_collect_target_names(target.value))
    return names


def _infer_string_suffix_expr(expr: ast.expr, string_vars: dict[str, str]) -> str | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.Name):
        return string_vars.get(expr.id)
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "str" and len(expr.args) == 1:
        return _infer_string_suffix_expr(expr.args[0], string_vars)
    if isinstance(expr, ast.Call) and _is_path_class_ref_simple(expr.func) and len(expr.args) == 1:
        return _infer_string_suffix_expr(expr.args[0], string_vars)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
        return _infer_string_suffix_expr(expr.right, string_vars)
    return None


def _is_path_class_ref_simple(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id in _PATHLIB_CLASS_NAMES
    return isinstance(expr, ast.Attribute) and expr.attr in _PATHLIB_CLASS_NAMES


def _collect_scope_vars(
    stmts: Sequence[ast.stmt],
    aliases: _ImportAliases,
    arg_list: ast.arguments | None = None,
    inherited_path_vars: set[str] | None = None,
) -> tuple[set[str], dict[str, str]]:
    path_vars: set[str] = set(inherited_path_vars or ())
    if arg_list is not None:
        all_args = [
            *arg_list.posonlyargs,
            *arg_list.args,
            *arg_list.kwonlyargs,
            *([arg_list.vararg] if arg_list.vararg else []),
            *([arg_list.kwarg] if arg_list.kwarg else []),
        ]
        for arg in all_args:
            if _is_path_annotation(arg.annotation, aliases):
                path_vars.add(arg.arg)
            else:
                path_vars.discard(arg.arg)

    scope_nodes: list[ast.AST] = []
    stack: list[ast.AST] = list(stmts)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        scope_nodes.append(node)
        stack.extend(ast.iter_child_nodes(node))

    local_assigned: set[str] = set()
    for node in scope_nodes:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                local_assigned.update(_collect_target_names(target))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            local_assigned.add(node.target.id)
    path_vars -= local_assigned

    string_vars: dict[str, str] = {}
    changed = True
    while changed:
        changed = False
        for node in scope_nodes:
            if isinstance(node, ast.Assign):
                if _is_path_expr(node.value, aliases, path_vars):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id not in path_vars:
                            path_vars.add(target.id)
                            changed = True
                inferred = _infer_string_suffix_expr(node.value, string_vars)
                if inferred is not None:
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id not in string_vars:
                            string_vars[target.id] = inferred
                            changed = True
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if (
                    _is_path_annotation(node.annotation, aliases)
                    or (node.value is not None and _is_path_expr(node.value, aliases, path_vars))
                ) and node.target.id not in path_vars:
                    path_vars.add(node.target.id)
                    changed = True
                if node.value is not None:
                    inferred = _infer_string_suffix_expr(node.value, string_vars)
                    if inferred is not None and node.target.id not in string_vars:
                        string_vars[node.target.id] = inferred
                        changed = True
    return path_vars, string_vars


def _is_win32_check_expr(expr: ast.AST, aliases: _ImportAliases) -> str | None:
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        inner = _is_win32_check_expr(expr.operand, aliases)
        if inner == "nt":
            return "posix"
        if inner == "posix":
            return "nt"
        return None
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.And):
        kinds = [_is_win32_check_expr(v, aliases) for v in expr.values]
        if "posix" in kinds:
            return "posix"
        return None
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
        kinds = [_is_win32_check_expr(v, aliases) for v in expr.values]
        if kinds and all(k == "nt" for k in kinds):
            return "nt"
        if kinds and all(k == "posix" for k in kinds):
            return "posix"
        return None
    if isinstance(expr, ast.Compare) and len(expr.ops) == 1 and len(expr.comparators) == 1:
        left = expr.left
        right = expr.comparators[0]
        op = expr.ops[0]
        is_os_name = (
            isinstance(left, ast.Attribute)
            and left.attr == "name"
            and isinstance(left.value, ast.Name)
            and left.value.id in aliases.os_modules
        )
        is_sys_platform = (
            isinstance(left, ast.Attribute)
            and left.attr == "platform"
            and isinstance(left.value, ast.Name)
            and left.value.id == "sys"
        )
        if isinstance(right, ast.Constant) and isinstance(right.value, str):
            val = right.value
            if is_os_name:
                if isinstance(op, ast.NotEq) and val == "nt":
                    return "posix"
                if isinstance(op, ast.Eq) and val == "nt":
                    return "nt"
                if isinstance(op, ast.Eq) and val == "posix":
                    return "posix"
            if is_sys_platform:
                if isinstance(op, ast.NotEq) and val == "win32":
                    return "posix"
                if isinstance(op, ast.Eq) and val == "win32":
                    return "nt"
                if isinstance(op, ast.Eq) and val in {"linux", "darwin"}:
                    return "posix"
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "startswith"
        and isinstance(expr.func.value, ast.Attribute)
        and expr.func.value.attr == "platform"
        and isinstance(expr.func.value.value, ast.Name)
        and expr.func.value.value.id == "sys"
        and expr.args
        and isinstance(expr.args[0], ast.Constant)
        and isinstance(expr.args[0].value, str)
    ):
        prefix = expr.args[0].value
        if prefix in {"linux", "darwin"}:
            return "posix"
        if prefix == "win":
            return "nt"
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "_is_windows":
        return "nt"
    return None


def _stmts_always_exit(stmts: Sequence[ast.stmt]) -> bool:
    if not stmts:
        return False
    last = stmts[-1]
    if isinstance(last, (ast.Return, ast.Raise, ast.Continue, ast.Break)):
        return True
    if (
        isinstance(last, ast.Expr)
        and isinstance(last.value, ast.Call)
        and isinstance(last.value.func, ast.Attribute)
        and last.value.func.attr == "exit"
        and isinstance(last.value.func.value, ast.Name)
        and last.value.func.value.id == "sys"
    ):
        return True
    return False


def _scope_has_win32_guard(stmts: Sequence[ast.stmt], aliases: _ImportAliases) -> bool:
    for stmt in _iter_scope_stmts(stmts):
        for node in ast.walk(stmt):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            if _is_win32_check_expr(node, aliases) is not None:
                return True
            if (
                isinstance(node, ast.Compare)
                and any(isinstance(c, ast.Constant) and c.value in {"win32", "nt"} for c in (node.left, *node.comparators))
            ):
                return True
    return False


def _norm_junction_target(expr: ast.expr, aliases: _ImportAliases) -> str:
    cur = expr
    if (
        isinstance(cur, ast.Call)
        and _is_path_class_ref(cur.func, aliases)
        and len(cur.args) == 1
        and not cur.keywords
    ):
        cur = cur.args[0]
    return ast.dump(cur, include_attributes=False)


def _extract_junction_targets_from_expr(
    expr: ast.expr,
    aliases: _ImportAliases,
    *,
    include_combined: bool = False,
) -> frozenset[str]:
    targets: set[str] = set()

    def _walk_bool(node: ast.AST) -> None:
        if isinstance(node, ast.BoolOp):
            for val in node.values:
                _walk_bool(val)
            return
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            _walk_bool(node.operand)
            return
        if not isinstance(node, ast.Call):
            return
        func = node.func
        target_expr: ast.expr | None = None
        if isinstance(func, ast.Name):
            if func.id in {"is_junction", "_is_junction"} and node.args:
                target_expr = node.args[0]
            elif include_combined and func.id in {"is_link_or_junction", "_is_link_or_junction"} and node.args:
                target_expr = node.args[0]
        elif isinstance(func, ast.Attribute):
            if func.attr in {"isjunction", "is_junction", "_is_junction"}:
                target_expr = node.args[0] if node.args else func.value
            elif include_combined and func.attr in {"is_link_or_junction", "_is_link_or_junction"} and node.args:
                target_expr = node.args[0]
        if target_expr is not None:
            targets.add(_norm_junction_target(target_expr, aliases))

    _walk_bool(expr)
    return frozenset(targets)


def _symlink_call_info(
    call: ast.Call,
    aliases: _ImportAliases,
) -> tuple[str, str] | None:
    func = call.func
    if isinstance(func, ast.Attribute):
        if func.attr == "is_symlink":
            target_expr = call.args[0] if call.args else func.value
            return "Path.is_symlink()", _norm_junction_target(target_expr, aliases)
        is_os_path_islink = (
            func.attr == "islink"
            and (
                (
                    isinstance(func.value, ast.Attribute)
                    and func.value.attr == "path"
                    and isinstance(func.value.value, ast.Name)
                    and func.value.value.id in aliases.os_modules
                )
                or (isinstance(func.value, ast.Name) and func.value.id in aliases.os_path_modules)
            )
        )
        if is_os_path_islink:
            target_expr = call.args[0] if call.args else next(
                (kw.value for kw in call.keywords if kw.arg == "path"),
                None,
            )
            return (
                "os.path.islink()",
                _norm_junction_target(target_expr, aliases) if target_expr is not None else "",
            )
    elif isinstance(func, ast.Name) and func.id in aliases.os_path_islinks:
        target_expr = call.args[0] if call.args else next(
            (kw.value for kw in call.keywords if kw.arg == "path"),
            None,
        )
        return (
            f"{func.id}()",
            _norm_junction_target(target_expr, aliases) if target_expr is not None else "",
        )
    return None


def _stmt_pure_junction_targets(stmt: ast.stmt, aliases: _ImportAliases) -> frozenset[str]:
    if isinstance(stmt, ast.If):
        return _extract_junction_targets_from_expr(stmt.test, aliases, include_combined=False)
    if isinstance(stmt, ast.Return) and stmt.value is not None:
        return _extract_junction_targets_from_expr(stmt.value, aliases, include_combined=False)
    return frozenset()


def _elif_chain_pure_junction_targets(if_stmt: ast.If, aliases: _ImportAliases) -> frozenset[str]:
    targets: set[str] = set()
    cur_orelse = if_stmt.orelse
    while len(cur_orelse) == 1 and isinstance(cur_orelse[0], ast.If):
        branch = cur_orelse[0]
        targets.update(_extract_junction_targets_from_expr(branch.test, aliases, include_combined=False))
        cur_orelse = branch.orelse
    return frozenset(targets)


def _is_valid_retry_loop(node: ast.For | ast.AsyncFor | ast.While) -> bool:
    if isinstance(node, ast.While):
        return not (isinstance(node.test, ast.Constant) and not node.test.value)
    it = node.iter
    if (
        isinstance(it, ast.Call)
        and isinstance(it.func, ast.Name)
        and it.func.id == "enumerate"
        and len(it.args) >= 1
    ):
        it = it.args[0]
    if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "range":
        if not it.keywords and it.args:
            int_args: list[int] = []
            for arg in it.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, int) and not isinstance(arg.value, bool):
                    int_args.append(arg.value)
            if len(int_args) == len(it.args) and len(int_args) in {1, 2, 3}:
                if len(int_args) == 1:
                    return int_args[0] > 1
                if len(int_args) == 2:
                    return len(range(int_args[0], int_args[1])) > 1
                return int_args[2] != 0 and len(range(int_args[0], int_args[1], int_args[2])) > 1
        return True
    if isinstance(it, (ast.List, ast.Tuple, ast.Set)):
        return len(it.elts) > 1
    return False


def _catches_permission_error(handler: ast.ExceptHandler) -> bool:
    exc_type = handler.type
    if exc_type is None:
        return False
    if isinstance(exc_type, ast.Name):
        return exc_type.id in {"PermissionError", "OSError"}
    if isinstance(exc_type, ast.Tuple):
        return any(isinstance(elt, ast.Name) and elt.id in {"PermissionError", "OSError"} for elt in exc_type.elts)
    return False


def _catches_import_error(handler: ast.ExceptHandler) -> bool:
    exc_type = handler.type
    if exc_type is None:
        return False
    if isinstance(exc_type, ast.Name):
        return exc_type.id in {"ImportError", "ModuleNotFoundError"}
    if isinstance(exc_type, ast.Tuple):
        return any(
            isinstance(elt, ast.Name) and elt.id in {"ImportError", "ModuleNotFoundError"}
            for elt in exc_type.elts
        )
    return False


def _classify_replace_call(call: ast.Call, aliases: _ImportAliases, path_vars: set[str]) -> str | None:
    func = call.func
    if isinstance(func, ast.Name) and func.id in aliases.os_replaces:
        return f"{func.id}()"
    if not isinstance(func, ast.Attribute) or func.attr != "replace":
        return None
    recv = func.value
    if isinstance(recv, ast.Name) and recv.id in aliases.os_modules:
        return f"{recv.id}.replace()"
    total_args = len(call.args) + len(call.keywords)
    if _is_path_class_ref(recv, aliases) and total_args == 2:
        return "Path.replace()"
    if _is_path_expr(recv, aliases, path_vars):
        return "Path.replace()"
    return None


def _is_shutil_rmtree_call(call: ast.Call, aliases: _ImportAliases) -> bool:
    func = call.func
    if isinstance(func, ast.Name) and func.id in aliases.shutil_btrees:
        return True
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "rmtree"
        and isinstance(func.value, ast.Name)
        and func.value.id in aliases.shutil_modules
    )


def _has_rmtree_handler(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg in {"onexc", "onerror"}:
            if not (isinstance(kw.value, ast.Constant) and kw.value.value is None):
                return True
    return False


def _classify_subprocess_call(call: ast.Call, aliases: _ImportAliases) -> str | None:
    func = call.func
    if isinstance(func, ast.Name) and func.id in aliases.subprocess_calls:
        return f"subprocess.{func.id}"
    if isinstance(func, ast.Attribute):
        if (
            func.attr in _SUBPROCESS_FUNCS
            and isinstance(func.value, ast.Name)
            and func.value.id in aliases.subprocess_modules
        ):
            return f"{func.value.id}.{func.attr}"
        if func.attr in {"system", "popen"} and isinstance(func.value, ast.Name) and func.value.id in aliases.os_modules:
            return f"{func.value.id}.{func.attr}"
        if func.attr == "create_subprocess_shell":
            return "create_subprocess_shell"
    return None


def _check_subprocess_call(
    call: ast.Call,
    call_name: str,
    rel_path: str,
    string_vars: dict[str, str],
    posix_guarded: bool,
    violations: list[PortabilityViolation],
) -> None:
    if call_name.endswith((".system", ".popen")) or call_name == "create_subprocess_shell":
        violations.append(
            PortabilityViolation(
                rule="unsafe_subprocess",
                file=rel_path,
                line=call.lineno,
                symbol=call_name,
                message=(
                    f"Avoid shell invocation via {call_name}; pass an explicit argv list "
                    "with sys.executable or shutil.which(...)"
                ),
            )
        )
        return

    for kw in call.keywords:
        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            violations.append(
                PortabilityViolation(
                    rule="unsafe_subprocess",
                    file=rel_path,
                    line=call.lineno,
                    symbol=f"{call_name}(shell=True)",
                    message=(
                        f"Avoid {call_name}(..., shell=True); pass an explicit argv list "
                        "with sys.executable or shutil.which(...)"
                    ),
                )
            )
            return

    cmd_expr = call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == "args"), None)
    if cmd_expr is None:
        return

    if isinstance(cmd_expr, (ast.Constant, ast.JoinedStr)):
        violations.append(
            PortabilityViolation(
                rule="unsafe_subprocess",
                file=rel_path,
                line=call.lineno,
                symbol=call_name,
                message=(
                    f"Pass an argv list rather than a string command to {call_name}; "
                    "use [sys.executable, ...] or [shutil.which(...), ...]"
                ),
            )
        )
        return

    if isinstance(cmd_expr, (ast.List, ast.Tuple)) and cmd_expr.elts:
        first = cmd_expr.elts[0]
        if isinstance(first, ast.Starred):
            return
        inferred = _infer_string_suffix_expr(first, string_vars)
        if inferred is not None:
            lower = inferred.strip().lower()
            base_name = Path(lower).name
            if lower.endswith(_BATCH_SUFFIXES) and not posix_guarded:
                violations.append(
                    PortabilityViolation(
                        rule="unsafe_subprocess",
                        file=rel_path,
                        line=call.lineno,
                        symbol=inferred,
                        message=(
                            f"Avoid direct .cmd/.bat invocation ({inferred!r}) in {call_name}; "
                            "resolve with shutil.which(...) or run via explicit interpreter"
                        ),
                    )
                )
            elif lower.endswith(_SCRIPT_SUFFIXES) and not posix_guarded:
                violations.append(
                    PortabilityViolation(
                        rule="unsafe_subprocess",
                        file=rel_path,
                        line=call.lineno,
                        symbol=inferred,
                        message=(
                            f"Do not invoke script {inferred!r} directly in {call_name}; "
                            "prefix with sys.executable or explicit interpreter / shutil.which(...)"
                        ),
                    )
                )
            elif base_name in _WIN_SHIM_COMMANDS and not posix_guarded:
                violations.append(
                    PortabilityViolation(
                        rule="unsafe_subprocess",
                        file=rel_path,
                        line=call.lineno,
                        symbol=base_name,
                        message=(
                            f"Resolve Windows .cmd shim {base_name!r} via shutil.which({base_name!r}) "
                            f"before passing to {call_name}"
                        ),
                    )
                )


def _scan_scope(
    rel_path: str,
    stmts: Sequence[ast.stmt],
    aliases: _ImportAliases,
    path_vars: set[str],
    string_vars: dict[str, str],
    violations: list[PortabilityViolation],
    *,
    is_win_compat: bool,
    inherited_posix_guard: bool = False,
) -> None:
    has_win32 = _scope_has_win32_guard(stmts, aliases)
    has_msvcrt = aliases.msvcrt_present

    def visit_expr(
        node: ast.AST,
        *,
        in_loop: bool,
        in_perm_try: bool,
        posix_guarded: bool,
        junction_targets: frozenset[str] = frozenset(),
    ) -> None:
        if isinstance(node, ast.Lambda):
            visit_expr(node.body, in_loop=False, in_perm_try=False, posix_guarded=posix_guarded)
            return
        if isinstance(node, ast.IfExp):
            guard_kind = _is_win32_check_expr(node.test, aliases)
            if_junc = (
                _extract_junction_targets_from_expr(node.test, aliases, include_combined=False)
                | _extract_junction_targets_from_expr(node.body, aliases, include_combined=False)
                | _extract_junction_targets_from_expr(node.orelse, aliases, include_combined=False)
            )
            child_junc = junction_targets | if_junc
            visit_expr(
                node.test,
                in_loop=in_loop,
                in_perm_try=in_perm_try,
                posix_guarded=posix_guarded,
                junction_targets=child_junc,
            )
            visit_expr(
                node.body,
                in_loop=in_loop,
                in_perm_try=in_perm_try,
                posix_guarded=posix_guarded or guard_kind == "posix",
                junction_targets=child_junc,
            )
            visit_expr(
                node.orelse,
                in_loop=in_loop,
                in_perm_try=in_perm_try,
                posix_guarded=posix_guarded or guard_kind == "nt",
                junction_targets=child_junc,
            )
            return
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            visit_expr(
                node.operand,
                in_loop=in_loop,
                in_perm_try=in_perm_try,
                posix_guarded=posix_guarded,
                junction_targets=junction_targets,
            )
            return
        if isinstance(node, ast.BoolOp):
            bool_junc = junction_targets | _extract_junction_targets_from_expr(
                node, aliases, include_combined=True
            )
            cur_guard = posix_guarded
            for val in node.values:
                visit_expr(
                    val,
                    in_loop=in_loop,
                    in_perm_try=in_perm_try,
                    posix_guarded=cur_guard,
                    junction_targets=bool_junc,
                )
                if isinstance(node.op, ast.And) and _is_win32_check_expr(val, aliases) == "posix":
                    cur_guard = True
            return

        if isinstance(node, ast.Call):
            replace_desc = _classify_replace_call(node, aliases, path_vars)
            if replace_desc is not None and not (has_win32 and in_loop and in_perm_try):
                violations.append(
                    PortabilityViolation(
                        rule="unguarded_atomic_replace",
                        file=rel_path,
                        line=node.lineno,
                        symbol=replace_desc,
                        message=(
                            f"Use win_compat.atomic_replace(src, dst) instead of bare {replace_desc} "
                            "without a Win32 PermissionError retry loop"
                        ),
                    )
                )

            if _is_shutil_rmtree_call(node, aliases) and not _has_rmtree_handler(node):
                violations.append(
                    PortabilityViolation(
                        rule="bare_rmtree",
                        file=rel_path,
                        line=node.lineno,
                        symbol="shutil.rmtree",
                        message=(
                            "Use win_compat.rmtree_force(path) instead of bare shutil.rmtree "
                            "without an onexc/onerror read-only handler"
                        ),
                    )
                )

            sub_name = _classify_subprocess_call(node, aliases)
            if sub_name is not None:
                _check_subprocess_call(node, sub_name, rel_path, string_vars, posix_guarded, violations)

            symlink_info = _symlink_call_info(node, aliases)
            if symlink_info is not None:
                sym_label, target_key = symlink_info
                if not is_win_compat and (not target_key or target_key not in junction_targets):
                    violations.append(
                        PortabilityViolation(
                            rule="bare_symlink_check",
                            file=rel_path,
                            line=node.lineno,
                            symbol=sym_label,
                            message=(
                                f"Use win_compat.is_link_or_junction(path) instead of bare {sym_label} "
                                "so Windows NTFS junctions are handled"
                            ),
                        )
                    )

            func = node.func
            if isinstance(func, ast.Attribute):
                if (
                    func.attr in {"flock", "lockf"}
                    and isinstance(func.value, ast.Name)
                    and func.value.id in aliases.fcntl_modules
                    and not has_msvcrt
                ):
                    violations.append(
                        PortabilityViolation(
                            rule="unguarded_fcntl_flock",
                            file=rel_path,
                            line=node.lineno,
                            symbol=f"fcntl.{func.attr}",
                            message=(
                                f"Use win_compat.shared_file_lock instead of direct fcntl.{func.attr} "
                                "without a Windows msvcrt locking branch"
                            ),
                        )
                    )
            elif isinstance(func, ast.Name):
                if func.id in aliases.fcntl_locks and not has_msvcrt:
                    violations.append(
                        PortabilityViolation(
                            rule="unguarded_fcntl_flock",
                            file=rel_path,
                            line=node.lineno,
                            symbol=f"fcntl.{func.id}",
                            message=(
                                f"Use win_compat.shared_file_lock instead of direct fcntl.{func.id} "
                                "without a Windows msvcrt locking branch"
                            ),
                        )
                    )

        if not posix_guarded:
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id in aliases.os_modules and node.attr in _POSIX_ONLY_OS_CALLS:
                    violations.append(
                        PortabilityViolation(
                            rule="unguarded_posix_only",
                            file=rel_path,
                            line=node.lineno,
                            symbol=f"os.{node.attr}",
                            message=(
                                f"Guard POSIX-only os.{node.attr} under os.name != 'nt' "
                                "(or use win_compat.current_uid_or_none)"
                            ),
                        )
                    )
                elif node.value.id in aliases.posix_modules:
                    mod_name = aliases.posix_modules[node.value.id]
                    if not (mod_name == "fcntl" and node.attr in {"flock", "lockf"} and not has_msvcrt):
                        violations.append(
                            PortabilityViolation(
                                rule="unguarded_posix_only",
                                file=rel_path,
                                line=node.lineno,
                                symbol=f"{mod_name}.{node.attr}",
                                message=(
                                    f"Guard POSIX-only {mod_name}.{node.attr} under os.name != 'nt' "
                                    "(or use win_compat.current_uid_or_none)"
                                ),
                            )
                        )
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in aliases.os_posix_calls:
                    sym = f"os.{aliases.os_posix_calls[node.func.id]}"
                    violations.append(
                        PortabilityViolation(
                            rule="unguarded_posix_only",
                            file=rel_path,
                            line=node.lineno,
                            symbol=sym,
                            message=(
                                f"Guard POSIX-only {sym} under os.name != 'nt' "
                                "(or use win_compat.current_uid_or_none)"
                            ),
                        )
                    )
                elif node.func.id in aliases.posix_modules and node.func.id not in aliases.fcntl_locks:
                    sym = aliases.posix_modules[node.func.id]
                    violations.append(
                        PortabilityViolation(
                            rule="unguarded_posix_only",
                            file=rel_path,
                            line=node.lineno,
                            symbol=sym,
                            message=(
                                f"Guard POSIX-only {sym} under os.name != 'nt' "
                                "(or use win_compat.current_uid_or_none)"
                            ),
                        )
                    )

        for child in ast.iter_child_nodes(node):
            visit_expr(
                child,
                in_loop=in_loop,
                in_perm_try=in_perm_try,
                posix_guarded=posix_guarded,
            )

    def visit_block(
        block: Sequence[ast.stmt],
        *,
        in_loop: bool,
        in_perm_try: bool,
        posix_guarded: bool,
        in_import_try: bool = False,
        trailing_junction_targets: frozenset[str] = frozenset(),
    ) -> None:
        cur_posix = posix_guarded
        for idx, stmt in enumerate(block):
            paired_junc: frozenset[str] = frozenset()
            next_junc = _stmt_pure_junction_targets(block[idx + 1], aliases) if idx + 1 < len(block) else frozenset()
            if isinstance(stmt, ast.If):
                prev_junc = _stmt_pure_junction_targets(block[idx - 1], aliases) if idx > 0 else frozenset()
                elif_junc = _elif_chain_pure_junction_targets(stmt, aliases)
                paired_junc = prev_junc | next_junc | elif_junc
                if trailing_junction_targets and _stmts_always_exit(stmt.body):
                    paired_junc = paired_junc | trailing_junction_targets
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                paired_junc = next_junc
            visit_stmt(
                stmt,
                in_loop=in_loop,
                in_perm_try=in_perm_try,
                posix_guarded=cur_posix,
                in_import_try=in_import_try,
                paired_junction_targets=paired_junc,
            )
            if isinstance(stmt, ast.If) and _is_win32_check_expr(stmt.test, aliases) == "nt":
                if _stmts_always_exit(stmt.body) and not stmt.orelse:
                    cur_posix = True

    def visit_stmt(
        stmt: ast.stmt,
        *,
        in_loop: bool,
        in_perm_try: bool,
        posix_guarded: bool,
        in_import_try: bool = False,
        paired_junction_targets: frozenset[str] = frozenset(),
    ) -> None:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in stmt.decorator_list:
                visit_expr(dec, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)
            for d in stmt.args.defaults:
                visit_expr(d, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)
            for kd in stmt.args.kw_defaults:
                if kd is not None:
                    visit_expr(kd, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)
            child_aliases = aliases.extend_from_stmts(stmt.body)
            child_pvars, child_svars = _collect_scope_vars(
                stmt.body,
                child_aliases,
                stmt.args,
                inherited_path_vars=path_vars,
            )
            _scan_scope(
                rel_path,
                stmt.body,
                child_aliases,
                child_pvars,
                child_svars,
                violations,
                is_win_compat=is_win_compat,
                inherited_posix_guard=posix_guarded,
            )
            return

        if isinstance(stmt, ast.ClassDef):
            for dec in stmt.decorator_list:
                visit_expr(dec, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)
            for base in stmt.bases:
                visit_expr(base, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)
            for kw in stmt.keywords:
                visit_expr(kw.value, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)
            cls_aliases = aliases.extend_from_stmts(stmt.body)
            cls_pvars, cls_svars = _collect_scope_vars(
                stmt.body,
                cls_aliases,
                inherited_path_vars=path_vars,
            )
            _scan_scope(
                rel_path,
                stmt.body,
                cls_aliases,
                cls_pvars,
                cls_svars,
                violations,
                is_win_compat=is_win_compat,
                inherited_posix_guard=posix_guarded,
            )
            return

        if isinstance(stmt, ast.Import) and not posix_guarded and not in_import_try:
            for alias in stmt.names:
                if alias.name in _POSIX_ONLY_MODULES:
                    violations.append(
                        PortabilityViolation(
                            rule="unguarded_posix_only",
                            file=rel_path,
                            line=stmt.lineno,
                            symbol=alias.name,
                            message=(
                                f"Guard POSIX-only import {alias.name} under os.name != 'nt' "
                                "(or use win_compat.current_uid_or_none / win_compat.shared_file_lock)"
                            ),
                        )
                    )
            return

        if (
            isinstance(stmt, ast.ImportFrom)
            and stmt.level == 0
            and stmt.module in _POSIX_ONLY_MODULES
            and not posix_guarded
            and not in_import_try
        ):
            violations.append(
                PortabilityViolation(
                    rule="unguarded_posix_only",
                    file=rel_path,
                    line=stmt.lineno,
                    symbol=stmt.module,
                    message=(
                        f"Guard POSIX-only import from {stmt.module} under os.name != 'nt' "
                        "(or use win_compat.current_uid_or_none / win_compat.shared_file_lock)"
                    ),
                )
            )
            return

        if isinstance(stmt, ast.If):
            visit_expr(
                stmt.test,
                in_loop=in_loop,
                in_perm_try=in_perm_try,
                posix_guarded=posix_guarded,
                junction_targets=paired_junction_targets,
            )
            guard_kind = _is_win32_check_expr(stmt.test, aliases)
            body_posix = posix_guarded or guard_kind == "posix"
            else_posix = posix_guarded or guard_kind == "nt"
            visit_block(
                stmt.body,
                in_loop=in_loop,
                in_perm_try=in_perm_try,
                posix_guarded=body_posix,
                in_import_try=in_import_try,
            )
            visit_block(
                stmt.orelse,
                in_loop=in_loop,
                in_perm_try=in_perm_try,
                posix_guarded=else_posix,
                in_import_try=in_import_try,
            )
            return

        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                visit_expr(stmt.target, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)
                visit_expr(stmt.iter, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)
            else:
                visit_expr(stmt.test, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)
            body_in_loop = in_loop or _is_valid_retry_loop(stmt)
            visit_block(
                stmt.body,
                in_loop=body_in_loop,
                in_perm_try=in_perm_try,
                posix_guarded=posix_guarded,
                in_import_try=in_import_try,
            )
            visit_block(
                stmt.orelse,
                in_loop=in_loop,
                in_perm_try=in_perm_try,
                posix_guarded=posix_guarded,
                in_import_try=in_import_try,
            )
            return

        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                visit_expr(item.context_expr, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)
                if item.optional_vars is not None:
                    visit_expr(item.optional_vars, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)
            visit_block(
                stmt.body,
                in_loop=in_loop,
                in_perm_try=in_perm_try,
                posix_guarded=posix_guarded,
                in_import_try=in_import_try,
            )
            return

        if isinstance(stmt, (ast.Try, ast.TryStar)):
            catches_perm = any(_catches_permission_error(h) for h in stmt.handlers)
            catches_import = any(_catches_import_error(h) for h in stmt.handlers)
            body_in_perm = in_perm_try or (in_loop and catches_perm)
            visit_block(
                stmt.body,
                in_loop=in_loop,
                in_perm_try=body_in_perm,
                posix_guarded=posix_guarded,
                in_import_try=in_import_try or catches_import,
                trailing_junction_targets=paired_junction_targets,
            )
            for handler in stmt.handlers:
                if handler.type is not None:
                    visit_expr(handler.type, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)
                visit_block(
                    handler.body,
                    in_loop=in_loop,
                    in_perm_try=in_perm_try,
                    posix_guarded=posix_guarded,
                    in_import_try=in_import_try,
                )
            visit_block(
                stmt.orelse,
                in_loop=in_loop,
                in_perm_try=in_perm_try,
                posix_guarded=posix_guarded,
                in_import_try=in_import_try,
            )
            visit_block(
                stmt.finalbody,
                in_loop=in_loop,
                in_perm_try=in_perm_try,
                posix_guarded=posix_guarded,
                in_import_try=in_import_try,
            )
            return

        if isinstance(stmt, ast.Match):
            visit_expr(stmt.subject, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)
            for case in stmt.cases:
                if case.guard is not None:
                    visit_expr(case.guard, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)
                visit_block(
                    case.body,
                    in_loop=in_loop,
                    in_perm_try=in_perm_try,
                    posix_guarded=posix_guarded,
                    in_import_try=in_import_try,
                )
            return

        for child in ast.iter_child_nodes(stmt):
            visit_expr(child, in_loop=in_loop, in_perm_try=in_perm_try, posix_guarded=posix_guarded)

    visit_block(stmts, in_loop=False, in_perm_try=False, posix_guarded=inherited_posix_guard)


def _is_os_path_isjunction_ref(node: ast.AST, aliases: _ImportAliases) -> bool:
    if isinstance(node, ast.Call):
        if (
            isinstance(node.func, ast.Name)
            and node.func.id in {"getattr", "hasattr"}
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "isjunction"
        ):
            target = node.args[0]
            if (
                isinstance(target, ast.Attribute)
                and target.attr == "path"
                and isinstance(target.value, ast.Name)
                and target.value.id in aliases.os_modules
            ):
                return True
            if isinstance(target, ast.Name) and target.id in aliases.os_path_modules:
                return True
    if isinstance(node, ast.Attribute) and node.attr == "isjunction":
        target = node.value
        if (
            isinstance(target, ast.Attribute)
            and target.attr == "path"
            and isinstance(target.value, ast.Name)
            and target.value.id in aliases.os_modules
        ):
            return True
        if isinstance(target, ast.Name) and target.id in aliases.os_path_modules:
            return True
    return False


def _scope_mentions_reparse_tag(stmts: Sequence[ast.stmt]) -> bool:
    stack: list[ast.AST] = list(stmts)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(cur, ast.Constant) and cur.value == "st_reparse_tag":
            return True
        if isinstance(cur, ast.Attribute) and cur.attr == "st_reparse_tag":
            return True
        stack.extend(ast.iter_child_nodes(cur))
    return False


def _check_adhoc_isjunction(
    filename: str,
    tree: ast.Module,
    aliases: _ImportAliases,
    violations: list[PortabilityViolation],
) -> None:
    def _walk_scope(stmts: Sequence[ast.stmt], *, scope_has_reparse: bool) -> None:
        stack: list[ast.AST] = list(stmts)
        while stack:
            cur = stack.pop()
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_has_reparse = _scope_mentions_reparse_tag(cur.body)
                _walk_scope(cur.body, scope_has_reparse=fn_has_reparse)
                continue
            if isinstance(cur, ast.ClassDef):
                cls_has_reparse = _scope_mentions_reparse_tag(cur.body)
                _walk_scope(cur.body, scope_has_reparse=cls_has_reparse)
                continue
            if not scope_has_reparse and _is_os_path_isjunction_ref(cur, aliases):
                lineno = getattr(cur, "lineno", 1)
                violations.append(
                    PortabilityViolation(
                        file=filename,
                        line=lineno,
                        rule="adhoc_isjunction",
                        symbol="os.path.isjunction",
                        message=(
                            "Use tools.guardrails.win_compat.is_link_or_junction(path) instead of "
                            "ad-hoc os.path.isjunction (missing on Python 3.11 without a "
                            "st_reparse_tag == 0xA0000003 fallback)"
                        ),
                    )
                )
                continue
            stack.extend(ast.iter_child_nodes(cur))

    _walk_scope(tree.body, scope_has_reparse=_scope_mentions_reparse_tag(tree.body))


def scan_source(source: str, filename: str = "<string>") -> list[PortabilityViolation]:
    tree = ast.parse(source, filename=filename)
    base_aliases = _ImportAliases(
        os_modules=frozenset(),
        os_replaces=frozenset(),
        os_posix_calls={},
        os_path_modules=frozenset(),
        os_path_islinks=frozenset(),
        pathlib_modules=frozenset(),
        path_classes=frozenset(),
        shutil_modules=frozenset(),
        shutil_btrees=frozenset(),
        subprocess_modules=frozenset(),
        subprocess_calls=frozenset(),
        fcntl_modules=frozenset(),
        fcntl_locks=frozenset(),
        posix_modules={},
        msvcrt_present=False,
    )
    mod_aliases = base_aliases.extend_from_stmts(tree.body)
    mod_pvars, mod_svars = _collect_scope_vars(tree.body, mod_aliases)
    violations: list[PortabilityViolation] = []
    is_win_compat = Path(filename).name == "win_compat.py"
    _scan_scope(
        filename,
        tree.body,
        mod_aliases,
        mod_pvars,
        mod_svars,
        violations,
        is_win_compat=is_win_compat,
    )
    if not is_win_compat:
        _check_adhoc_isjunction(filename, tree, mod_aliases, violations)
    return violations


def _is_test_rel(rel_posix: str) -> bool:
    name = Path(rel_posix).name
    parts = Path(rel_posix).parts
    if "tests" in parts or "test" in parts:
        return True
    return name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"


def _collect_python_files_checked(
    roots: Sequence[Path],
    *,
    repo_root: Path | None = None,
    include_tests: bool = False,
) -> tuple[list[tuple[Path, str]], list[PortabilityViolation]]:
    found: list[tuple[Path, str]] = []
    invalid: list[PortabilityViolation] = []
    seen: set[Path] = set()
    base_root = repo_root.resolve() if repo_root is not None else None
    for raw_root in roots:
        disp = raw_root.as_posix()
        if base_root is not None and raw_root.is_absolute():
            try:
                if raw_root.is_relative_to(base_root):
                    disp = raw_root.relative_to(base_root).as_posix()
            except ValueError:
                pass
        if is_link_or_junction(raw_root):
            invalid.append(
                PortabilityViolation(
                    file=disp,
                    line=1,
                    rule="W000_INVALID_ROOT",
                    symbol=raw_root.name or disp,
                    message=f"Refusing symlink or junction scan root: {raw_root}",
                )
            )
            continue
        if not raw_root.exists():
            invalid.append(
                PortabilityViolation(
                    file=disp,
                    line=1,
                    rule="W000_INVALID_ROOT",
                    symbol=raw_root.name or disp,
                    message=f"Missing portability scan root: {raw_root}",
                )
            )
            continue
        if raw_root.is_file():
            if raw_root.suffix in {".py", ".pyw"}:
                resolved = raw_root.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    rel = (
                        resolved.relative_to(base_root).as_posix()
                        if base_root is not None and resolved.is_relative_to(base_root)
                        else raw_root.as_posix()
                    )
                    if include_tests or not _is_test_rel(rel):
                        found.append((resolved, rel))
            continue
        if not raw_root.is_dir():
            invalid.append(
                PortabilityViolation(
                    file=disp,
                    line=1,
                    rule="W000_INVALID_ROOT",
                    symbol=raw_root.name or disp,
                    message=f"Scan root is neither a file nor a directory: {raw_root}",
                )
            )
            continue
        root_resolved = raw_root.resolve()
        rel_root_parts = (
            root_resolved.relative_to(base_root).parts
            if base_root is not None and root_resolved.is_relative_to(base_root)
            else (raw_root.name,)
        )
        root_include_tests = include_tests or ("tests" in rel_root_parts)
        for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
            cur = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames if d not in SKIP_DIRS and not is_link_or_junction(cur / d)
            )
            for fname in sorted(filenames):
                if not fname.endswith((".py", ".pyw")):
                    continue
                fp = cur / fname
                if is_link_or_junction(fp):
                    continue
                resolved = fp.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                rel = (
                    resolved.relative_to(base_root).as_posix()
                    if base_root is not None and resolved.is_relative_to(base_root)
                    else resolved.relative_to(root_resolved).as_posix()
                )
                if root_include_tests or not _is_test_rel(rel):
                    found.append((resolved, rel))
    found.sort(key=lambda item: item[1])
    return found, invalid


def collect_python_files(
    roots: Sequence[Path],
    *,
    repo_root: Path | None = None,
    include_tests: bool = False,
) -> list[tuple[Path, str]]:
    found, _invalid = _collect_python_files_checked(
        roots,
        repo_root=repo_root,
        include_tests=include_tests,
    )
    return found


def scan_paths(
    roots: Sequence[Path],
    *,
    repo_root: Path | None = None,
    include_tests: bool = False,
) -> PortabilityReport:
    started = time.perf_counter()
    if not roots:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return PortabilityReport(
            files_scanned=0,
            elapsed_ms=elapsed_ms,
            violations=(
                PortabilityViolation(
                    file=".",
                    line=1,
                    rule="W000_INVALID_ROOT",
                    symbol="roots",
                    message="No scan roots provided.",
                ),
            ),
        )
    files, invalid = _collect_python_files_checked(
        roots,
        repo_root=repo_root,
        include_tests=include_tests,
    )
    all_violations: list[PortabilityViolation] = list(invalid)
    for full_path, rel_path in files:
        with tokenize.open(full_path) as handle:
            source = handle.read()
        all_violations.extend(scan_source(source, filename=rel_path))
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return PortabilityReport(
        files_scanned=len(files),
        elapsed_ms=elapsed_ms,
        violations=tuple(all_violations),
    )


def _resolve_root_rel_posix(raw_root: Path, base_root: Path) -> str | None:
    if not raw_root.is_absolute():
        cleaned = raw_root.as_posix().replace("\\", "/")
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        cleaned = cleaned.rstrip("/")
        if cleaned in {"", "."}:
            return ""
        if ".." in Path(cleaned).parts:
            return None
        return cleaned
    abs_root = Path(os.path.abspath(raw_root))
    abs_base = Path(os.path.abspath(base_root))
    if abs_root == abs_base:
        return ""
    if abs_root.is_relative_to(abs_base):
        return abs_root.relative_to(abs_base).as_posix().rstrip("/")
    try:
        resolved_root = raw_root.resolve()
    except OSError:
        return None
    if resolved_root == base_root:
        return ""
    if resolved_root.is_relative_to(base_root):
        return resolved_root.relative_to(base_root).as_posix().rstrip("/")
    return None


def scan_staged(
    roots: Sequence[Path],
    *,
    repo_root: Path,
    include_tests: bool = False,
    staged_index: StagedIndexSnapshot | None = None,
) -> PortabilityReport:
    started = time.perf_counter()
    if not roots:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return PortabilityReport(
            files_scanned=0,
            elapsed_ms=elapsed_ms,
            violations=(
                PortabilityViolation(
                    file=".",
                    line=1,
                    rule="W000_INVALID_ROOT",
                    symbol="roots",
                    message="No scan roots provided.",
                ),
            ),
        )

    resolved_repo = repo_root.resolve()
    all_violations: list[PortabilityViolation] = []
    valid_roots: list[tuple[str, bool]] = []
    files_scanned = 0

    ctx: contextlib.AbstractContextManager[StagedIndexSnapshot] = (
        contextlib.nullcontext(staged_index)
        if staged_index is not None
        else StagedIndexSnapshot.from_repo(resolved_repo)
    )
    with ctx as active_index:
        for raw_root in roots:
            rel_root = _resolve_root_rel_posix(raw_root, resolved_repo)
            if rel_root is None:
                all_violations.append(
                    PortabilityViolation(
                        file=raw_root.as_posix(),
                        line=1,
                        rule="W000_INVALID_ROOT",
                        symbol=raw_root.name or raw_root.as_posix(),
                        message=f"Scan root is outside --repo-root: {raw_root}",
                    )
                )
                continue
            if rel_root and active_index.is_staged_symlink(rel_root):
                all_violations.append(
                    PortabilityViolation(
                        file=rel_root,
                        line=1,
                        rule="W000_INVALID_ROOT",
                        symbol=Path(rel_root).name or rel_root,
                        message=f"Refusing symlink or junction scan root: {raw_root}",
                    )
                )
                continue
            root_include_tests = include_tests or (
                bool(rel_root) and "tests" in Path(rel_root).parts
            )
            valid_roots.append((rel_root, root_include_tests))

        for rel in sorted(active_index.changed_paths):
            if not rel.endswith((".py", ".pyw")):
                continue
            parts = Path(rel).parts
            if any(part in SKIP_DIRS for part in parts[:-1]):
                continue
            matching_inc = [
                inc
                for rr, inc in valid_roots
                if rr == "" or rel == rr or rel.startswith(rr + "/")
            ]
            if not matching_inc:
                continue
            if not any(matching_inc) and _is_test_rel(rel):
                continue
            if active_index.is_staged_symlink(rel):
                all_violations.append(
                    PortabilityViolation(
                        file=rel,
                        line=1,
                        rule="W000_INVALID_ROOT",
                        symbol=Path(rel).name or rel,
                        message=f"Refusing staged symlink: {rel}",
                    )
                )
                continue
            blob = active_index.read_blob(rel)
            if blob is None:
                continue
            encoding, _ = tokenize.detect_encoding(io.BytesIO(blob).readline)
            source = blob.decode(encoding)
            files_scanned += 1
            all_violations.extend(scan_source(source, filename=rel))

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return PortabilityReport(
        files_scanned=files_scanned,
        elapsed_ms=elapsed_ms,
        violations=tuple(all_violations),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AST fitness scanner for Windows portability invariants."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[2],
        help="Repository root directory.",
    )
    parser.add_argument(
        "--roots",
        nargs="+",
        default=None,
        help="Files or directories to scan (relative to --repo-root or absolute).",
    )
    parser.add_argument(
        "--include-tests",
        action="store_true",
        help="Also scan test files.",
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Scan staged git index blobs for changed Python files.",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    repo_root = args.repo_root.resolve()
    if args.roots is None:
        if args.staged:
            resolved_roots = [repo_root / name for name in DEFAULT_ROOTS]
        else:
            resolved_roots = [
                repo_root / name for name in DEFAULT_ROOTS if (repo_root / name).exists()
            ]
            if not resolved_roots:
                resolved_roots = [repo_root / DEFAULT_ROOTS[0]]
    else:
        resolved_roots = [
            p if p.is_absolute() else (repo_root / p)
            for p in (Path(raw) for raw in args.roots)
        ]
    if args.staged:
        report = scan_staged(
            resolved_roots,
            repo_root=repo_root,
            include_tests=bool(args.include_tests),
        )
    else:
        report = scan_paths(
            resolved_roots,
            repo_root=repo_root,
            include_tests=bool(args.include_tests),
        )
    if args.json_output:
        sys.stdout.write(json.dumps(report.to_dict(), indent=2) + "\n")
    else:
        status = "PASS" if report.ok else "FAIL"
        sys.stdout.write(
            f"[{status}] windows_portability_ast: scanned {report.files_scanned} file(s) "
            f"in {report.elapsed_ms:.1f}ms, violations={len(report.violations)}\n"
        )
        for v in report.violations:
            sys.stderr.write(f"  - {v.file}:{v.line} [{v.rule}] {v.message}\n")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
