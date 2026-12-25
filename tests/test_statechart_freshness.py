from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Protocol, TypeAlias

import pytest

JsonScalar: TypeAlias = str | int | float | bool | None
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.guardrails.win_compat import is_link_or_junction  # noqa: E402

CHECK_STATECHARTS = REPO_ROOT / "formal" / "lib" / "check_statecharts.py"
TLA_TRACE = REPO_ROOT / "formal" / "lib" / "tla_trace.py"
TLC_SH = REPO_ROOT / "formal" / "lib" / "tlc.sh"
TRACEABILITY_PATH = REPO_ROOT / "formal" / "traceability.json"


class CheckOrWriteFn(Protocol):
    def __call__(self, root: Path, *, write: bool = False) -> tuple[bool, list[str]]: ...


class ParseCfgFn(Protocol):
    def __call__(self, cfg_text: str) -> tuple[list[str], list[str]]: ...


class ParsedCfgProtocol(Protocol):
    spec: str | None
    init: str | None
    next_pred: str | None
    check_deadlock: str | None
    view: str | None
    symmetry: str | None
    type_expr: str | None
    type_constraint: str | None
    postcondition: str | None
    alias: str | None
    constraints: list[str]
    action_constraints: list[str]
    constants: dict[str, tuple[str, tuple[str, ...]]]
    malformed_sections: list[str]


class ParseTlaCfgFn(Protocol):
    def __call__(self, cfg_text: str) -> ParsedCfgProtocol: ...


class ResolvePathFn(Protocol):
    def __call__(self) -> Path: ...


class ResolveCliFn(Protocol):
    def __call__(self, root: Path) -> Path: ...


class BuildCmdFn(Protocol):
    def __call__(self, cli_path: Path, args: list[str]) -> list[str]: ...


class MainFn(Protocol):
    def __call__(self, argv: list[str] | None = None) -> int: ...


class ValidateTraceFn(Protocol):
    def __call__(
        self,
        *,
        model_dir: Path,
        module_name: str,
        constants: dict[str, str | int | bool],
        steps: list[dict[str, str]],
    ) -> tuple[bool, str]: ...


def _load_statecharts_module() -> tuple[
    object,
    CheckOrWriteFn,
    ParseCfgFn,
    ParseTlaCfgFn,
    ResolvePathFn,
    ResolveCliFn,
    BuildCmdFn,
    MainFn,
]:
    spec = importlib.util.spec_from_file_location("formal_check_statecharts_mod", CHECK_STATECHARTS)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    check_fn: CheckOrWriteFn = module.check_or_write_statecharts
    parse_fn: ParseCfgFn = module.parse_tla_cfg_properties
    parse_full_fn: ParseTlaCfgFn = module.parse_tla_cfg
    resolve_jar_fn: ResolvePathFn = module.resolve_tla_jar
    resolve_cli_fn: ResolveCliFn = module.resolve_statechart_cli
    build_cmd_fn: BuildCmdFn = module._build_statechart_cmd
    main_fn: MainFn = module.main
    return (
        module,
        check_fn,
        parse_fn,
        parse_full_fn,
        resolve_jar_fn,
        resolve_cli_fn,
        build_cmd_fn,
        main_fn,
    )


def _load_tla_trace_module() -> tuple[object, ValidateTraceFn]:
    spec = importlib.util.spec_from_file_location("formal_tla_trace_mod", TLA_TRACE)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    validate_fn: ValidateTraceFn = module.validate_tla_trace
    return module, validate_fn


(
    STATECHARTS_MOD,
    CHECK_OR_WRITE,
    PARSE_CFG,
    PARSE_FULL_CFG,
    RESOLVE_TLA_JAR,
    RESOLVE_STATECHART_CLI,
    BUILD_STATECHART_CMD,
    STATECHARTS_MAIN,
) = _load_statecharts_module()

TLA_TRACE_MOD, VALIDATE_TLA_TRACE = _load_tla_trace_module()


