# Runtime and Model Policy

Runtime and Model Policy checks environment readiness via `skills/setup-agystack/scripts/setup_runtime.py --doctor`, deterministic preset generation and cross-surface role model resolution (`invoke_subagent`, `cloud_swarm`, `native_swarm`), and `skills/setup-agystack/scripts/pre_tool_model_policy.py` hook enforcement on `invoke_subagent` payloads.

## Sub-features

- `rmp-doctor` runs `setup_runtime.py --doctor` against the active workspace and asserts `"status": "OK"` across required dependencies, safety hook, model policy hook, brain directory, and `agystack-models.md`.
- `rmp-preset-and-resolve` writes temporary `universal` and `cascaded` presets inside scratch storage and verifies `--resolve-models` across `invoke_subagent`, `cloud_swarm`, and `native_swarm`.
- `rmp-policy-hook` drives `pre_tool_model_policy.py` via stdin JSON payloads to confirm untranslated Gemini 4 IDs and drifted panels are denied while compliant tiers and `AGYSTACK_ALLOW_INHERIT_FALLBACK=1` are allowed.
- `rmp-eval-runner-cli` verifies `scripts/overlay_eval_runner.py --help` and pure trace-verification entrypoints load cleanly without side effects.

## How to get to it (user POV)

- Run `uv run python skills/setup-agystack/scripts/setup_runtime.py --doctor` to audit workspace health.
- Run `uv run python skills/setup-agystack/scripts/setup_runtime.py --preset universal --models-output .agents/plugins/agystack/agystack-models.md` to write role model config.
- Run `uv run python skills/setup-agystack/scripts/setup_runtime.py --resolve-models --surface invoke_subagent` to resolve panel tiers before calling `invoke_subagent`.

## Driving it with verify_agystack.py

Preconditions

- `verify_agystack.py launch --run-id <id>` and `verify_agystack.py doctor --run-id <id>` succeeded with `bun`, `gh`, and writable artifact dir available.

- **Drive runtime-and-model-policy.** Execute `uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py drive --run-id <id> runtime-and-model-policy`. Exit code is `0` and `<evidence-dir>/runtime-and-model-policy/proof.json` is written.
- **Verify preset output and surface resolution.** Generates `universal` and `cascaded` model files inside scratch, resolves `interrogate reviewers` to `["pro", "pro", "flash"]` on `invoke_subagent`, strips effort suffixes on `cloud_swarm`, and preserves effort suffixes on `native_swarm`.
- **Exercise PreToolUse model policy hook.** Invokes `pre_tool_model_policy.py` with `AGYSTACK_MODELS_PATH` set to the temporary cascaded config and verifies deny vs allow decisions on raw IDs, drifted panels, compliant panels, and single-tier fallback.

## Gotchas

- `setup_runtime.py --preset` writes to `~/.gemini/config/plugins/agystack/agystack-models.md` if `--models-output` is omitted; always pass `--models-output` pointing inside scratch during tests.
- `setup_runtime.py --doctor` checks `skills/poteto-mode/scripts/hooks/pre_tool_safety.py`, `bun`, `gh`, and a writable brain directory; missing `bun` or `gh` causes `--doctor` to exit `1`.
- Workspace `.agents/plugins/agystack/agystack-models.md` takes precedence over user-global `~/.gemini/config/plugins/agystack/agystack-models.md` unless `AGYSTACK_MODELS_PATH` is explicitly set.
