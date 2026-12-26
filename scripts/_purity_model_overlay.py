#!/usr/bin/env python3

from __future__ import annotations

import ast
import contextlib
import importlib
import importlib.util
import itertools
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from _git_sync_common import display_path as _display_path
from _purity_git_objects import (
    CheckResult,
    CheckStatus,
    _GitBatchObjectReader,
    _read_target_bytes,
    _run_git,
    _use_object_reader,
)
from _purity_markdown_checks import _iter_layer2_markdown_docs
from tools.guardrails.git_index import StagedIndexSnapshot
from tools.guardrails.win_compat import (
    has_symlink_or_junction_component,
    is_link_or_junction,
)

_SETUP_RUNTIME_LOAD_SEQ = itertools.count(1)

_LAYER3_OVERLAY_LEAK_RE = re.compile(
    r"GEMINI\.md"
    r"|Rule 1 and Rule 3"
    r"|Preset 2 operator overlays"
    r'|respawn\b[^\n]*\bModel:\s*"inherit"'
)
_STALE_MODEL_FIELD_OMIT_RE = re.compile(
    r"omits the subagent\s+`?model`?\s+field"
)
_STALE_GEMINI4_PANEL_TRANS_RE = re.compile(
    r"translating Gemini 4 effort-suffixed entries to[^\n]*\binherit\b"
)
_MODEL_OVERLAY_PREFILTER_TOKENS: tuple[str, ...] = (
    "GEMINI.md",
    "Rule 1 and Rule 3",
    "Preset 2 operator overlays",
    "respawn",
    "omits the subagent",
    "translating Gemini 4 effort-suffixed entries to",
)
_PRESET_HEADER_RE = re.compile(r"^\*\*Preset (\d+)\b[^\n]*\*\*")
_NEXT_SECTION_OR_PRESET_RE = re.compile(r"^(?:\*\*Preset \d+\b|#{1,6}\s)")


def _extract_preset_block(skill_text: str, preset_num: int) -> str | None:
    target_num = str(preset_num)
    lines = skill_text.splitlines()
    for idx, line in enumerate(lines):
        match = _PRESET_HEADER_RE.match(line.strip())
        if not match or match.group(1) != target_num:
            continue
        in_fence = False
        collected: list[str] = []
        for inner in lines[idx + 1 :]:
            stripped = inner.strip()
            if not in_fence:
                if _NEXT_SECTION_OR_PRESET_RE.match(stripped):
                    return None
                if stripped.startswith("```"):
                    in_fence = True
                    continue
            else:
                if stripped.startswith("```"):
                    return "\n".join(collected) + ("\n" if collected else "")
                collected.append(inner)
        return None
    return None


def _validate_loaded_setup_runtime(module: Any, source_label: str) -> Any:
    missing_attrs = [
        attr
        for attr in ("parse_model_config", "MODEL_PRESETS", "KNOWN_MODEL_ROLES")
        if not hasattr(module, attr)
    ]
    if missing_attrs:
        raise RuntimeError(
            f"setup_runtime at {source_label} is missing required symbol(s): "
            f"{', '.join(missing_attrs)}"
        )
    return module