def _verified_jar() -> str:
    proc = subprocess.run(
        ["sh", str(TLC_SH), "--print-jar"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _write_fake_jar(path: Path, payload: bytes = b"fake-tla-jar") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return hashlib.sha256(payload).hexdigest()


def _write_stub_statechart_cli(
    cli_path: Path,
    *,
    emit_chart: bool = True,
    emit_report: bool = True,
    exit_code: int = 0,
    state_count: int = 4,
    force_posix_file: bool = False,
) -> Path:
    cli_path.parent.mkdir(parents=True, exist_ok=True)
    script = f"""#!/usr/bin/env python3
import pathlib
import sys

args = sys.argv[1:]
spec = args[0]
out_dir = None
i = 1
while i < len(args):
    if args[i] == "--out" and i + 1 < len(args):
        out_dir = pathlib.Path(args[i + 1])
        i += 2
    elif args[i] in {{"--config", "--view"}} and i + 1 < len(args):
        i += 2
    else:
        i += 1
assert out_dir is not None
out_dir.mkdir(parents=True, exist_ok=True)
if {emit_chart!r}:
    (out_dir / "chart.mmd").write_text(
        "stateDiagram-v2\\n  s0: Start\\n  [*] --> s0\\n",
        encoding="utf-8",
    )
if {emit_report!r}:
    (out_dir / "report.md").write_text(
        f"# {{pathlib.Path(spec).stem}}\\n\\n"
        f"TLC reached {state_count} states and 4 steps. "
        f"The chart draws 1 states and 0 arrows.\\n\\n"
        f"## Rules that hold\\nSafe\\n",
        encoding="utf-8",
    )
raise SystemExit({exit_code})
"""
    if os.name == "nt" and not force_posix_file:
        py_path = cli_path.with_suffix(".py")
        py_path.write_text(script, encoding="utf-8")
        cmd_path = cli_path.with_suffix(".cmd")
        cmd_path.write_text(
            f'@echo off\r\n"{sys.executable}" -s "{py_path}" %*\r\n',
            encoding="utf-8",
        )
        return cmd_path

    cli_path.write_text(script, encoding="utf-8")
    if os.name != "nt":
        cli_path.chmod(0o700)
    return cli_path


def _make_statechart_fixture(
    root: Path,
    *,
    max_x: int = 2,
    slug: str = "toy",
    include_live: bool = False,
) -> Path:
    model_dir = root / "formal" / slug
    model_dir.mkdir(parents=True, exist_ok=True)
    live_tla = "Live == <>(x = MaxX)\n" if include_live else ""
    live_cfg = "PROPERTIES\n  Live\n" if include_live else ""
    liveness_props = ["Live"] if include_live else []
    (model_dir / "Toy.tla").write_text(
        "---- MODULE Toy ----\n"
        "EXTENDS Integers\n"
        "CONSTANT MaxX\n"
        "VARIABLE x\n"
        "Init == x = 0\n"
        "Step == x < MaxX /\\ x' = x + 1\n"
        "Done == x = MaxX /\\ UNCHANGED x\n"
        "Next == Step \\/ Done\n"
        "Spec == Init /\\ [][Next]_x\n"
        "Safe == x \\in 0..MaxX\n"
        f"{live_tla}"
        "====\n",
        encoding="utf-8",
    )
    (model_dir / "Toy.cfg").write_text(
        f"SPECIFICATION Spec\nCONSTANTS\n  MaxX = {max_x}\nINVARIANTS\n  Safe\n{live_cfg}",
        encoding="utf-8",
    )
    (model_dir / "view.mjs").write_text(
        'export const title = "Toy";\n'
        "export const state = (v) => `step ${v.x}`;\n"
        'export const step = (a) => (a === "Step" ? "advance" : "stay");\n',
        encoding="utf-8",
    )
    (root / "formal" / "traceability.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "models": {
                    slug: {
                        "spec": f"formal/{slug}/Toy.tla",
                        "base_cfgs": [f"formal/{slug}/Toy.cfg"],
                        "safety_invariants": ["Safe"],
                        "liveness_properties": liveness_props,
                    }
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return model_dir


def _run_gate(root: Path, *args: str, jar: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["TLA2TOOLS"] = jar
    return subprocess.run(
        [sys.executable, "-s", str(CHECK_STATECHARTS), "--root", str(root), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _run_cli_subprocess(
    root: Path,
    *args: str,
    env_overrides: dict[str, str | None],
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    for key in ("TLA2TOOLS", "TLA2TOOLS_JAR", "STATECHART_BIN", "XDG_CACHE_HOME"):
        env.pop(key, None)
    for key, val in env_overrides.items():
        if val is None:
            env.pop(key, None)
        else:
            env[key] = val
    return subprocess.run(
        [sys.executable, "-s", str(CHECK_STATECHARTS), "--root", str(root), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_parse_tla_cfg_properties_handles_comments_sections_and_duplicates() -> None:
    cfg = """
(* Block comment
   INVARIANT ShouldIgnore
   (* nested comment *)
*)
SPECIFICATION FairSpec
CONSTANTS
  Msg = "(* not a block comment *)"
  MaxFaults = 1 \\* inline comment (* unmatched opener inside line comment
  Mod <- [M] ModImpl
  Nodes = {"n1", "n2"}
INVARIANTS(*adjacent*)
  TypeOK
  SafeA SafeB
  SafeA PROPERTY LiveOne
CHECK_DEADLOCK FALSE
TYPE TypeSpec
TYPE_CONSTRAINT TypeOkConstraint
PROPERTIES
  LiveTwo \\* trailing comment
VIEW ViewExpr
SYMMETRY SymSet
CONSTRAINTS
  StateBound
ACTION_CONSTRAINTS
  ActionBound
POSTCONDITION PostCheck
ALIAS AliasExpr
"""
    invs, props = PARSE_CFG(cfg)
    assert invs == ["TypeOK", "SafeA", "SafeB"]
    assert props == ["LiveOne", "LiveTwo"]

    parsed = PARSE_FULL_CFG(cfg)
    assert parsed.spec == "FairSpec"
    assert parsed.check_deadlock == "FALSE"
    assert parsed.type_expr == "TypeSpec"
    assert parsed.type_constraint == "TypeOkConstraint"
    assert parsed.view == "ViewExpr"
    assert parsed.symmetry == "SymSet"
    assert parsed.postcondition == "PostCheck"
    assert parsed.alias == "AliasExpr"
    assert parsed.constraints == ["StateBound"]
    assert parsed.action_constraints == ["ActionBound"]
    assert parsed.constants["Msg"] == ("=", ('"(* not a block comment *)"',))
    assert parsed.constants["MaxFaults"] == ("=", ("1",))
    assert parsed.constants["Mod"] == ("<-", ("[", "M", "]", "ModImpl"))
    assert parsed.constants["Nodes"] == ("=", ("{", '"n1"', ",", '"n2"', "}"))
    assert parsed.malformed_sections == []

    with pytest.raises(STATECHARTS_MOD.StatechartCheckError, match="UTF-8 BOM"):
        PARSE_FULL_CFG("\ufeffSPECIFICATION Spec\n")

    with pytest.raises(STATECHARTS_MOD.StatechartCheckError, match="Unterminated string"):
        PARSE_FULL_CFG('SPECIFICATION Spec\nCONSTANTS\n  Msg = "unterminated\n')

    with pytest.raises(STATECHARTS_MOD.StatechartCheckError, match="Unsupported character"):
        PARSE_FULL_CFG("SPECIFICATION Spec\nCONSTANTS\n  MaxX = ²\n")


def test_statechart_freshness_write_check_drift_and_missing(tmp_path: Path) -> None:
    jar = _verified_jar()
    tree = tmp_path / "repo"
    model_dir = _make_statechart_fixture(tree)
    statechart_md = model_dir / "statechart.md"

    res_missing = _run_gate(tree, "--check", jar=jar)
    assert res_missing.returncode == 1
    assert "missing formal/toy/statechart.md" in res_missing.stderr
    assert sys.executable in res_missing.stderr

    res_write = _run_gate(tree, "--write", jar=jar)
    assert res_write.returncode == 0, res_write.stdout + res_write.stderr
    assert statechart_md.is_file()
    if os.name != "nt":
        umask = os.umask(0o022)
        os.umask(umask)
        assert stat.S_IMODE(statechart_md.stat().st_mode) == (0o666 & ~umask)
    content = statechart_md.read_text(encoding="utf-8")
    assert "# Verified TLC Model: `toy`" in content
    assert "--out <out-dir>" in content
    assert "```mermaid" in content
    assert "## Rules that hold" in content

    res_ok = _run_gate(tree, jar=jar)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr

    statechart_md.write_text(content + "drift\n", encoding="utf-8")
    res_drift = _run_gate(tree, "--check", jar=jar)
    assert res_drift.returncode == 1
    assert "drifted" in res_drift.stderr
    assert sys.executable in res_drift.stderr
    assert "+drift" in res_drift.stderr or "-drift" in res_drift.stderr

    (model_dir / "view.mjs").unlink()
    res_no_view = _run_gate(tree, "--check", jar=jar)
    assert res_no_view.returncode == 1
    assert "view.mjs" in res_no_view.stderr


def test_statechart_freshness_rejects_oversized_chart_over_500_states(tmp_path: Path) -> None:
    jar = _verified_jar()
    tree = tmp_path / "oversized"
    model_dir = _make_statechart_fixture(tree, max_x=505)
    res = _run_gate(tree, "--write", jar=jar)
    assert res.returncode == 1
    assert "chart.mmd" in res.stderr
    assert not (model_dir / "statechart.md").exists()


def test_statechart_chart_cfg_rule_parity_and_base_cfg_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "parity"
    model_dir = _make_statechart_fixture(tree, max_x=3, include_live=True)
    jar_path = tmp_path / "tla2tools-1.7.4.jar"
    fake_sha = _write_fake_jar(jar_path)
    cli_path = _write_stub_statechart_cli(tmp_path / "bin" / "statechart")

    monkeypatch.setattr(STATECHARTS_MOD, "EXPECTED_TLA_SHA256", fake_sha)
    monkeypatch.setenv("TLA2TOOLS", str(jar_path))
    monkeypatch.setenv("STATECHART_BIN", str(cli_path))
    monkeypatch.delenv("TLA2TOOLS_JAR", raising=False)

    (model_dir / "Toy.cfg").write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  AllowFlag = TRUE\n  MaxFaults = 1\n  MaxX = 2\n"
        "CONSTRAINTS\n  BoundA\n  BoundB\n"
        "INVARIANTS\n  Safe\nPROPERTIES\n  Live\n",
        encoding="utf-8",
    )

    chart_cfg = model_dir / "Toy-chart.cfg"
    chart_cfg.write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  AllowFlag = TRUE\n  MaxFaults = 0\n  MaxX = 1\n"
        "CONSTRAINTS\n  BoundA\n  BoundB\nPROPERTIES\n  Live\n",
        encoding="utf-8",
    )
    ok_stripped, msgs_stripped = CHECK_OR_WRITE(tree, write=False)
    assert not ok_stripped
    assert any("omits safety_invariants ['Safe']" in m for m in msgs_stripped)

    chart_cfg.write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  AllowFlag = TRUE\n  MaxFaults = 0\n  MaxX = 1\n"
        "CONSTRAINTS\n  BoundA\n  BoundB\nINVARIANTS\n  Safe\n  ExtraInv\n",
        encoding="utf-8",
    )
    ok_extra, msgs_extra = CHECK_OR_WRITE(tree, write=False)
    assert not ok_extra
    joined_extra = "\n".join(msgs_extra)
    assert "adds undeclared invariants ['ExtraInv']" in joined_extra
    assert "omits liveness_properties ['Live']" in joined_extra

    chart_cfg.write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  AllowFlag = TRUE\n  MaxFaults = 0\n  MaxX = 1\n"
        "CONSTRAINTS\n  BoundA\n  BoundB\nINVARIANTS\n  Safe\nPROPERTIES\n  Live\n  ExtraProp\n",
        encoding="utf-8",
    )
    ok_extra_prop, msgs_extra_prop = CHECK_OR_WRITE(tree, write=False)
    assert not ok_extra_prop
    assert any("adds undeclared properties ['ExtraProp']" in m for m in msgs_extra_prop)

    chart_cfg.write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  AllowFlag = FALSE\n  MaxFaults = 0\n  MaxX = 1\n"
        "CONSTRAINTS\n  BoundA\n  BoundB\nINVARIANTS\n  Safe\nPROPERTIES\n  Live\n",
        encoding="utf-8",
    )
    ok_flipped, msgs_flipped = CHECK_OR_WRITE(tree, write=False)
    assert not ok_flipped
    assert any("CONSTANT AllowFlag value 'FALSE' differs from" in m for m in msgs_flipped)

    chart_cfg.write_text(
        "SPECIFICATION Spec\nCHECK_DEADLOCK FALSE\nCONSTANTS\n  AllowFlag = TRUE\n"
        "  MaxFaults = 0\n  MaxX = 1\nCONSTRAINTS\n  BoundA\n  BoundB\n"
        "INVARIANTS\n  Safe\nPROPERTIES\n  Live\n",
        encoding="utf-8",
    )
    ok_deadlock, msgs_deadlock = CHECK_OR_WRITE(tree, write=False)
    assert not ok_deadlock
    assert any("CHECK_DEADLOCK 'FALSE' !=" in m for m in msgs_deadlock)

    chart_cfg.write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  AllowFlag = TRUE\n  MaxFaults = 0\n  MaxX = 5\n"
        "CONSTRAINTS\n  BoundA\n  BoundB\nINVARIANTS\n  Safe\nPROPERTIES\n  Live\n",
        encoding="utf-8",
    )
    ok_bigger, msgs_bigger = CHECK_OR_WRITE(tree, write=False)
    assert not ok_bigger
    assert any("CONSTANT MaxX = 5 exceeds" in m for m in msgs_bigger)

    chart_cfg.write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  AllowFlag = TRUE\n  MaxFaults = 0\n  MaxX = 0\n"
        "CONSTRAINTS\n  BoundA\n  BoundB\nINVARIANTS\n  Safe\nPROPERTIES\n  Live\n",
        encoding="utf-8",
    )
    ok_zero, msgs_zero = CHECK_OR_WRITE(tree, write=False)
    assert not ok_zero
    assert any("must be >= 1" in m for m in msgs_zero)

    chart_cfg.write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  AllowFlag = TRUE\n  MaxFaults = 0\n  MaxX = 1\n"
        "CONSTRAINTS\n  BoundA\n  BoundB\nINVARIANTS\n  Safe\n  123bad\nPROPERTIES\n  Live\n",
        encoding="utf-8",
    )
    ok_bad_tok, msgs_bad_tok = CHECK_OR_WRITE(tree, write=False)
    assert not ok_bad_tok
    assert any("invalid identifier '123bad'" in m for m in msgs_bad_tok)

    chart_cfg.write_text(
        "SPECIFICATION Spec\nPOSTCONDITION PostCheck\nALIAS AliasExpr\n"
        "CONSTANTS\n  AllowFlag = TRUE\n  MaxFaults = 0\n  MaxX = 1\n"
        "CONSTRAINTS\n  BoundA\n  BoundB\nINVARIANTS\n  Safe\nPROPERTIES\n  Live\n",
        encoding="utf-8",
    )
    ok_post_alias, msgs_post_alias = CHECK_OR_WRITE(tree, write=False)
    assert not ok_post_alias
    joined_pa = "\n".join(msgs_post_alias)
    assert "POSTCONDITION" in joined_pa and "ALIAS" in joined_pa

    chart_cfg.write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  AllowFlag = TRUE\n  MaxFaults = 0\n  MaxX = 1\n"
        "  MaxX = 1\nCONSTRAINTS\n  BoundA\n  BoundB\nINVARIANTS\n  Safe\nPROPERTIES\n  Live\n",
        encoding="utf-8",
    )
    ok_dup_const, msgs_dup_const = CHECK_OR_WRITE(tree, write=False)
    assert not ok_dup_const
    assert any("duplicate CONSTANT 'MaxX'" in m for m in msgs_dup_const)

    chart_cfg.write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  AllowFlag = TRUE\n  MaxFaults = 1\n  MaxX = 1\n"
        "CONSTRAINTS\n  BoundB\n  BoundA\nINVARIANTS\n  Safe\nPROPERTIES\n  Live\n",
        encoding="utf-8",
    )
    ok_chart_cfg, msgs_chart_cfg = CHECK_OR_WRITE(tree, write=True)
    assert ok_chart_cfg, msgs_chart_cfg
    md_text = (model_dir / "statechart.md").read_text(encoding="utf-8")
    assert "formal/toy/Toy-chart.cfg" in md_text
    assert (
        "- **Full Verification Config:** `formal/toy/Toy.cfg` (full bounds verified by `check.sh`)"
        in md_text
    )
    assert "--out <out-dir>" in md_text

    (model_dir / "Toy.cfg").unlink()
    ok_no_base, msgs_no_base = CHECK_OR_WRITE(tree, write=False)
    assert not ok_no_base
    assert any("missing or unsafe base config 'formal/toy/Toy.cfg'" in m for m in msgs_no_base)


