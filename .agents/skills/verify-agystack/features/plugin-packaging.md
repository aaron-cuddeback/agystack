# Plugin Packaging

Plugin Packaging verifies that `scripts/package-plugin.sh` builds a valid, corruption-free `agystack-<version>.zip` archive containing all required plugin deliverables while excluding development-only verification trees (`.agents/`, `formal/`), test files (`*.test.ts`, `*.test-helper.ts`), and cache/dependency folders (`__pycache__`, `node_modules`).

## Sub-features

- `pkg-build-archive` runs `bash scripts/package-plugin.sh --output-dir <tmp_out>` and verifies `agystack-<version>.zip` passes CRC integrity checks (`ZipFile.testzip() is None`).
- `pkg-required-assets` confirms the archive contains `plugin.json`, `README.md`, `LICENSE`, `agystack-models.md`, `agystack-runtime.json.example`, `hooks.json.example`, `skills/poteto-mode/SKILL.md`, `skills/setup-agystack/scripts/setup_runtime.py`, and `skills/statechart/scripts/` entrypoints.
- `pkg-exclusion-boundary` asserts zero entries start with `.agents/`, `formal/`, `tools/`, `policy/`, `.githooks/`, match `.agystack-cloud-policy.json`, end with `.test.ts` or `.test-helper.ts`, or traverse `__pycache__`, `node_modules`, or `*/scripts/test/*`.
- `pkg-self-test` verifies `bash scripts/package-plugin.sh --test` fails closed when `agy` is absent without `--allow-missing-agy --exception-id`, succeeds with a valid `policy/exceptions.json` waiver, and exits `0` when `agy` is present.

## How to get to it (user POV)

- Run `bash scripts/package-plugin.sh --test` from the repository root when `agy` is installed, or `bash scripts/package-plugin.sh --test --allow-missing-agy --exception-id <id>` with an active waiver in `policy/exceptions.json`.
- Run `bash scripts/package-plugin.sh --output-dir <dir>` to produce a distributable `agystack-<version>.zip` archive.

## Driving it with verify_agystack.py

Preconditions

- `verify_agystack.py launch --run-id <id>` and `verify_agystack.py doctor --run-id <id>` completed with `zip` and `unzip` available.

- **Drive plugin-packaging.** Execute `uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py drive --run-id <id> plugin-packaging`. Exit code is `0` and `<evidence-dir>/plugin-packaging/proof.json` is written.
- **Inspect generated zip contents.** Runs `bash scripts/package-plugin.sh --output-dir <scratch>/drive-plugin-packaging/dist` and inspects every entry in the resulting archive using Python `zipfile.ZipFile`.
- **Confirm clean exclusion boundaries and fail-closed agy checks.** Verifies zero `.agents/`, `formal/`, `tools/`, `policy/`, `.githooks/`, `.agystack-cloud-policy.json`, test helper, `__pycache__`, or `node_modules` entries appear in the zip, proves `--test` fails closed without `agy`, and confirms `--allow-missing-agy --exception-id` plus stub `agy` both exit `0`.

## Gotchas

- Running `scripts/package-plugin.sh` without `--output-dir` writes into `<repo>/dist/`, which is gitignored; pass `--output-dir` into scratch during automated verification.
- `zip` exclusion flags use pattern matching on archived roots; explicitly asserting `.agents/`, `formal/`, `tools/`, `policy/`, `.githooks/`, and `.agystack-cloud-policy.json` absence in both `package-plugin.sh` and CI protects against accidental inclusion if archive roots expand.
- Missing `agy` CLI no longer silently skips strict validation; pass `--allow-missing-agy --exception-id <waiver-id>` matching an active unexpired waiver in `policy/exceptions.json`.
