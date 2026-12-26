#!/usr/bin/env python3
"""Dynamic sibling and tools.guardrails module eviction helper for CLI entrypoints."""

from __future__ import annotations

import sys
from pathlib import Path


def _is_under_dir(raw_path: object, directory: Path, *, exact_parent: bool) -> bool:
    if not isinstance(raw_path, str) or not raw_path:
        return False
    try:
        resolved = Path(raw_path).resolve()
        return resolved.parent == directory if exact_parent else resolved.is_relative_to(directory)
    except (OSError, ValueError):
        return False


def _evict_foreign_tools_packages(root: Path) -> None:
    target_names = [
        name
        for name in list(sys.modules)
        if name == "tools" or name == "tools.guardrails" or name.startswith("tools.guardrails.")
    ]
    foreign_found = False
    for name in target_names:
        loaded = sys.modules.get(name)
        if loaded is None:
            continue
        mod_file = getattr(loaded, "__file__", None)
        if isinstance(mod_file, str) and mod_file:
            if not _is_under_dir(mod_file, root, exact_parent=False):
                foreign_found = True
                break
            continue
        mod_paths = getattr(loaded, "__path__", None)
        if mod_paths is not None:
            path_items = list(mod_paths)
            if not path_items or not all(
                _is_under_dir(item, root, exact_parent=False) for item in path_items
            ):
                foreign_found = True
                break
        elif name.startswith("tools.guardrails."):
            foreign_found = True
            break

    if foreign_found:
        for name in target_names:
            sys.modules.pop(name, None)


def evict_foreign_siblings(entry_file: Path, *, repo_root: Path | None = None) -> None:
    resolved_entry = entry_file.resolve()
    entry_dir = resolved_entry.parent
    entry_stem = resolved_entry.stem
    sibling_stems = sorted(
        path.stem
        for path in entry_dir.glob("*.py")
        if path.stem != entry_stem and path.stem != "__init__"
    )
    for mod_name in sibling_stems:
        loaded = sys.modules.get(mod_name)
        if loaded is None:
            continue
        loaded_file = getattr(loaded, "__file__", None)
        if not _is_under_dir(loaded_file, entry_dir, exact_parent=True):
            sys.modules.pop(mod_name, None)

    entry_dir_str = str(entry_dir)
    if entry_dir_str in sys.path:
        sys.path.remove(entry_dir_str)
    sys.path.insert(0, entry_dir_str)

    if repo_root is not None:
        resolved_root = repo_root.resolve()
        repo_root_str = str(resolved_root)
        if repo_root_str in sys.path:
            sys.path.remove(repo_root_str)
        sys.path.insert(1, repo_root_str)
        _evict_foreign_tools_packages(resolved_root)
