# Guardrails Core

Guardrails Core verifies the shared cross-platform engineering guardrails under `tools/guardrails/`, including Windows AST portability checks, FAA MEL-style policy exception validation, append-only `decisions.tsv` trail validation, idempotent hook bootstrapping, canonical formal runner parity, `watch-pr` 403 external check observability, and offline guardrail/hook unit suites.

## Sub-features

- `gc-win-portability-ast` runs `tools/guardrails/windows_portability_ast.py` across `tools/guardrails` and `.agents/skills/verify-agystack/scripts` within budget and confirms zero violations.
- `gc-policy-exceptions` validates `policy/exceptions.json` schema, 14-day waiver ceiling, and active open cap.
- `gc-formal-runner-sync` runs `tools/guardrails/formal_runner/sync_runners.py --check` to confirm SHA-256 parity between canonical runners and `formal/lib/`.
- `gc-trail-and-bootstrap` drives `tools/guardrails/trail_validator.py --check-receipts` and verifies `tools/guardrails/bootstrap_guardrails.py` converges idempotently across repeated runs.
- `gc-suites-and-watch-pr` executes offline pytest suites (`test_guardrails_tools.py`, `test_verify_agystack_env.py`, `test_hooks.py`) and `watch-pr` TypeScript checks (`bun run typecheck` and `bun test watch-pr/`).

## How to get to it (user POV)

- Run `uv run python tools/guardrails/windows_portability_ast.py --roots tools/guardrails .agents/skills/verify-agystack/scripts` from the repository root.
- Run `uv run python tools/guardrails/policy_exceptions.py --file policy/exceptions.json`.
- Run `uv run python tools/guardrails/formal_runner/sync_runners.py --target-root . --check`.
- Run `cd skills/poteto-mode/scripts && bun run typecheck && bun test watch-pr/`.

## Driving it with verify_agystack.py

Preconditions

- `verify_agystack.py launch --run-id <id>` and `verify_agystack.py doctor --run-id <id>` completed with `bun` and `pytest` available.

- **Drive guardrails-core.** Execute `uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py drive --run-id <id> guardrails-core`. Exit code is `0` and `<evidence-dir>/guardrails-core/proof.json` is written.
- **Verify AST portability and formal parity.** Confirms `windows_portability_ast.py`, `policy_exceptions.py`, and `sync_runners.py --check` pass under the offline network trap.
- **Verify trail validator and idempotent bootstrap.** Exercises `trail_validator.py --check-receipts` and two consecutive runs of `bootstrap_guardrails.py` in scratch.
- **Verify Python and TypeScript suites.** Runs guardrail, env, and hook pytest suites plus `watch-pr` typecheck and unit tests offline and records counts in `verdict`.

## Gotchas

- Pass `--now` in deterministic tests when validating `policy/exceptions.json` so date-bounded 14-day MEL waivers do not depend on wall-clock drift.
- Never omit `--no-git-config` when bootstrapping synthetic non-git scratch directories unless testing git hook configuration inside an initialized git repo.