def _exec_fresh_setup_runtime(sr_path: Path, source_label: str) -> Any:
    mod_name = f"_purity_setup_runtime_{next(_SETUP_RUNTIME_LOAD_SEQ)}"
    importlib.invalidate_caches()
    spec = importlib.util.spec_from_file_location(mod_name, sr_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load setup_runtime from {source_label}")
    module = importlib.util.module_from_spec(spec)
    prev_dont_write_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise RuntimeError(
            f"Unable to load setup_runtime from {source_label}: {exc}"
        ) from exc
    finally:
        sys.dont_write_bytecode = prev_dont_write_bytecode
    return _validate_loaded_setup_runtime(module, source_label)


def _load_setup_runtime(
    repo_root: Path,
    target_ref: str | None = None,
    *,
    object_reader: _GitBatchObjectReader | None = None,
    staged_index: StagedIndexSnapshot | None = None,
) -> Any:
    sr_rel = "skills/setup-agystack/scripts/setup_runtime.py"
    if staged_index is not None or target_ref is not None:
        if staged_index is not None and staged_index.is_staged_symlink(sr_rel):
            raise RuntimeError(f"Symlinked {sr_rel} not allowed in staged index")
        sr_bytes = _read_target_bytes(
            repo_root,
            sr_rel,
            target_ref,
            object_reader=object_reader,
            staged_index=staged_index,
        )
        if sr_bytes is None:
            if staged_index is not None:
                raise RuntimeError(f"Missing {sr_rel} in staged index")
            raise RuntimeError(f"Missing {sr_rel} at --target-ref {target_ref!r}")
        source_label = f"staged:{sr_rel}" if staged_index is not None else f"{target_ref}:{sr_rel}"
        with tempfile.TemporaryDirectory(prefix="purity-setup-runtime-") as tmp_dir:
            tmp_root = Path(tmp_dir)
            sr_path = tmp_root / sr_rel
            sr_path.parent.mkdir(parents=True, exist_ok=True)
            sr_path.write_bytes(sr_bytes)
            for aux_rel in (
                "skills/cloud-swarm/scripts/worker/partner_engine.py",
                "skills/cloud-swarm/scripts/worker/execution.py",
            ):
                if staged_index is not None and staged_index.is_staged_symlink(aux_rel):
                    continue
                aux_bytes = _read_target_bytes(
                    repo_root,
                    aux_rel,
                    target_ref,
                    object_reader=object_reader,
                    staged_index=staged_index,
                )
                if aux_bytes is not None:
                    aux_path = tmp_root / aux_rel
                    aux_path.parent.mkdir(parents=True, exist_ok=True)
                    aux_path.write_bytes(aux_bytes)
            return _exec_fresh_setup_runtime(sr_path, source_label)

    candidate = repo_root / sr_rel
    if not candidate.is_file():
        raise RuntimeError(f"Missing {sr_rel} at {candidate}")
    resolved = candidate.resolve()
    return _exec_fresh_setup_runtime(resolved, str(resolved))


def _validate_models_block(
    setup_runtime_mod: Any,
    raw_bytes: bytes,
    *,
    label: str,
    preset_name: str,
    remediation: str,
) -> list[str]:
    violations: list[str] = []
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"{label}: invalid UTF-8 ({exc}); regenerate with: {remediation}"]

    seen_keys: set[str] = set()
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        role_key = stripped.split(":", 1)[0].strip()
        if role_key in seen_keys:
            violations.append(
                f"{label}:{lineno}: duplicate role {role_key!r}; regenerate with: {remediation}"
            )
        seen_keys.add(role_key)

    with tempfile.TemporaryDirectory(prefix="purity-models-") as tmp_dir:
        cfg_path = Path(tmp_dir) / "agystack-models.md"
        cfg_path.write_bytes(raw_bytes)
        parsed = setup_runtime_mod.parse_model_config(config_path=str(cfg_path))
    if not parsed.get("ok") or parsed.get("invalid_entries"):
        detail = (
            parsed.get("error")
            or "; ".join(parsed.get("invalid_entries") or [])
            or "invalid config"
        )
        violations.append(f"{label}: {detail} (regenerate with: {remediation})")
        return violations

    expected_preset = setup_runtime_mod.MODEL_PRESETS.get(preset_name)
    if expected_preset is None:
        violations.append(
            f"{label}: setup_runtime.MODEL_PRESETS missing preset {preset_name!r}"
        )
        return violations
    roles = parsed.get("roles", {})
    for role in setup_runtime_mod.KNOWN_MODEL_ROLES:
        expected = expected_preset[role]
        actual = roles.get(role)
        if actual != expected:
            violations.append(
                f"{label}: role {role!r} is {actual!r}, expected {expected!r} "
                f"(regenerate with: {remediation})"
            )

    unexpected = sorted(seen_keys - set(setup_runtime_mod.KNOWN_MODEL_ROLES))
    if unexpected:
        violations.append(
            f"{label}: unexpected non-canonical role key(s) {unexpected!r} "
            f"(regenerate with: {remediation})"
        )
    return violations


_TOOLS_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_TOOLS_ALLOWED_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {"example.com", "example.test", "example.org", "users.noreply.github.com", "antigravity.google"}
)
_TOOLS_LOCAL_USER_PATH_RE = re.compile(
    r"(?:/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+|[A-Za-z]:[/\\]Users[/\\][A-Za-z0-9._-]+)"
)


