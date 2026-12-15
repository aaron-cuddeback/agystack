# Plugin Packaging

Plugin Packaging verifies that `scripts/package-plugin.sh` builds a valid, corruption-free `agystack-<version>.zip` archive containing all required plugin deliverables while excluding development-only verification trees (`.agents/`, `formal/`), test files (`*.test.ts`, `*.test-helper.ts`), and cache/dependency folders (`__pycache__`, `node_modules`).

## Sub-features

- `pkg-build-archive` runs `bash scripts/package-plugin.sh --output-dir <tmp_out>` and verifies `agystack-<version>.zip` passes CRC integrity checks (`ZipFile.testzip() is None`).
- `pkg-required-assets` confirms the archive contains `plugin.json`, `README.md`, `LICENSE`, `agystack-models.md`, `agystack-runtime.json.example`, `hooks.json.example`, `skills/poteto-mode/SKILL.md`, `skills/setup-agystack/scripts/setup_runtime.py`, and `skills/statechart/scripts/` entrypoints.
- `pkg-exclusion-boundary` asserts zero entries start with `.agents/` or `formal/`, end with `.test.ts` or `.test-helper.ts`, or traverse `__pycache__`, `node_modules`, or `*/scripts/test/*`.
- `pkg-self-test` executes `bash scripts/package-plugin.sh --test` and confirms exit code `0`.

## How to get to it (user POV)

- Run `bash scripts/package-plugin.sh --test` from the repository root to validate packaging readiness without leaving `dist/` artifacts behind.
- Run `bash scripts/package-plugin.sh --output-dir <dir>` to produce a distributable `agystack-<version>.zip` archive.

## Driving it with verify_agystack.py

Preconditions

- `verify_agystack.py launch --run-id <id>` and `verify_agystack.py doctor --run-id <id>` completed with `zip` and `unzip` available.

- **Drive plugin-packaging.** Execute `uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py drive --run-id <id> plugin-packaging`. Exit code is `0` and `<evidence-dir>/plugin-packaging/proof.json` is written.
- **Inspect generated zip contents.** Runs `bash scripts/package-plugin.sh --output-dir <scratch>/drive-plugin-packaging/dist` and inspects every entry in the resulting archive using Python `zipfile.ZipFile`.
- **Confirm clean exclusion boundaries.** Verifies zero `.agents/`, `formal/`, test helper, `__pycache__`, or `node_modules` entries appear in the zip and confirms `package-plugin.sh --test` exits `0`.

## Gotchas

- Running `scripts/package-plugin.sh` without `--output-dir` writes into `<repo>/dist/`, which is gitignored; pass `--output-dir` into scratch during automated verification.
- `zip` exclusion flags use pattern matching on archived roots; explicitly asserting `.agents/` and `formal/` absence in both `package-plugin.sh` and CI protects against accidental inclusion if archive roots expand.
- `agy plugin validate --strict` only runs when the `agy` binary is installed on `PATH`; archive structural verification always runs regardless.