def test_tla_jar_fail_closed_without_cache_fallback(tmp_path: Path) -> None:
    tree = tmp_path / "repo"
    _make_statechart_fixture(tree)
    cache_home = tmp_path / "cache"
    cached_jar = cache_home / "h2f-tla" / "tla2tools-1.7.4.jar"
    _write_fake_jar(cached_jar, b"cached-mismatch")

    bad_jar = tmp_path / "bad.jar"
    bad_jar.write_bytes(b"corrupt")
    cli_path = _write_stub_statechart_cli(tmp_path / "statechart")

    res_bad = _run_cli_subprocess(
        tree,
        "--check",
        env_overrides={
            "TLA2TOOLS": str(bad_jar),
            "XDG_CACHE_HOME": str(cache_home),
            "STATECHART_BIN": str(cli_path),
        },
    )
    assert res_bad.returncode == 1
    assert "SHA-256 mismatch" in res_bad.stderr

    res_bad_jar_var = _run_cli_subprocess(
        tree,
        "--check",
        env_overrides={
            "TLA2TOOLS_JAR": str(tmp_path / "missing.jar"),
            "XDG_CACHE_HOME": str(cache_home),
            "STATECHART_BIN": str(cli_path),
        },
    )
    assert res_bad_jar_var.returncode == 1
    assert "does not exist" in res_bad_jar_var.stderr

    res_empty_var = _run_cli_subprocess(
        tree,
        "--check",
        env_overrides={
            "TLA2TOOLS": "",
            "XDG_CACHE_HOME": str(cache_home),
            "STATECHART_BIN": str(cli_path),
        },
    )
    assert res_empty_var.returncode == 1
    assert "empty" in res_empty_var.stderr

    res_empty_jar_var = _run_cli_subprocess(
        tree,
        "--check",
        env_overrides={
            "TLA2TOOLS_JAR": "   ",
            "XDG_CACHE_HOME": str(cache_home),
            "STATECHART_BIN": str(cli_path),
        },
    )
    assert res_empty_jar_var.returncode == 1
    assert "empty" in res_empty_jar_var.stderr

    empty_cache = tmp_path / "empty-cache"
    res_no_jar = _run_cli_subprocess(
        tree,
        "--check",
        env_overrides={
            "XDG_CACHE_HOME": str(empty_cache),
            "STATECHART_BIN": str(cli_path),
        },
    )
    assert res_no_jar.returncode == 1
    assert "not found" in res_no_jar.stderr

    if os.name != "nt":
        sym_cache = tmp_path / "sym-cache"
        (sym_cache / "h2f-tla").mkdir(parents=True, exist_ok=True)
        (sym_cache / "h2f-tla" / "tla2tools-1.7.4.jar").symlink_to(bad_jar)
        res_sym_cache = _run_cli_subprocess(
            tree,
            "--check",
            env_overrides={
                "XDG_CACHE_HOME": str(sym_cache),
                "STATECHART_BIN": str(cli_path),
            },
        )
        assert res_sym_cache.returncode == 1
        assert "symlink" in res_sym_cache.stderr

    fallback_cache = tmp_path / "fallback-cache"
    (fallback_cache / "h2f-tla").mkdir(parents=True, exist_ok=True)
    (fallback_cache / "h2f-tla" / "tla2tools-1.7.4.jar").write_bytes(b"stale-jar")
    valid_agy_jar = fallback_cache / "agystack-tla" / "tla2tools-1.7.4.jar"
    valid_sha = _write_fake_jar(valid_agy_jar)
    old_xdg = os.environ.get("XDG_CACHE_HOME")
    old_jar = os.environ.pop("TLA2TOOLS_JAR", None)
    old_legacy = os.environ.pop("TLA2TOOLS", None)
    os.environ["XDG_CACHE_HOME"] = str(fallback_cache)
    try:
        resolved = STATECHARTS_MOD._resolve_shared_tla_jar(expected_sha256=valid_sha)
        assert resolved == valid_agy_jar.resolve()
    finally:
        if old_xdg is None:
            os.environ.pop("XDG_CACHE_HOME", None)
        else:
            os.environ["XDG_CACHE_HOME"] = old_xdg
        if old_jar is not None:
            os.environ["TLA2TOOLS_JAR"] = old_jar
        if old_legacy is not None:
            os.environ["TLA2TOOLS"] = old_legacy