def _scan_text_file(rel: str, raw_bytes: bytes) -> list[str]:
    violations: list[str] = []
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return violations
    display_rel = _display_path(rel)
    area = ".github/workflows/" if rel.startswith(".github/workflows/") else "tools/"
    for lineno, line in enumerate(text.splitlines(), 1):
        for match in _TOOLS_EMAIL_RE.finditer(line):
            domain = match.group(1).lower()
            if domain not in _TOOLS_ALLOWED_EMAIL_DOMAINS:
                violations.append(
                    f"{display_rel}:{lineno}: personal/non-synthetic email domain {domain!r} in {area}"
                )
        path_match = _TOOLS_LOCAL_USER_PATH_RE.search(line)
        if path_match:
            violations.append(
                f"{display_rel}:{lineno}: machine-local user path {path_match.group(0)!r} in {area}"
            )
    return violations


def _scan_tools_public_safety(
    repo_root: Path,
    target_ref: str | None,
    *,
    object_reader: _GitBatchObjectReader | None = None,
    staged_index: StagedIndexSnapshot | None = None,
) -> list[str]:
    violations: list[str] = []
    files: list[tuple[str, bytes]] = []
    allowed_suffixes = (".py", ".sh", ".md", ".json", ".pem", ".yml", ".yaml", ".txt")
    scan_roots = ("tools", ".github/workflows")

    if staged_index is not None:
        rel_paths = [
            p
            for p in staged_index.iter_paths(
                prefixes=scan_roots,
                suffixes=allowed_suffixes,
                changed_only=True,
            )
            if "__pycache__" not in p.split("/")
        ]
        for rel in rel_paths:
            if staged_index.is_staged_symlink(rel):
                violations.append(
                    f"{_display_path(rel)}: symlinked file not allowed in tools/ or .github/workflows/"
                )
                continue
            blob = staged_index.read_blob(rel)
            if blob is not None:
                files.append((rel, blob))
    elif target_ref is None:
        for scan_rel in scan_roots:
            scan_dir = repo_root / scan_rel
            if (
                has_symlink_or_junction_component(repo_root, scan_rel)
                or not scan_dir.is_dir()
                or is_link_or_junction(scan_dir)
            ):
                continue
            for dirpath, dirnames, filenames in os.walk(scan_dir, followlinks=False):
                cur = Path(dirpath)
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if d not in {"__pycache__", ".pytest_cache", "node_modules"}
                    and not is_link_or_junction(cur / d)
                )
                for fname in sorted(filenames):
                    if not fname.endswith(allowed_suffixes):
                        continue
                    fp = cur / fname
                    if is_link_or_junction(fp) or not fp.is_file():
                        continue
                    rel = fp.relative_to(repo_root).as_posix()
                    files.append((rel, fp.read_bytes()))
    else:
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
                *scan_roots,
            ],
            check=False,
        )
        if proc.returncode != 0:
            return violations
        rel_paths = [
            p
            for p in sorted(proc.stdout.split("\x00"))
            if p and p.endswith(allowed_suffixes) and "__pycache__" not in p.split("/")
        ]
        with _use_object_reader(repo_root, object_reader) as active_reader:
            for rel in rel_paths:
                blob = active_reader.read_blob(target_ref, rel)
                if blob is not None:
                    files.append((rel, blob))

    for rel, raw_bytes in files:
        violations.extend(_scan_text_file(rel, raw_bytes))
    return violations


_AGY_PATH_SCAN_ROOTS: tuple[str, ...] = (
    "tools",
    "scripts",
    "skills/agystack",
    "skills/setup-agystack",
    "skills/cloud-swarm",
    "skills/poteto-mode/scripts/hooks",
)
_BOOTSTRAP_SCAN_ROOTS: tuple[str, ...] = (
    "scripts",
    "tools",
    "skills/setup-agystack/scripts",
    "skills/cloud-swarm/scripts",
    ".agents/skills/verify-agystack/scripts",
)
_HTTP_SAFE_SCAN_ROOTS: tuple[str, ...] = (
    "tools",
    "scripts",
    "skills/cloud-swarm/scripts",
)


