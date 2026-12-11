#!/usr/bin/env python3
"""Antigravity PreToolUse hook enforcing invoke_subagent model schema and panel policy."""

import json
import os
import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import setup_runtime

VALID_INVOKE_SUBAGENT_MODELS = frozenset({"inherit", "pro", "flash", "flash_lite"})

_PANEL_ROLE_MATCHERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("interrogate reviewers", ("adversarial reviewer", "interrogate")),
    ("arena runners", ("arena runner", "arena candidate")),
    ("arena cross-judge pool", ("cross-judge", "arena judge")),
)


def _is_truthy(val: str | None) -> bool:
    if not val:
        return False
    return val.strip().lower() in ("1", "true", "yes", "on")


def _detect_panel_role(subagents: list[dict]) -> str | None:
    roles = [str(entry.get("Role") or "").strip().lower() for entry in subagents]
    for panel_role, substrings in _PANEL_ROLE_MATCHERS:
        if all(any(sub in role for sub in substrings) for role in roles):
            return panel_role
    return None


def evaluate_model_policy(payload: dict) -> dict:
    if not isinstance(payload, dict):
        return {}
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict) or tool_call.get("name") != "invoke_subagent":
        return {}
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return {}
    subagents = args.get("Subagents")
    if not isinstance(subagents, list) or not subagents or not all(isinstance(entry, dict) for entry in subagents):
        return {}

    for entry in subagents:
        model_val = entry.get("Model")
        if model_val is None:
            continue
        if not isinstance(model_val, str) or model_val not in VALID_INVOKE_SUBAGENT_MODELS:
            suggested = setup_runtime.normalize_model_for_surface(
                str(model_val), surface="invoke_subagent"
            )["resolved"]
            return {
                "decision": "deny",
                "reason": (
                    f"invoke_subagent Model {model_val!r} is invalid; pass {suggested!r} "
                    "(one of inherit, pro, flash, flash_lite via "
                    "setup_runtime.py --resolve-models --surface invoke_subagent)."
                ),
            }

    if len(subagents) >= 2 and not _is_truthy(os.environ.get("AGYSTACK_ALLOW_INHERIT_FALLBACK")):
        if any(str(entry.get("TypeName") or "").strip().lower() == "browser" for entry in subagents):
            return {}
        panel_role = _detect_panel_role(subagents)
        if panel_role is not None:
            config_path = os.environ.get("AGYSTACK_MODELS_PATH") or None
            resolved_info = setup_runtime.resolve_role_models(
                role=panel_role,
                surface="invoke_subagent",
                config_path=config_path,
            )
            if resolved_info.get("ok"):
                expected_list = resolved_info.get("resolved", [])
                if len(expected_list) == len(subagents) and "inherit" not in expected_list:
                    actual_models = [entry.get("Model") or "inherit" for entry in subagents]
                    if "inherit" in actual_models:
                        return {
                            "decision": "deny",
                            "reason": (
                                f"Panel Model mismatch for {panel_role!r}: active agystack-models.md "
                                f"resolves to {expected_list}, got {actual_models}. Use {expected_list} "
                                "or set AGYSTACK_ALLOW_INHERIT_FALLBACK=1 on HTTP 429 / single-tier fallback."
                            ),
                        }

    return {}


def main() -> None:
    try:
        raw_input = sys.stdin.read()
        if not raw_input.strip():
            sys.stdout.write("{}\n")
            sys.exit(0)
        payload = json.loads(raw_input)
        result = evaluate_model_policy(payload)
        sys.stdout.write(json.dumps(result) + "\n")
        sys.exit(0)
    except Exception as exc:
        sys.stderr.write(f"PreToolModelPolicyHook: {exc}\n")
        sys.stdout.write("{}\n")
        sys.exit(0)


if __name__ == "__main__":
    main()