def test_statechart_bin_symlinks_windows_cmd_and_multi_model_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "repo"
    _make_statechart_fixture(tree, slug="alpha")
    beta_dir = tree / "formal" / "beta"
    beta_dir.mkdir(parents=True, exist_ok=True)

    jar_path = tmp_path / "tla2tools-1.7.4.jar"
    fake_sha = _write_fake_jar(jar_path)
    real_cli = _write_stub_statechart_cli(tmp_path / "bin" / "statechart")

    monkeypatch.setattr(STATECHARTS_MOD, "EXPECTED_TLA_SHA256", fake_sha)
    monkeypatch.setenv("TLA2TOOLS", str(jar_path))
    monkeypatch.delenv("TLA2TOOLS_JAR", raising=False)

    bad_cases: list[tuple[str, str]] = [
        ("", "empty"),
        (str(tmp_path / "missing-statechart"), "does not exist"),
        (str(tmp_path / "bin"), "not a regular file"),
        (f"{real_cli.parent}/../bin/{real_cli.name}", r"\.\."),
    ]
    if os.name != "nt":
        symlink_cli = tmp_path / "linked-statechart"
        symlink_cli.symlink_to(real_cli)
        sym_parent = tmp_path / "sym-parent"
        sym_parent.symlink_to(tmp_path / "bin")
        bad_cases.extend(
            [
                (str(symlink_cli), "symlink"),
                (str(sym_parent / real_cli.name), "symlink"),
                (f"{sym_parent}/../bin/{real_cli.name}", r"\.\."),
            ]
        )

    for bad_bin, expected in bad_cases:
        monkeypatch.setenv("STATECHART_BIN", bad_bin)
        assert STATECHARTS_MAIN(["--root", str(tree), "--check"]) == 1
        with pytest.raises(RuntimeError, match=expected):
            RESOLVE_STATECHART_CLI(tree)

    if os.name != "nt":
        real_tmp_root = tmp_path.resolve()
        outside_link_parent = real_tmp_root / "outside-link"
        outside_link_parent.symlink_to(real_cli.parent)
        outside_cli = outside_link_parent / real_cli.name
        monkeypatch.setattr(os.path, "abspath", lambda p: str(p))
        monkeypatch.setattr(STATECHARTS_MOD.tempfile, "gettempdir", lambda: str(tmp_path / "isolated-tmp"))
        monkeypatch.setenv("STATECHART_BIN", str(outside_cli))
        with pytest.raises(RuntimeError, match="symlink"):
            RESOLVE_STATECHART_CLI(tmp_path / "isolated-repo")
        monkeypatch.undo()
        monkeypatch.setattr(STATECHARTS_MOD, "EXPECTED_TLA_SHA256", fake_sha)
        monkeypatch.setenv("TLA2TOOLS", str(jar_path))
        monkeypatch.delenv("TLA2TOOLS_JAR", raising=False)

    monkeypatch.delenv("STATECHART_BIN", raising=False)
    if os.name != "nt":
        local_link_dir = tree / "skills" / "statechart" / "scripts"
        local_link_dir.mkdir(parents=True, exist_ok=True)
        (local_link_dir / "statechart").symlink_to(real_cli)
        with pytest.raises(RuntimeError, match="symlink"):
            RESOLVE_STATECHART_CLI(tree)
        (local_link_dir / "statechart").unlink()

    monkeypatch.setattr(STATECHARTS_MOD, "REPO_ROOT", tmp_path / "no-agystack-here")
    with pytest.raises(RuntimeError, match="Missing statechart CLI"):
        RESOLVE_STATECHART_CLI(tree)
    monkeypatch.setattr(STATECHARTS_MOD, "REPO_ROOT", REPO_ROOT)

    win_dir = tmp_path / "win-launcher"
    win_dir.mkdir(parents=True)
    win_launcher = win_dir / "statechart"
    win_ts = win_dir / "statechart.ts"
    win_launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    win_ts.write_text("console.log('ok');\n", encoding="utf-8")
    monkeypatch.setattr(os, "name", "nt")
    nt_cmd = BUILD_STATECHART_CMD(win_launcher, ["Spec.tla"])
    assert nt_cmd == ["node", "--disable-warning=ExperimentalWarning", str(win_ts), "Spec.tla"]
    if hasattr(os, "symlink"):
        try:
            win_ts.unlink()
            win_ts.symlink_to(real_cli)
        except OSError:
            pass
        else:
            with pytest.raises(RuntimeError, match="symlink or junction"):
                BUILD_STATECHART_CMD(win_launcher, ["Spec.tla"])
    monkeypatch.undo()
    monkeypatch.setattr(STATECHARTS_MOD, "EXPECTED_TLA_SHA256", fake_sha)
    monkeypatch.setenv("TLA2TOOLS", str(jar_path))
    monkeypatch.delenv("TLA2TOOLS_JAR", raising=False)

    monkeypatch.setenv("STATECHART_BIN", str(real_cli))
    trace_path = tree / "formal" / "traceability.json"
    trace_doc = json.loads(trace_path.read_text(encoding="utf-8"))
    trace_doc["models"]["../evil"] = {
        "spec": "formal/alpha/Toy.tla",
        "base_cfgs": ["formal/alpha/Toy.cfg"],
        "safety_invariants": ["Safe"],
        "liveness_properties": [],
    }
    trace_doc["models"]["beta"] = {
        "spec": "formal/alpha/Toy.tla",
        "base_cfgs": ["formal/alpha/Toy.cfg"],
        "safety_invariants": ["Safe"],
        "liveness_properties": [],
    }
    trace_path.write_text(json.dumps(trace_doc, indent=2) + "\n", encoding="utf-8")

    ok_multi, msgs_multi = CHECK_OR_WRITE(tree, write=False)
    assert not ok_multi
    joined_multi = "\n".join(msgs_multi)
    assert "invalid model slug '../evil'" in joined_multi
    assert "beta: spec must be a regular non-symlink .tla path under formal/beta/" in joined_multi
    assert "alpha: missing formal/alpha/statechart.md" in joined_multi

    _make_statechart_fixture(tree, slug="beta")
    (tree / "formal" / "alpha" / "Toy-chart.cfg").write_text(
        "(* unterminated comment", encoding="utf-8"
    )
    trace_doc["models"] = {
        "alpha": {
            "spec": "formal/alpha/Toy.tla",
            "base_cfgs": ["formal/alpha/Toy.cfg"],
            "safety_invariants": ["Safe"],
            "liveness_properties": [],
        },
        "beta": {
            "spec": "formal/beta/Toy.tla",
            "base_cfgs": ["formal/beta/Toy.cfg"],
            "safety_invariants": ["Safe"],
            "liveness_properties": [],
        },
    }
    trace_path.write_text(json.dumps(trace_doc, indent=2) + "\n", encoding="utf-8")
    ok_bad_alpha, msgs_bad_alpha = CHECK_OR_WRITE(tree, write=False)
    assert not ok_bad_alpha
    joined_bad_alpha = "\n".join(msgs_bad_alpha)
    assert "alpha: Unterminated (* ... *) comment" in joined_bad_alpha
    assert "beta: missing formal/beta/statechart.md" in joined_bad_alpha

    rel_repo = tmp_path / "rel-repo"
    _make_statechart_fixture(rel_repo, slug="toy")
    monkeypatch.chdir(tmp_path)
    ok_rel_w, msgs_rel_w = CHECK_OR_WRITE(Path("rel-repo"), write=True)
    assert ok_rel_w, msgs_rel_w
    ok_rel_c, msgs_rel_c = CHECK_OR_WRITE(Path("rel-repo"), write=False)
    assert ok_rel_c, msgs_rel_c

    if os.name != "nt":
        trace_backup = tmp_path / "trace-backup.json"
        trace_backup.write_text(trace_path.read_text(encoding="utf-8"), encoding="utf-8")
        trace_path.unlink()
        trace_path.symlink_to(trace_backup)
        ok_sym_trace, msgs_sym_trace = CHECK_OR_WRITE(tree, write=False)
        assert not ok_sym_trace
        assert any("symlink" in m for m in msgs_sym_trace)