def _collect_py_files(
    repo_root: Path,
    scan_roots: tuple[str, ...],
    target_ref: str | None,
    *,
    object_reader: _GitBatchObjectReader | None = None,
) -> list[tuple[str, bytes]]:
    files: list[tuple[str, bytes]] = []
    if target_ref is None:
        for scan_rel in scan_roots:
            scan_dir = repo_root / scan_rel
            if (
                has_symlink_or_junction_component(repo_root, scan_rel)
                or not scan_dir.is_dir()
                or is_link_or_junction(scan_dir)
            ):
                continue
            for dirpath, dirnames, filenames in os.walk(scan_dir, followlinks=False):
                cur = Path(dirpath)
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if d not in {"__pycache__", ".pytest_cache", "node_modules", ".venv", "venv"}
                    and not is_link_or_junction(cur / d)
                )
                for fname in sorted(filenames):
                    if not fname.endswith(".py"):
                        continue
                    fp = cur / fname
                    if is_link_or_junction(fp) or not fp.is_file():
                        continue
                    files.append((fp.relative_to(repo_root).as_posix(), fp.read_bytes()))
        return files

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
            *scan_roots,
        ],
        check=False,
    )
    if proc.returncode != 0:
        return files
    rel_paths = [
        p
        for p in sorted(proc.stdout.split("\x00"))
        if p and p.endswith(".py") and "__pycache__" not in p.split("/")
    ]
    with _use_object_reader(repo_root, object_reader) as active_reader:
        for rel in rel_paths:
            blob = active_reader.read_blob(target_ref, rel)
            if blob is not None:
                files.append((rel, blob))
    return files


def _check_antigravity_paths_source(rel: str, text: str) -> list[str]:
    if rel.endswith("tools/guardrails/antigravity_paths.py"):
        return []
    if ".gemini/antigravity" not in text:
        return []
    if "antigravity_paths" in text:
        return []
    if "jetski" in text and "antigravity-ide" in text:
        return []
    return [
        f"{_display_path(rel)}: references '.gemini/antigravity' without importing "
        "tools.guardrails.antigravity_paths or also handling 'antigravity-ide' and 'jetski'"
    ]


def _check_hardcoded_sibling_modules_source(rel: str, text: str) -> list[str]:
    if "_SIBLING_MODULES" not in text:
        return []
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError:
        return []
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = node.targets
            val = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
            val = node.value
        else:
            continue
        if not isinstance(val, (ast.Tuple, ast.List)):
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id == "_SIBLING_MODULES":
                hits.append(
                    f"{_display_path(rel)}:{node.lineno}: hardcoded _SIBLING_MODULES tuple; "
                    "use tools.guardrails.module_bootstrap.evict_foreign_siblings(Path(__file__), repo_root=...)"
                )
    return hits


def _check_raw_urlopen_source(rel: str, text: str) -> list[str]:
    if rel.endswith("tools/guardrails/http_safe.py"):
        return []
    if "urlopen" not in text:
        return []
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError:
        return []
    urllib_req_aliases: set[str] = set()
    urllib_aliases: set[str] = set()
    urlopen_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "urllib.request":
                    if alias.asname:
                        urllib_req_aliases.add(alias.asname)
                    else:
                        urllib_aliases.add("urllib")
                elif alias.name == "urllib":
                    urllib_aliases.add(alias.asname or "urllib")
        elif isinstance(node, ast.ImportFrom) and node.module == "urllib":
            for alias in node.names:
                if alias.name == "request":
                    urllib_req_aliases.add(alias.asname or "request")
        elif isinstance(node, ast.ImportFrom) and node.module == "urllib.request":
            for alias in node.names:
                if alias.name == "urlopen":
                    urlopen_aliases.add(alias.asname or "urlopen")
    hits: list[str] = []
    for node in ast.walk(tree):
        is_raw = False
        if isinstance(node, ast.Attribute) and node.attr == "urlopen":
            val = node.value
            if isinstance(val, ast.Name) and val.id in urllib_req_aliases:
                is_raw = True
            elif (
                isinstance(val, ast.Attribute)
                and val.attr == "request"
                and isinstance(val.value, ast.Name)
                and val.value.id in urllib_aliases
            ):
                is_raw = True
        elif isinstance(node, ast.Name) and node.id in urlopen_aliases:
            is_raw = True
        if is_raw:
            hits.append(
                f"{_display_path(rel)}:{getattr(node, 'lineno', 1)}: raw urllib.request.urlopen "
                "forbidden; use tools.guardrails.http_safe.urlopen_no_redirect"
            )
    return hits


