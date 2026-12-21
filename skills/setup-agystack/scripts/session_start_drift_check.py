#!/usr/bin/env python3
"""Fast, offline Antigravity SessionStart drift check for agystack setup.

Reads Antigravity SessionStart JSON from stdin and emits valid protojson on stdout:
- `{}` when agystack models, required PreToolUse hooks, and runtime config are healthy.
- `{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}` when setup has drifted.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import setup_runtime  # noqa: E402

_DEPRECATED_CANONICAL_MODELS = frozenset({"gemini-3.8-flash", "gemini-4-argon"})


def _find_deprecated_roles(roles: dict[str, list[str]]) -> list[str]:
    found: list[str] = []
    for role, models in sorted(roles.items()):
        for raw in models:
            info = setup_runtime.normalize_model_for_surface(raw, surface="cloud_swarm")
            base_model = str(info.get("base_model") or "").strip().lower()
            if base_model in _DEPRECATED_CANONICAL_MODELS:
                found.append(f"{role}={raw}")
    return found


def evaluate_session_drift(
    payload: dict | None = None,
    *,
    cwd: str | Path | None = None,
    hooks_json_paths: list[Path] | None = None,
    model_config_path: str | Path | None = None,
    runtime_config_path: str | Path | None = None,
    skills_dir: str | Path | None = None,
    skill_source_roots: list[Path] | None = None,
) -> dict:
    data = payload if isinstance(payload, dict) else {}
    effective_cwd = cwd
    if effective_cwd is None:
        raw_cwd = data.get("cwd")
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            effective_cwd = Path(raw_cwd.strip())
        else:
            ws_paths = data.get("workspacePaths")
            if isinstance(ws_paths, list) and ws_paths and isinstance(ws_paths[0], str):
                effective_cwd = Path(ws_paths[0])

    issues: list[str] = []

    model_cfg = setup_runtime.parse_model_config(
        config_path=str(model_config_path) if model_config_path is not None else None,
        cwd=effective_cwd,
    )
    if not model_cfg.get("installed"):
        issues.append("agystack-models.md is missing")
    elif not model_cfg.get("ok"):
        issues.append(str(model_cfg.get("error") or "agystack-models.md has invalid entries"))
    else:
        deprecated = _find_deprecated_roles(model_cfg.get("roles") or {})
        if deprecated:
            issues.append(
                "deprecated model(s) configured in agystack-models.md "
                f"({', '.join(deprecated[:4])}); migrate to gemini-helium / gemini-4-neon / gemini-4-carbon"
            )

    hooks_cfg = setup_runtime.check_hooks_registration(
        hooks_json_paths=hooks_json_paths,
        cwd=effective_cwd,
    )
    if not hooks_cfg.get("ok"):
        warning = hooks_cfg.get("warning") or "required agystack PreToolUse hooks are not registered"
        issues.append(str(warning))

    runtime_cfg = setup_runtime.check_runtime_config(
        runtime_config_path=str(runtime_config_path) if runtime_config_path is not None else None,
    )
    if runtime_cfg.get("installed") and not runtime_cfg.get("ok"):
        issues.append(str(runtime_cfg.get("error") or "agystack-runtime.json is invalid"))

    skills_parity = setup_runtime.check_installed_skills_parity(
        skills_dir=skills_dir,
        source_roots=skill_source_roots,
    )
    if not skills_parity.get("ok") and skills_parity.get("warning"):
        issues.append(f"installed skills parity drift ({skills_parity['warning']})")

    if not issues:
        return {}

    setup_script = SCRIPT_DIR / "setup_runtime.py"
    summary = (
        "agystack SessionStart drift check found setup issue(s): "
        + "; ".join(issues)
        + f'. Run `python3 "{setup_script}" --bootstrap-local` '
        "or invoke `/setup-agystack` to repair."
    )
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": summary,
                }
            }
        ]
    }


def main() -> int:
    raw = ""
    try:
        if not sys.stdin.isatty():
            raw = sys.stdin.read()
    except Exception:
        raw = ""
    payload: dict = {}
    if raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                payload = parsed
        except Exception:
            payload = {}

    try:
        result = evaluate_session_drift(payload)
    except Exception as exc:
        setup_script = SCRIPT_DIR / "setup_runtime.py"
        result = {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": (
                            f"agystack SessionStart drift check encountered an error ({exc}). "
                            f'Run `python3 "{setup_script}" --bootstrap-local` or `/setup-agystack`.'
                        )
                    }
                }
            ]
        }
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
