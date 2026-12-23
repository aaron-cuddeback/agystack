#!/usr/bin/env python3
"""Subprocess-aware coverage-context inner-loop Regression Test Selection (RTS).

Combines COVERAGE_PROCESS_START subprocess tracing, static AST imports, and static
CLI/script path-reference scanning across tests/ to select fast inner-loop pytest
subsets while failing closed to the full suite under CI, --strict-full, shared
config edits, or unmapped source changes (Decision D6).
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import posixpath
import re
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

INDEX_SCHEMA_VERSION = 1
DEFAULT_INDEX_REL = ".rts-coverage-index.json"

EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        ".audit-tools",
        ".quarantine",
    }
)

FULL_SUITE_TRIGGER_NAMES: frozenset[str] = frozenset(
    {
        "conftest.py",
        "pyproject.toml",
        "pytest.ini",
        "setup.cfg",
        "setup.py",
        "Makefile",
    }
)

FULL_SUITE_TRIGGER_PREFIXES: tuple[str, ...] = (
    ".github/",
    "policy/",
    "requirements",
)

_PY_SCRIPT_LITERAL_RE = re.compile(r"([A-Za-z0-9_./-]+\.py)\b")


@dataclass(frozen=True)
class SelectionPlan:
    selected_tests: tuple[str, ...]
    all_tests: tuple[str, ...]
    changed_files: tuple[str, ...]
    fallback_full_suite: bool
    reason: str
    sources: dict[str, list[str]]

    def to_dict(self) -> dict[str, object]:
        return {
            "selected_tests": list(self.selected_tests),
            "all_tests": list(self.all_tests),
            "changed_files": list(self.changed_files),
            "fallback_full_suite": self.fallback_full_suite,
            "reason": self.reason,
            "sources": self.sources,
        }


def _is_truthy(raw: str | None) -> bool:
    return bool(raw and raw.strip().lower() in ("1", "true", "yes", "on"))


def _normalize_rel_posix(root: Path, raw: str | Path) -> str:
    candidate = Path(raw)
    if candidate.is_absolute():
        try:
            rel = candidate.resolve().relative_to(root.resolve())
            return rel.as_posix()
        except ValueError:
            return f"../{candidate.name or 'escaped'}"
    text = str(raw).replace("\\", "/").strip()
    if not text:
        return ""
    norm = posixpath.normpath(text)
    if norm == ".":
        return ""
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def discover_test_files(root: Path, test_roots: Sequence[str] = ("tests",)) -> list[str]:
    resolved_root = root.resolve()
    found: set[str] = set()
    for tr in test_roots:
        base = resolved_root / tr
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
            cur = Path(dirpath)
            for fname in sorted(filenames):
                if fname.startswith("test_") and fname.endswith(".py"):
                    rel = (cur / fname).resolve().relative_to(resolved_root).as_posix()
                    found.add(rel)
    return sorted(found)


def discover_source_files(root: Path) -> list[str]:
    resolved_root = root.resolve()
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(resolved_root):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
        cur = Path(dirpath)
        for fname in sorted(filenames):
            if not fname.endswith(".py"):
                continue
            rel = (cur / fname).resolve().relative_to(resolved_root).as_posix()
            if rel.startswith("tests/") or "/tests/" in rel:
                continue
            found.append(rel)
    return sorted(found)


def _is_full_suite_trigger(rel_posix: str) -> bool:
    if not rel_posix or rel_posix in (".", "..") or rel_posix.startswith(("../", "/")):
        return True
    name = Path(rel_posix).name
    if name in FULL_SUITE_TRIGGER_NAMES:
        return True
    if name.startswith("requirements") and name.endswith(".txt"):
        return True
    return any(rel_posix.startswith(prefix) for prefix in FULL_SUITE_TRIGGER_PREFIXES)


def _extract_string_literals_and_imports(test_path: Path) -> tuple[set[str], set[str]]:
    try:
        tree = ast.parse(test_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return set(), set()

    imports: set[str] = set()
    strings: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imports.add(node.module)
                for alias in node.names:
                    imports.add(f"{node.module}.{alias.name}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            strings.add(node.value)
    return imports, strings


def scan_static_dependency_map(
    root: Path,
    *,
    test_files: Sequence[str] | None = None,
    source_files: Sequence[str] | None = None,
) -> dict[str, list[str]]:
    resolved_root = root.resolve()
    tests = list(test_files) if test_files is not None else discover_test_files(resolved_root)
    sources = (
        list(source_files) if source_files is not None else discover_source_files(resolved_root)
    )

    by_module: dict[str, set[str]] = {}
    by_basename: dict[str, set[str]] = {}
    source_set = set(sources)
    for src in sources:
        rel_no_ext = src[:-3]
        dotted = rel_no_ext.replace("/", ".")
        by_module.setdefault(dotted, set()).add(src)
        stem = Path(src).stem
        if stem != "__init__":
            by_module.setdefault(stem, set()).add(src)
        by_basename.setdefault(Path(src).name, set()).add(src)
        if dotted.endswith(".__init__"):
            by_module.setdefault(dotted[: -len(".__init__")], set()).add(src)

    reverse_map: dict[str, set[str]] = {src: set() for src in sources}
    for test_rel in tests:
        imports, strings = _extract_string_literals_and_imports(resolved_root / test_rel)
        for mod_name in imports:
            parts = mod_name.split(".")
            for idx in range(len(parts), 0, -1):
                prefix = ".".join(parts[:idx])
                for src in by_module.get(prefix, ()):
                    reverse_map[src].add(test_rel)
            leaf = parts[-1]
            for src in by_module.get(leaf, ()):
                reverse_map[src].add(test_rel)

        for lit in strings:
            norm = lit.replace("\\", "/")
            if norm in source_set:
                reverse_map[norm].add(test_rel)
            if norm in by_basename:
                for src in by_basename[norm]:
                    reverse_map[src].add(test_rel)
            for match in _PY_SCRIPT_LITERAL_RE.findall(norm):
                cleaned = match.lstrip("./")
                if cleaned in source_set:
                    reverse_map[cleaned].add(test_rel)
                bname = Path(cleaned).name
                if bname in by_basename:
                    for src in by_basename[bname]:
                        reverse_map[src].add(test_rel)

    return {src: sorted(mapped) for src, mapped in sorted(reverse_map.items()) if mapped}


def _extract_test_rel_from_context(
    context: str,
    test_by_module: Mapping[str, str],
) -> str | None:
    if not context:
        return None
    left = context.split("|", 1)[0].strip()
    if not left:
        return None
    known_tests = sorted(set(test_by_module.values()))
    known_set = set(known_tests)
    if "::" in left:
        raw_node = left.split("::", 1)[0].strip().replace("\\", "/")
        node_file = posixpath.normpath(raw_node) if raw_node else ""
        if node_file == ".":
            node_file = ""
        while node_file.startswith("./"):
            node_file = node_file[2:]
        if node_file in known_set:
            return node_file
        if node_file.endswith(".py"):
            dotted = node_file[:-3].lstrip("/").replace("/", ".")
            if dotted in test_by_module:
                return test_by_module[dotted]
        if node_file:
            suffix_matches = [t for t in known_tests if t.endswith(f"/{node_file}")]
            if len(suffix_matches) == 1:
                return suffix_matches[0]
            prefix_matches = [t for t in known_tests if node_file.endswith(f"/{t}")]
            if len(prefix_matches) == 1:
                return prefix_matches[0]
        stem = Path(node_file).stem
        if stem in test_by_module:
            return test_by_module[stem]
    parts = left.split(".")
    for idx in range(len(parts), 0, -1):
        candidate = ".".join(parts[:idx])
        if candidate in test_by_module:
            return test_by_module[candidate]
    return None


def parse_coverage_sqlite(
    db_path: Path,
    root: Path,
    *,
    test_files: Sequence[str] | None = None,
) -> dict[str, list[str]]:
    resolved_root = root.resolve()
    tests = list(test_files) if test_files is not None else discover_test_files(resolved_root)
    test_by_module: dict[str, str] = {}
    stem_counts: dict[str, int] = {}
    for tref in tests:
        stem = Path(tref).stem
        stem_counts[stem] = stem_counts.get(stem, 0) + 1
    for tref in tests:
        dotted = tref[:-3].replace("/", ".")
        test_by_module[dotted] = tref
        stem = Path(tref).stem
        if stem_counts.get(stem) == 1:
            test_by_module[stem] = tref

    reverse_map: dict[str, set[str]] = {}
    conn = sqlite3.connect(str(db_path))
    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        if "file" not in tables or "context" not in tables or not (tables & {"line_bits", "arc"}):
            raise sqlite3.DatabaseError(
                "missing required coverage tables (file, context, line_bits/arc)"
            )
        subqueries: list[str] = []
        if "line_bits" in tables:
            subqueries.append("SELECT file_id, context_id FROM line_bits")
        if "arc" in tables:
            subqueries.append("SELECT file_id, context_id FROM arc")
        union_sql = " UNION ".join(subqueries)
        rows = conn.execute(
            f"""
            SELECT DISTINCT f.path, c.context
            FROM ({union_sql}) cov
            JOIN file f ON f.id = cov.file_id
            JOIN context c ON c.id = cov.context_id
            WHERE c.context != ''
            """
        ).fetchall()
    finally:
        conn.close()

    for raw_file, context in rows:
        if not isinstance(raw_file, str):
            continue
        raw_path = Path(raw_file.replace("\\", "/"))
        candidate = raw_path if raw_path.is_absolute() else (resolved_root / raw_path)
        try:
            rel_src = candidate.resolve().relative_to(resolved_root).as_posix()
        except ValueError:
            continue
        if rel_src.startswith("tests/") or "/tests/" in rel_src:
            continue
        test_rel = _extract_test_rel_from_context(str(context), test_by_module)
        if test_rel is not None:
            reverse_map.setdefault(rel_src, set()).add(test_rel)
    return {src: sorted(mapped) for src, mapped in sorted(reverse_map.items()) if mapped}


def _is_valid_str_list_map(raw: object) -> bool:
    if not isinstance(raw, dict):
        return False
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, list):
            return False
        if not all(isinstance(item, str) for item in v):
            return False
    return True


def load_rts_index_file(
    index_path: Path,
) -> tuple[dict[str, object] | None, bool, str | None]:
    if not os.path.lexists(index_path):
        return None, False, None
    try:
        loaded = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, True, f"Corrupt or unreadable RTS index ({index_path}): {exc}"
    if not isinstance(loaded, dict):
        return (
            None,
            True,
            f"Corrupt or unreadable RTS index ({index_path}): root must be a JSON object",
        )
    for map_key in ("coverage_map", "static_map"):
        if map_key in loaded and not _is_valid_str_list_map(loaded[map_key]):
            return (
                None,
                True,
                f"Corrupt or unreadable RTS index ({index_path}): malformed {map_key}",
            )
    return loaded, False, None


def load_coverage_sqlite_safe(
    db_path: Path,
    root: Path,
    *,
    test_files: Sequence[str] | None = None,
) -> tuple[dict[str, list[str]], bool, str | None]:
    if not db_path.is_file():
        return {}, True, f"Coverage SQLite file missing or not a file ({db_path})"
    try:
        cov_map = parse_coverage_sqlite(db_path, root, test_files=test_files)
    except (OSError, sqlite3.DatabaseError) as exc:
        return {}, True, f"Corrupt or unreadable coverage SQLite ({db_path}): {exc}"
    return cov_map, False, None


def build_subprocess_aware_coverage_index(
    root: Path,
    *,
    output_path: Path | None = None,
    test_roots: Sequence[str] = ("tests",),
    python_executable: str | None = None,
) -> dict[str, object]:
    resolved_root = root.resolve()
    py_exe = python_executable or sys.executable
    test_files = discover_test_files(resolved_root, test_roots)
    static_map = scan_static_dependency_map(resolved_root, test_files=test_files)

    with tempfile.TemporaryDirectory(prefix="rts-cov-index-") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        cov_data = tmp_dir / ".coverage"
        parent_rc = tmp_dir / ".coveragerc.parent"
        child_rc = tmp_dir / ".coveragerc.child"
        boot_dir = tmp_dir / "pyboot"
        boot_dir.mkdir(parents=True, exist_ok=True)

        omit_block = [
            "omit =",
            "    */tests/*",
            "    */.venv/*",
            "    */.audit-tools/*",
            "",
        ]
        parent_rc.write_text(
            "\n".join(
                [
                    "[run]",
                    f"data_file = {cov_data}",
                    "parallel = True",
                    "dynamic_context = test_function",
                    *omit_block,
                ]
            ),
            encoding="utf-8",
        )
        child_rc.write_text(
            "\n".join(
                [
                    "[run]",
                    f"data_file = {cov_data}",
                    "parallel = True",
                    "context = ${RTS_ACTIVE_TEST_CONTEXT}",
                    *omit_block,
                ]
            ),
            encoding="utf-8",
        )
        (boot_dir / "rts_cov_plugin.py").write_text(
            "import os\n"
            "def pytest_runtest_setup(item):\n"
            "    os.environ['RTS_ACTIVE_TEST_CONTEXT'] = f'{item.nodeid}|run'\n"
            "def pytest_runtest_teardown(item, nextitem):\n"
            "    os.environ.pop('RTS_ACTIVE_TEST_CONTEXT', None)\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH", "")
        chain_sc = [
            str(Path(entry) / "sitecustomize.py")
            for entry in existing_pp.split(os.pathsep)
            if entry and (Path(entry) / "sitecustomize.py").is_file()
        ]
        sc_lines = [
            "import importlib.util as _ilu",
            "import os as _os",
            f"for _idx, _sc in enumerate({chain_sc!r}):",
            "    _spec = _ilu.spec_from_file_location(f'_rts_chain_sc_{_idx}', _sc)",
            "    if _spec is not None and _spec.loader is not None:",
            "        _mod = _ilu.module_from_spec(_spec)",
            "        _spec.loader.exec_module(_mod)",
            "if _os.environ.get('RTS_ACTIVE_TEST_CONTEXT'):",
            "    import coverage",
            "    coverage.process_startup()",
            "",
        ]
        (boot_dir / "sitecustomize.py").write_text("\n".join(sc_lines), encoding="utf-8")

        env["COVERAGE_PROCESS_START"] = str(child_rc)
        env["COVERAGE_FILE"] = str(cov_data)
        env["PYTHONPATH"] = os.pathsep.join([str(boot_dir), str(resolved_root)])
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        run_proc = subprocess.run(
            [
                py_exe,
                "-m",
                "coverage",
                "run",
                f"--rcfile={parent_rc}",
                "-m",
                "pytest",
                "-p",
                "rts_cov_plugin",
                "-q",
                *test_files,
            ],
            cwd=resolved_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if run_proc.returncode != 0:
            raise RuntimeError(
                f"coverage pytest run failed (rc={run_proc.returncode}):\n"
                f"{run_proc.stdout}\n{run_proc.stderr}"
            )

        combine_proc = subprocess.run(
            [py_exe, "-m", "coverage", "combine", f"--rcfile={parent_rc}"],
            cwd=resolved_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if combine_proc.returncode != 0:
            raise RuntimeError(
                f"coverage combine failed (rc={combine_proc.returncode}): {combine_proc.stderr}"
            )

        cov_map = parse_coverage_sqlite(cov_data, resolved_root, test_files=test_files)

    merged: dict[str, list[str]] = {}
    for src in sorted(set(cov_map) | set(static_map)):
        merged[src] = sorted(set(cov_map.get(src, ())) | set(static_map.get(src, ())))

    index_doc: dict[str, object] = {
        "schema_version": INDEX_SCHEMA_VERSION,
        "subprocess_tracing": True,
        "test_files": test_files,
        "coverage_map": cov_map,
        "static_map": static_map,
        "merged_map": merged,
    }
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(index_doc, indent=2) + "\n", encoding="utf-8")
    return index_doc


def _extract_str_list_map(raw: object) -> dict[str, list[str]]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, list[str]] = {}
    for key, val in raw.items():
        if isinstance(key, str) and isinstance(val, list):
            out[key] = [str(item) for item in val if isinstance(item, str)]
    return out


def _find_doc_referencing_tests(
    resolved_root: Path,
    all_tests: Sequence[str],
    rel_posix: str,
) -> set[str]:
    target_name = Path(rel_posix).name
    hits: set[str] = set()
    for test_rel in all_tests:
        content = (resolved_root / test_rel).read_text(encoding="utf-8", errors="ignore")
        if target_name in content:
            hits.add(test_rel)
    return hits


def select_tests_for_changes(
    root: Path,
    changed_files: Sequence[str],
    *,
    index_data: Mapping[str, object] | None = None,
    test_roots: Sequence[str] = ("tests",),
    strict_full: bool = False,
    strict_full_reason: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> SelectionPlan:
    resolved_root = root.resolve()
    env = os.environ if environ is None else environ
    all_tests = tuple(discover_test_files(resolved_root, test_roots))
    norm_changed = tuple(
        sorted(
            {
                _normalize_rel_posix(resolved_root, item)
                for item in changed_files
                if str(item).strip()
            }
        )
    )

    if strict_full:
        return SelectionPlan(
            selected_tests=all_tests,
            all_tests=all_tests,
            changed_files=norm_changed,
            fallback_full_suite=True,
            reason=strict_full_reason or "Full suite forced by --strict-full (Decision D6)",
            sources={},
        )
    for ci_var in ("CI", "GITHUB_ACTIONS", "AGYSTACK_STRICT_UNCACHED"):
        if _is_truthy(env.get(ci_var)):
            return SelectionPlan(
                selected_tests=all_tests,
                all_tests=all_tests,
                changed_files=norm_changed,
                fallback_full_suite=True,
                reason=f"Full suite forced because {ci_var}={env.get(ci_var)!r} (Decision D6)",
                sources={},
            )

    if not norm_changed:
        return SelectionPlan(
            selected_tests=all_tests,
            all_tests=all_tests,
            changed_files=norm_changed,
            fallback_full_suite=True,
            reason="No changed files supplied; failing closed to full suite",
            sources={},
        )

    for rel in norm_changed:
        if _is_full_suite_trigger(rel):
            return SelectionPlan(
                selected_tests=all_tests,
                all_tests=all_tests,
                changed_files=norm_changed,
                fallback_full_suite=True,
                reason=(
                    f"Shared config/infrastructure file changed ({rel}); "
                    "failing closed to full suite"
                ),
                sources={},
            )

    static_map = scan_static_dependency_map(resolved_root, test_files=all_tests)
    cov_map = (
        _extract_str_list_map(index_data.get("coverage_map")) if index_data is not None else {}
    )

    all_tests_set = set(all_tests)
    selected: set[str] = set()
    per_source: dict[str, list[str]] = {}

    for rel in norm_changed:
        if rel in all_tests_set:
            selected.add(rel)
            per_source[rel] = [rel]
            continue

        if rel.endswith(".md"):
            doc_hits = _find_doc_referencing_tests(resolved_root, all_tests, rel)
            if not doc_hits:
                return SelectionPlan(
                    selected_tests=all_tests,
                    all_tests=all_tests,
                    changed_files=norm_changed,
                    fallback_full_suite=True,
                    reason=f"Unmapped markdown file ({rel}); failing closed to full suite",
                    sources={},
                )
            selected.update(doc_hits)
            per_source[rel] = sorted(doc_hits)
            continue

        cov_hits = [t for t in cov_map.get(rel, ()) if t in all_tests_set]
        stat_hits = [t for t in static_map.get(rel, ()) if t in all_tests_set]
        hits = sorted(set(cov_hits) | set(stat_hits))
        if not hits:
            return SelectionPlan(
                selected_tests=all_tests,
                all_tests=all_tests,
                changed_files=norm_changed,
                fallback_full_suite=True,
                reason=f"Unmapped changed file ({rel}); failing closed to full suite",
                sources={},
            )
        selected.update(hits)
        per_source[rel] = hits

    return SelectionPlan(
        selected_tests=tuple(sorted(selected)),
        all_tests=all_tests,
        changed_files=norm_changed,
        fallback_full_suite=False,
        reason=(
            f"Inner-loop RTS selected {len(selected)}/{len(all_tests)} test file(s) "
            f"for {len(norm_changed)} changed file(s)"
        ),
        sources=per_source,
    )


def git_changed_files(root: Path, base_ref: str = "HEAD") -> list[str] | None:
    diff_proc = subprocess.run(
        ["git", "-C", str(root), "diff", "--name-only", base_ref],
        capture_output=True,
        text=True,
        check=False,
    )
    if diff_proc.returncode != 0:
        return None
    untracked_proc = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
        check=False,
    )
    if untracked_proc.returncode != 0:
        return None
    found = {
        line.strip()
        for line in (diff_proc.stdout.splitlines() + untracked_proc.stdout.splitlines())
        if line.strip()
    }
    return sorted(found)


def build_pytest_command(
    tests: Sequence[str],
    *,
    python_executable: str | None = None,
    parallel: bool = True,
) -> list[str]:
    py_exe = python_executable or sys.executable
    cmd = [py_exe, "-m", "pytest", "-q"]
    if parallel and len(tests) > 1 and importlib.util.find_spec("xdist") is not None:
        cmd.extend(["-n", "auto", "--dist", "loadfile"])
    cmd.extend(tests)
    return cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Subprocess-aware inner-loop Regression Test Selection (RTS)."
    )
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--index", type=Path, default=None)
    parser.add_argument("--coverage-sqlite", type=Path, default=None)
    parser.add_argument("--strict-full", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build-index", help="Build subprocess-aware coverage-context index.")
    p_build.add_argument("--output", type=Path, default=None)

    p_sel = sub.add_parser("select", help="Select inner-loop test files for changed paths.")
    p_sel.add_argument("--changed", nargs="*", default=[])
    p_sel.add_argument("--git-diff", default=None)
    p_sel.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run", help="Select and run inner-loop pytest.")
    p_run.add_argument("--changed", nargs="*", default=[])
    p_run.add_argument("--git-diff", default="HEAD")
    p_run.add_argument("--no-parallel", action="store_true")

    args = parser.parse_args(argv)
    root = args.root.resolve()
    index_path = args.index or (root / DEFAULT_INDEX_REL)
    if (
        args.index is not None
        and not index_path.is_absolute()
        and not os.path.lexists(index_path)
        and os.path.lexists(root / index_path)
    ):
        index_path = root / index_path

    if args.cmd == "build-index":
        out = args.output or index_path
        doc = build_subprocess_aware_coverage_index(root, output_path=out)
        test_files_val = doc.get("test_files")
        merged_val = doc.get("merged_map")
        t_count = len(test_files_val) if isinstance(test_files_val, list) else 0
        m_count = len(merged_val) if isinstance(merged_val, dict) else 0
        print(
            json.dumps(
                {"ok": True, "output": str(out), "test_files": t_count, "mapped_sources": m_count},
                indent=2,
            )
        )
        return 0

    index_data, index_corrupt, index_reason = load_rts_index_file(index_path)
    if args.index is not None and not os.path.lexists(index_path):
        index_corrupt = True
        index_reason = f"RTS index file missing ({index_path})"

    sqlite_map: dict[str, list[str]] = {}
    sqlite_corrupt = False
    sqlite_reason: str | None = None
    if args.coverage_sqlite is not None:
        cov_db_path = args.coverage_sqlite
        if not cov_db_path.is_absolute() and not os.path.lexists(cov_db_path):
            root_candidate = root / cov_db_path
            if os.path.lexists(root_candidate):
                cov_db_path = root_candidate
        sqlite_map, sqlite_corrupt, sqlite_reason = load_coverage_sqlite_safe(cov_db_path, root)

    changed = list(args.changed)
    strict_full = bool(args.strict_full)
    strict_reasons: list[str] = []
    if strict_full:
        strict_reasons.append("Full suite forced by --strict-full (Decision D6)")
    if index_corrupt:
        strict_full = True
        strict_reasons.append(index_reason or f"Corrupt or unreadable RTS index ({index_path})")
    if sqlite_corrupt:
        strict_full = True
        strict_reasons.append(
            sqlite_reason or f"Corrupt or unreadable coverage SQLite ({args.coverage_sqlite})"
        )
    if args.git_diff:
        git_files = git_changed_files(root, args.git_diff)
        if git_files is None:
            strict_full = True
            strict_reasons.append(
                f"git diff failed for {args.git_diff}; failing closed to full suite"
            )
        else:
            changed.extend(git_files)

    effective_index_data: dict[str, object] | None = None
    if index_data is not None or sqlite_map:
        merged_cov_map: dict[str, set[str]] = {}
        if index_data is not None:
            for src, mapped_tests in _extract_str_list_map(index_data.get("coverage_map")).items():
                merged_cov_map.setdefault(src, set()).update(mapped_tests)
        for src, mapped_tests in sqlite_map.items():
            merged_cov_map.setdefault(src, set()).update(mapped_tests)
        effective_index_data = dict(index_data) if index_data is not None else {}
        effective_index_data["coverage_map"] = {
            src: sorted(mapped) for src, mapped in sorted(merged_cov_map.items())
        }

    plan = select_tests_for_changes(
        root,
        changed,
        index_data=effective_index_data,
        strict_full=strict_full,
        strict_full_reason="; ".join(strict_reasons) if strict_reasons else None,
    )

    if args.cmd == "select":
        if args.json:
            print(json.dumps(plan.to_dict(), indent=2))
        else:
            print(plan.reason)
            for test_path in plan.selected_tests:
                print(test_path)
        return 0

    if args.cmd == "run":
        cmd = build_pytest_command(plan.selected_tests, parallel=not bool(args.no_parallel))
        print(f"[inner_loop_rts] {plan.reason}", flush=True)
        proc = subprocess.run(cmd, cwd=root, check=False)
        return proc.returncode

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