def _scan_structural_python_guards(
    repo_root: Path,
    target_ref: str | None,
    *,
    object_reader: _GitBatchObjectReader | None = None,
    staged_index: StagedIndexSnapshot | None = None,
) -> list[str]:
    violations: list[str] = []
    all_roots = tuple(dict.fromkeys((*_AGY_PATH_SCAN_ROOTS, *_BOOTSTRAP_SCAN_ROOTS, *_HTTP_SAFE_SCAN_ROOTS)))
    agy_set = tuple(p.rstrip("/") + "/" for p in _AGY_PATH_SCAN_ROOTS)
    boot_set = tuple(p.rstrip("/") + "/" for p in _BOOTSTRAP_SCAN_ROOTS)
    http_set = tuple(p.rstrip("/") + "/" for p in _HTTP_SAFE_SCAN_ROOTS)

    if staged_index is not None:
        excluded = {"__pycache__", ".pytest_cache", "node_modules", ".venv", "venv"}
        rel_paths = [
            p
            for p in staged_index.iter_paths(
                prefixes=all_roots,
                suffixes=(".py",),
                changed_only=True,
            )
            if not any(part in excluded for part in p.split("/")[:-1])
        ]
        py_files: list[tuple[str, bytes]] = []
        for rel in rel_paths:
            if staged_index.is_staged_symlink(rel):
                violations.append(
                    f"{_display_path(rel)}: symlinked Python file not allowed in structural guard roots"
                )
                continue
            blob = staged_index.read_blob(rel)
            if blob is not None:
                py_files.append((rel, blob))
    else:
        py_files = _collect_py_files(
            repo_root, all_roots, target_ref, object_reader=object_reader
        )

    for rel, raw_bytes in py_files:
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if rel.startswith(agy_set):
            violations.extend(_check_antigravity_paths_source(rel, text))
        if rel.startswith(boot_set):
            violations.extend(_check_hardcoded_sibling_modules_source(rel, text))
        if rel.startswith(http_set):
            violations.extend(_check_raw_urlopen_source(rel, text))
    return violations