def test_tla_trace_strips_whitespace_post_and_passes_utf8_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jar_path = tmp_path / "tla2tools-1.7.4.jar"
    fake_sha = _write_fake_jar(jar_path)
    monkeypatch.setattr(TLA_TRACE_MOD, "EXPECTED_TLA_SHA256", fake_sha)
    monkeypatch.setenv("TLA2TOOLS", str(jar_path))
    monkeypatch.delenv("TLA2TOOLS_JAR", raising=False)
    monkeypatch.setenv("JAVA", "")

    captured: dict[str, object] = {}

    class FakeProc:
        returncode = 0
        stdout = "Error: Invariant TraceNotComplete is violated."
        stderr = ""

    def fake_run(cmd, **kwargs):
        tla_file = Path(cmd[-1])
        captured["cmd"] = cmd
        captured["tla"] = tla_file.read_text(encoding="utf-8")
        captured["encoding"] = kwargs.get("encoding")
        captured["timeout"] = kwargs.get("timeout")
        return FakeProc()

    monkeypatch.setattr(TLA_TRACE_MOD.subprocess, "run", fake_run)
    ok, _ = VALIDATE_TLA_TRACE(
        model_dir=tmp_path,
        module_name="Demo",
        constants={},
        steps=[{"action": "Step", "post": "   \n\t  "}],
    )
    assert ok is True
    assert captured["encoding"] == "utf-8"
    assert captured["timeout"] == 180
    assert captured["cmd"][0] == "java"
    assert "/\\ ()" not in str(captured["tla"])
    assert "/\\ (   " not in str(captured["tla"])


