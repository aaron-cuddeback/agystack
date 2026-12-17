# agystack verification map

This directory is the maintained verification map for runtime orchestration, purity, sync, model policy, and packaging surfaces in `agystack`. Read this index before driving any surface, then follow the matching feature recipe.

## Baseline preconditions

- Run `uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py launch --run-id <id> --evidence-dir <dir>` from the repository root to initialize an isolated `/tmp/verify-agystack-<id>` scratch workspace, install the Python offline network guard, and record the expected `HEAD` SHA.
- Run `uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py doctor --run-id <id>` and confirm `DOCTOR_OK` before driving features.
- Keep `--evidence-dir` outside `/tmp/verify-agystack-<id>` so `proof.json`, `transcript.txt`, and `summary.json` survive `cleanup`.
- Always run `verify_agystack.py cleanup --run-id <id> --evidence-dir <dir>` when finished or after a failure.

## Driving conventions

- Pass exact feature slugs or `all` to `verify_agystack.py drive --run-id <id> <feature|all>`.
- Never mutate real user config under `~/.gemini/`, real `.agystack-sync/` state, or protected files (`skills/poteto-mode/scripts/hooks/pre_tool_safety.py`, `skills/cloud-swarm/scripts/storage_messenger.py`) during verification drives; isolate all writable state inside `/tmp/verify-agystack-<id>`.
- Re-runs overwrite stale `proof.json` and `transcript.txt` before execution so a failing drive never leaves a stale passing proof behind.

## Proof and boundary reporting

- Every feature writes `<evidence-dir>/<feature>/proof.json` with `status == "PASS"`, `head_sha`, `network_attempts == 0`, `manifest_bootstrap: false`, and strict integer `verdict` counters, and updates `<evidence-dir>/summary.json`.
- Live remote GitHub sync mutations, Cloud Run job containers, Vertex AI API calls, and real Google Cloud Storage buckets stay outside offline verification boundaries (`ship unproven`).

## Feature entry contract

Each feature file begins with an H1 title and one summary paragraph, followed by four H2 sections in exact order:

1. `Sub-features` lists stable sub-feature IDs and one-line behavioral descriptions.
2. `How to get to it (user POV)` lists real user CLI entrypoints and workflow configurations.
3. `Driving it with verify_agystack.py` states `Preconditions` and pairs each action with its command and observable proof.
4. `Gotchas` documents real traps and preconditions observed in this codebase.

## Features

- [Purity Gate](./purity-gate.md) verifies three-layer upstream base parity, fork-pollution protection, strict `--fail-on-skip` enforcement, and proof-gated manifest staleness tests on synthetic repositories.
- [Upstream Sync Dry-Run](./upstream-sync-dryrun.md) verifies cron dry-run hardening in `.github/workflows/upstream-sync.yml` and drives `scripts/upstream_sync.py` drift detection, reconcile dry-run, live local reconcile, and branch hygiene offline.
- [Runtime and Model Policy](./runtime-and-model-policy.md) verifies `setup_runtime.py --doctor`, preset rendering, cross-surface model resolution, and `pre_tool_model_policy.py` hook enforcement.
- [Cloud Swarm Simulation](./cloud-swarm-simulation.md) verifies `simulate_cloud_swarm.py` offline pipeline runs, `StorageMessenger` mailbox CAS retries and round-trips, and `cloud_dispatch.py` dry-run manifests.
- [Plugin Packaging](./plugin-packaging.md) verifies `scripts/package-plugin.sh` zip archives include required plugin assets and exclude `.agents/`, `formal/`, `tools/`, `policy/`, `.githooks/`, `.agystack-cloud-policy.json`, test suites, and cache directories, failing closed when `agy` is missing without a valid waiver.
- [Guardrails Core](./guardrails-core.md) verifies `tools/guardrails/` AST portability checks, policy exception ledger validation, `decisions.tsv` trail validation, idempotent hook bootstrapping, canonical formal runner parity, `watch-pr` 403 observability, and offline hook/guardrail test suites.