def check_model_and_overlay_purity(
    *,
    repo_root: Path,
    target_ref: str | None = None,
    object_reader: _GitBatchObjectReader | None = None,
    staged_index: StagedIndexSnapshot | None = None,
) -> CheckResult:
    if staged_index is not None and target_ref is not None:
        msg = "--staged cannot be combined with --target-ref"
        return CheckResult(
            name="model_and_overlay_purity",
            status=CheckStatus.FAIL,
            summary=msg,
            violations=[msg],
        )

    if target_ref is not None:
        probe = _run_git(
            repo_root,
            ["rev-parse", "--verify", f"{target_ref}^{{commit}}"],
            check=False,
        )
        if probe.returncode != 0:
            detail = _display_path(
                probe.stderr.strip() or probe.stdout.strip() or f"exit {probe.returncode}"
            )
            msg = f"Invalid --target-ref {_display_path(target_ref)!r}: {detail}"
            return CheckResult(
                name="model_and_overlay_purity",
                status=CheckStatus.FAIL,
                summary=msg,
                violations=[msg],
            )

    reader_ctx: contextlib.AbstractContextManager[_GitBatchObjectReader | None] = (
        _use_object_reader(repo_root, object_reader)
        if target_ref is not None and staged_index is None
        else contextlib.nullcontext(None)
    )
    with reader_ctx as active_reader:
        try:
            setup_runtime_mod = _load_setup_runtime(
                repo_root,
                target_ref=target_ref,
                object_reader=active_reader,
                staged_index=staged_index,
            )
            docs = _iter_layer2_markdown_docs(
                repo_root,
                target_ref,
                object_reader=active_reader,
                staged_index=staged_index,
            )
        except RuntimeError as exc:
            return CheckResult(
                name="model_and_overlay_purity",
                status=CheckStatus.FAIL,
                summary=str(exc),
                violations=[str(exc)],
            )

        models_symlink = staged_index is not None and staged_index.is_staged_symlink("agystack-models.md")
        skill_symlink = staged_index is not None and staged_index.is_staged_symlink(
            "skills/setup-agystack/SKILL.md"
        )
        models_bytes = (
            None
            if models_symlink
            else _read_target_bytes(
                repo_root,
                "agystack-models.md",
                target_ref,
                object_reader=active_reader,
                staged_index=staged_index,
            )
        )
        setup_skill_bytes = (
            None
            if skill_symlink
            else _read_target_bytes(
                repo_root,
                "skills/setup-agystack/SKILL.md",
                target_ref,
                object_reader=active_reader,
                staged_index=staged_index,
            )
        )

    violations: list[str] = []

    universal_cmd = "python3 skills/setup-agystack/scripts/setup_runtime.py --preset universal"
    cascaded_cmd = "python3 skills/setup-agystack/scripts/setup_runtime.py --preset cascaded"

    if models_symlink:
        violations.append("Symlinked agystack-models.md not allowed in staged index")
    elif models_bytes is None:
        violations.append(
            f"Missing agystack-models.md; regenerate with: {universal_cmd}"
        )
    else:
        violations.extend(
            _validate_models_block(
                setup_runtime_mod,
                models_bytes,
                label="agystack-models.md",
                preset_name="universal",
                remediation=universal_cmd,
            )
        )

    if skill_symlink:
        violations.append("Symlinked skills/setup-agystack/SKILL.md not allowed in staged index")
    elif setup_skill_bytes is None:
        violations.append("Missing skills/setup-agystack/SKILL.md")
    else:
        try:
            setup_skill_text = setup_skill_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            violations.append(f"skills/setup-agystack/SKILL.md: invalid UTF-8 ({exc})")
        else:
            for preset_num, preset_name, cmd in (
                (1, "universal", universal_cmd),
                (2, "cascaded", cascaded_cmd),
            ):
                block = _extract_preset_block(setup_skill_text, preset_num)
                if block is None:
                    violations.append(
                        f"skills/setup-agystack/SKILL.md: missing Preset {preset_num} "
                        f"fenced code block (sync with: {cmd})"
                    )
                else:
                    violations.extend(
                        _validate_models_block(
                            setup_runtime_mod,
                            block.encode("utf-8"),
                            label=f"skills/setup-agystack/SKILL.md (Preset {preset_num})",
                            preset_name=preset_name,
                            remediation=cmd,
                        )
                    )

    for rel_posix, content in docs:
        if not any(tok in content for tok in _MODEL_OVERLAY_PREFILTER_TOKENS):
            continue
        display_rel = _display_path(rel_posix)
        for lineno, line in enumerate(content.splitlines(), 1):
            if not any(tok in line for tok in _MODEL_OVERLAY_PREFILTER_TOKENS):
                continue
            leak_match = _LAYER3_OVERLAY_LEAK_RE.search(line)
            if leak_match:
                violations.append(
                    f"{display_rel}:{lineno}: personal Layer-3 overlay leakage ({leak_match.group(0)!r}); "
                    "keep personal operator overlays in Layer-3 ~/.gemini/skills/<handle>-mode/SKILL.md "
                    "or agystack-models.md and use N-1 / partial-result dropout rules in Layer 2"
                )
            omit_match = _STALE_MODEL_FIELD_OMIT_RE.search(line)
            if omit_match:
                violations.append(
                    f"{display_rel}:{lineno}: stale model-field omission claim ({omit_match.group(0)!r}); "
                    'document Model: "inherit" via setup_runtime.normalize_model_for_surface'
                )
            panel_match = _STALE_GEMINI4_PANEL_TRANS_RE.search(line)
            if panel_match:
                violations.append(
                    f"{display_rel}:{lineno}: stale Gemini-4 panel translation claim ({panel_match.group(0)!r}); "
                    'delegate to setup_runtime.py --resolve-models (["pro", "pro", "flash"])'
                )

    violations.extend(
        _scan_tools_public_safety(
            repo_root,
            target_ref,
            object_reader=object_reader,
            staged_index=staged_index,
        )
    )
    violations.extend(
        _scan_structural_python_guards(
            repo_root,
            target_ref,
            object_reader=object_reader,
            staged_index=staged_index,
        )
    )

    if violations:
        return CheckResult(
            name="model_and_overlay_purity",
            status=CheckStatus.FAIL,
            summary=f"{len(violations)} model and overlay purity violation(s)",
            violations=violations,
        )

    return CheckResult(
        name="model_and_overlay_purity",
        status=CheckStatus.PASS,
        summary=(
            f"Verified agystack-models.md, setup-agystack presets, and {len(docs)} "
            "Layer-2 markdown files for overlay leaks and stale model claims"
        ),
    )