def test_committed_repo_statecharts_and_chart_cfgs_are_well_formed() -> None:
    trace_doc: JsonValue = json.loads(TRACEABILITY_PATH.read_text(encoding="utf-8"))
    assert isinstance(trace_doc, dict)
    models = trace_doc.get("models")
    assert isinstance(models, dict) and models

    for slug, model_raw in sorted(models.items()):
        assert isinstance(model_raw, dict)
        spec_rel = model_raw.get("spec")
        assert isinstance(spec_rel, str)
        spec_path = REPO_ROOT / spec_rel
        model_dir = spec_path.parent
        assert not is_link_or_junction(model_dir / "view.mjs")
        assert (model_dir / "view.mjs").is_file()
        statechart_md = model_dir / "statechart.md"
        assert not is_link_or_junction(statechart_md)
        assert statechart_md.is_file()
        md_text = statechart_md.read_text(encoding="utf-8")
        assert f"# Verified TLC Model: `{slug}`" in md_text
        assert "--out <out-dir>" in md_text
        assert "```mermaid" in md_text
        assert "## Rules that hold" in md_text

        chart_cfg = model_dir / f"{spec_path.stem}-chart.cfg"
        if chart_cfg.exists():
            assert not is_link_or_junction(chart_cfg)
            assert chart_cfg.is_file()
            assert "- **Full Verification Config:**" in md_text
            invs, props = PARSE_CFG(chart_cfg.read_text(encoding="utf-8"))
            reg_invs = model_raw.get("safety_invariants")
            reg_props = model_raw.get("liveness_properties")
            assert isinstance(reg_invs, list)
            assert isinstance(reg_props, list)
            assert {inv for inv in invs if inv != "TypeOK"} == {
                x for x in reg_invs if isinstance(x, str)
            }
            assert set(props) == {x for x in reg_props if isinstance(x, str)}


