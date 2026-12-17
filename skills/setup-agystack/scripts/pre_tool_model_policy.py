#!/usr/bin/env python3
"""Antigravity PreToolUse hook enforcing invoke_subagent model schema and panel policy."""

import json
import os
import sys
from collections import Counter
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
    if subagents is None and any(k in args for k in ("TypeName", "Model", "Role", "Prompt")):
        subagents = [args]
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

    non_browser = [
        entry
        for entry in subagents
        if str(entry.get("TypeName") or "").strip().lower() != "browser"
    ]
    if non_browser and not _is_truthy(os.environ.get("AGYSTACK_ALLOW_INHERIT_FALLBACK")):
        panel_role = _detect_panel_role(non_browser)
        if panel_role is not None and (panel_role == "arena cross-judge pool" or len(non_browser) >= 2):
            config_path = os.environ.get("AGYSTACK_MODELS_PATH") or None
            resolved_info = setup_runtime.resolve_role_models(
                role=panel_role,
                surface="invoke_subagent",
                config_path=config_path,
            )
            if resolved_info.get("ok"):
                expected_list = resolved_info.get("resolved", [])
                actual_models = [entry.get("Model") or "inherit" for entry in non_browser]
                if panel_role == "arena cross-judge pool" and len(non_browser) == 1:
                    actual_model = actual_models[0]
                    role_text = str(non_browser[0].get("Role") or "").strip().lower()
                    allow_single_inherit = "inherit" in expected_list or any(
                        tok in role_text for tok in ("429", "fallback", "single-tier")
                    )
                    if actual_model not in set(expected_list) and not (
                        actual_model == "inherit" and allow_single_inherit
                    ):
                        return {
                            "decision": "deny",
                            "reason": (
                                f"Panel Model mismatch for {panel_role!r}: active agystack-models.md "
                                f"resolves to {expected_list}, got {actual_model!r}. Pick one of "
                                f"{expected_list} or set AGYSTACK_ALLOW_INHERIT_FALLBACK=1 on HTTP 429 / "
                                "single-tier fallback."
                            ),
                        }
                elif panel_role == "arena runners" and len(non_browser) >= 2:
                    allowed_models = set(expected_list)
                    if any(m not in allowed_models for m in actual_models) and not all(
                        m == "inherit" for m in actual_models
                    ):
                        return {
                            "decision": "deny",
                            "reason": (
                                f"Panel Model mismatch for {panel_role!r}: active agystack-models.md "
                                f"resolves to {expected_list}, got {actual_models}. Choose models from "
                                f"{sorted(allowed_models)} or set AGYSTACK_ALLOW_INHERIT_FALLBACK=1 on HTTP 429 / single-tier fallback."
                            ),
                        }
                elif len(non_browser) >= 2:
                    if len(non_browser) != len(expected_list):
                        return {
                            "decision": "deny",
                            "reason": (
                                f"Panel size mismatch for {panel_role!r}: active agystack-models.md "
                                f"configures {len(expected_list)} slots {expected_list}, got "
                                f"{len(non_browser)} ({actual_models}). Set AGYSTACK_ALLOW_INHERIT_FALLBACK=1 "
                                "if overriding panel size."
                            ),
                        }
                    if Counter(actual_models) != Counter(expected_list) and not all(
                        m == "inherit" for m in actual_models
                    ):
                        return {
                            "decision": "deny",
                            "reason": (
                                f"Panel Model mismatch for {panel_role!r}: active agystack-models.md "
                                f"resolves to {expected_list}, got {actual_models}. Use {expected_list} "
                                "or set AGYSTACK_ALLOW_INHERIT_FALLBACK=1 on HTTP 429 / single-tier fallback."
                            ),
                        }
            else:
                if resolved_info.get("path") is not None or config_path is not None:
                    return {
                        "decision": "deny",
                        "reason": (
                            f"Invalid agystack-models.md configuration while validating {panel_role!r}: "
                            f"{resolved_info.get('error') or 'unknown error'}"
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