def test_item10_degenerate_bound_detection_and_formal_dir_autodetect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timezone

    jar_path = tmp_path / "tla2tools-1.7.4.jar"
    fake_sha = _write_fake_jar(jar_path)
    cli_path = _write_stub_statechart_cli(tmp_path / "bin" / "statechart")
    monkeypatch.setattr(STATECHARTS_MOD, "EXPECTED_TLA_SHA256", fake_sha)
    monkeypatch.setenv("TLA2TOOLS", str(jar_path))
    monkeypatch.setenv("STATECHART_BIN", str(cli_path))
    monkeypatch.delenv("TLA2TOOLS_JAR", raising=False)

    tree = tmp_path / "item10"
    model_dir = _make_statechart_fixture(tree, max_x=2)
    (model_dir / "Toy.cfg").write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  MaxFaults = 1\n  NumWorkers = 2\n  MaxX = 2\nINVARIANTS\n  Safe\n",
        encoding="utf-8",
    )
    chart_cfg = model_dir / "Toy-chart.cfg"

    # 1. Fault bound dropping to 0 fails without VIEW or policy/exceptions.json waiver
    chart_cfg.write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  MaxFaults = 0\n  NumWorkers = 2\n  MaxX = 2\nINVARIANTS\n  Safe\n",
        encoding="utf-8",
    )
    ok_fault, msgs_fault = CHECK_OR_WRITE(tree, write=True)
    assert not ok_fault
    assert any("MaxFaults" in m and "VIEW" in m for m in msgs_fault)

    # 2. Worker/actor count dropping to 1 from >= 2 fails without VIEW or waiver
    chart_cfg.write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  MaxFaults = 1\n  NumWorkers = 1\n  MaxX = 2\nINVARIANTS\n  Safe\n",
        encoding="utf-8",
    )
    ok_workers, msgs_workers = CHECK_OR_WRITE(tree, write=True)
    assert not ok_workers
    assert any("NumWorkers" in m and "VIEW" in m for m in msgs_workers)

    # 3. VIEW reduction justifies degenerate drop and emits header disclosure
    chart_cfg.write_text(
        "SPECIFICATION Spec\nVIEW ChartView\nCONSTANTS\n  MaxFaults = 0\n  NumWorkers = 1\n  MaxX = 2\nINVARIANTS\n  Safe\n",
        encoding="utf-8",
    )
    ok_view, msgs_view = CHECK_OR_WRITE(tree, write=True)
    assert ok_view, msgs_view
    md_path = model_dir / "statechart.md"
    md_text = md_path.read_text(encoding="utf-8")
    assert "**Reduced Chart Bounds:**" in md_text
    assert "MaxFaults=0 (base 1)" in md_text
    assert "NumWorkers=1 (base 2)" in md_text
    assert CHECK_OR_WRITE(tree, write=False)[0]

    # Stripping the header disclosure fails --check
    stripped_md = "\n".join(
        line for line in md_text.splitlines() if "Reduced Chart Bounds" not in line
    ) + "\n"
    md_path.write_text(stripped_md, encoding="utf-8")
    ok_stripped, msgs_stripped = CHECK_OR_WRITE(tree, write=False)
    assert not ok_stripped
    assert any("does not disclose reduced chart bounds" in m for m in msgs_stripped)

    # 4. Active policy/exceptions.json waiver justifies degenerate drop without VIEW
    chart_cfg.write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  MaxFaults = 0\n  NumWorkers = 1\n  MaxX = 2\nINVARIANTS\n  Safe\n",
        encoding="utf-8",
    )
    (tree / "policy").mkdir(parents=True, exist_ok=True)
    (tree / "policy" / "exceptions.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "max_concurrent_open": 2,
                "exceptions": [
                    {
                        "id": "EXC-TOY-1",
                        "scope": "formal/toy",
                        "check": "statechart-degenerate-bounds",
                        "reason": "Full model exceeds 500 states for chart rendering.",
                        "owner_notified": True,
                        "created_at": "2026-12-10T00:00:00Z",
                        "expires_at": "2026-12-24T00:00:00Z",
                        "rectification_plan": "Keep full check.sh verification.",
                        "tracking_issue": "https://github.com/example-org/toy/issues/1",
                        "status": "open",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    active_now = datetime(2026, 12, 17, 0, 0, 0, tzinfo=timezone.utc)
    ok_waiver, msgs_waiver = CHECK_OR_WRITE(tree, write=True, now=active_now)
    assert ok_waiver, msgs_waiver
    assert CHECK_OR_WRITE(tree, write=False, now=active_now)[0]

    # Expired waiver fails
    expired_now = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
    ok_exp, _msgs_exp = CHECK_OR_WRITE(tree, write=False, now=expired_now)
    assert not ok_exp

    # 5. Auto-detection of h2f/formal/
    h2f_repo = tmp_path / "h2f-repo"
    (h2f_repo / "h2f" / "formal" / "toy").mkdir(parents=True)
    (h2f_repo / "h2f" / "formal" / "toy" / "Toy.tla").write_text(
        (model_dir / "Toy.tla").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (h2f_repo / "h2f" / "formal" / "toy" / "Toy.cfg").write_text(
        "SPECIFICATION Spec\nCONSTANTS\n  MaxX = 2\nINVARIANTS\n  Safe\n", encoding="utf-8"
    )
    (h2f_repo / "h2f" / "formal" / "toy" / "view.mjs").write_text(
        (model_dir / "view.mjs").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (h2f_repo / "h2f" / "formal" / "traceability.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "models": {
                    "toy": {
                        "spec": "h2f/formal/toy/Toy.tla",
                        "base_cfgs": ["h2f/formal/toy/Toy.cfg"],
                        "safety_invariants": ["Safe"],
                        "liveness_properties": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert STATECHARTS_MAIN(["--root", str(h2f_repo), "--write"]) == 0
    assert STATECHARTS_MAIN(["--root", str(h2f_repo), "--check"]) == 0

    # 6. Mismatched check name or invalid policy/exceptions.json waiver fails instead of justifying degenerate bounds
    for bad_check in ("degenerate-bounds", "statechart", "other-check"):
        (tree / "policy" / "exceptions.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "max_concurrent_open": 2,
                    "exceptions": [
                        {
                            "id": "EXC-TOY-BAD-CHECK",
                            "scope": "formal/toy",
                            "check": bad_check,
                            "reason": "Full model exceeds 500 states for chart rendering.",
                            "owner_notified": True,
                            "created_at": "2026-12-10T00:00:00Z",
                            "expires_at": "2026-12-24T00:00:00Z",
                            "rectification_plan": "Keep full check.sh verification.",
                            "tracking_issue": "https://github.com/example-org/toy/issues/2",
                            "status": "open",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        ok_mismatch, _msgs_mismatch = CHECK_OR_WRITE(tree, write=False, now=active_now)
        assert not ok_mismatch, f"mismatched check {bad_check!r} must not justify degenerate bounds"

    # Invalid ledger entry (e.g. >14d duration) fails instead of being skipped
    (tree / "policy" / "exceptions.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "max_concurrent_open": 2,
                "exceptions": [
                    {
                        "id": "EXC-TOY-TOO-LONG",
                        "scope": "formal/toy",
                        "check": "statechart-degenerate-bounds",
                        "reason": "Full model exceeds 500 states for chart rendering.",
                        "owner_notified": True,
                        "created_at": "2026-12-01T00:00:00Z",
                        "expires_at": "2026-12-24T00:00:00Z",
                        "rectification_plan": "Keep full check.sh verification.",
                        "tracking_issue": "https://github.com/example-org/toy/issues/3",
                        "status": "open",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ok_invalid_ledger, msgs_invalid_ledger = CHECK_OR_WRITE(tree, write=False, now=active_now)
    assert not ok_invalid_ledger
    assert any("14" in m for m in msgs_invalid_ledger)


def test_tla_trace_rejects_symlinked_explicit_jar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX symlink test")
    real_dir = tmp_path / "real-jars"
    real_jar = real_dir / "tla2tools-1.7.4.jar"
    fake_sha = _write_fake_jar(real_jar)
    monkeypatch.setattr(TLA_TRACE_MOD, "EXPECTED_TLA_SHA256", fake_sha)

    sym_jar = tmp_path / "sym-tla.jar"
    sym_jar.symlink_to(real_jar)
    monkeypatch.setenv("TLA2TOOLS_JAR", str(sym_jar))
    monkeypatch.delenv("TLA2TOOLS", raising=False)
    with pytest.raises(RuntimeError, match="symlink"):
        TLA_TRACE_MOD.resolve_tla_jar(expected_sha256=fake_sha)

    sym_dir = tmp_path / "sym-dir"
    sym_dir.symlink_to(real_dir)
    monkeypatch.delenv("TLA2TOOLS_JAR", raising=False)
    monkeypatch.setenv("TLA2TOOLS", str(sym_dir / "tla2tools-1.7.4.jar"))
    with pytest.raises(RuntimeError, match="symlink"):
        TLA_TRACE_MOD.resolve_tla_jar(expected_sha256=fake_sha)

    monkeypatch.setenv("TLA2TOOLS_JAR", str(real_jar))
    assert TLA_TRACE_MOD.resolve_tla_jar(expected_sha256=fake_sha) == real_jar.resolve()


def test_tla_trace_allows_symlinked_prefix_outside_anchors_while_rejecting_anchored_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX symlink test")
    real_dir = tmp_path / "real-jars"
    real_jar = real_dir / "tla2tools-1.7.4.jar"
    fake_sha = _write_fake_jar(real_jar)

    iso_root = tmp_path / "isolated"
    iso_tmp = iso_root / "tmp"
    iso_cwd = iso_root / "cwd"
    iso_home = iso_root / "home"
    iso_cache = iso_root / "cache"
    for d in (iso_tmp, iso_cwd, iso_home, iso_cache):
        d.mkdir(parents=True)

    monkeypatch.setattr(TLA_TRACE_MOD.tempfile, "gettempdir", lambda: str(iso_tmp))
    monkeypatch.chdir(iso_cwd)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: iso_home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(iso_cache))
    monkeypatch.setattr(TLA_TRACE_MOD, "EXPECTED_TLA_SHA256", fake_sha)
    monkeypatch.delenv("TLA2TOOLS", raising=False)

    outside_prefix = tmp_path / "outside-prefix"
    outside_prefix.symlink_to(real_dir)
    outside_jar = outside_prefix / "tla2tools-1.7.4.jar"
    monkeypatch.setenv("TLA2TOOLS_JAR", str(outside_jar))
    assert TLA_TRACE_MOD.resolve_tla_jar(expected_sha256=fake_sha) == real_jar.resolve()

    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        TLA_TRACE_MOD.resolve_tla_jar(expected_sha256="0" * 64)

    direct_sym = tmp_path / "outside-direct-sym.jar"
    direct_sym.symlink_to(real_jar)
    monkeypatch.setenv("TLA2TOOLS_JAR", str(direct_sym))
    with pytest.raises(RuntimeError, match="symlink"):
        TLA_TRACE_MOD.resolve_tla_jar(expected_sha256=fake_sha)

    sym_in_tmp = iso_tmp / "sym-tmp-dir"
    sym_in_tmp.symlink_to(real_dir)
    monkeypatch.setenv("TLA2TOOLS_JAR", str(sym_in_tmp / "tla2tools-1.7.4.jar"))
    with pytest.raises(RuntimeError, match="symlink"):
        TLA_TRACE_MOD.resolve_tla_jar(expected_sha256=fake_sha)

    sym_in_cwd = iso_cwd / "sym-cwd-dir"
    sym_in_cwd.symlink_to(real_dir)
    monkeypatch.setenv("TLA2TOOLS_JAR", str(sym_in_cwd / "tla2tools-1.7.4.jar"))
    with pytest.raises(RuntimeError, match="symlink"):
        TLA_TRACE_MOD.resolve_tla_jar(expected_sha256=fake_sha)

