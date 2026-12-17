---
name: verify-agystack
description: Offline verification harness for agystack purity gates, dual-upstream sync dry-runs, runtime setup and model policy hooks, cloud swarm simulation, and plugin packaging.
---
# Verify agystack

Run `.agents/skills/verify-agystack/scripts/verify_agystack.py` offline in sequence:

```bash
uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py launch --run-id <id> --evidence-dir <dir>
uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py doctor --run-id <id>
uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py drive --run-id <id> <feature|all>
uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py cleanup --run-id <id> --evidence-dir <dir>
```

## Features

Drive features map to the recipes in [features/README.md](./features/README.md):

- `purity-gate`
- `upstream-sync-dryrun`
- `runtime-and-model-policy`
- `cloud-swarm-simulation`
- `plugin-packaging`
- `guardrails-core`

## Proof Contract and Refresh Gate

- Require `proof.json` per driven feature with `status == "PASS"`, non-empty `run_id`, `head_sha == git rev-parse HEAD`, strict integer `network_attempts == 0`, strict boolean `manifest_bootstrap: false`, and strict integer `verdict` counts (`passed > 0`, `failed == 0`, `skipped == 0`, `xpass == 0`, `xfail >= 0`), plus `<evidence-dir>/summary.json`.
- `cleanup` deletes `/tmp/verify-agystack-<run-id>` while preserving `<evidence-dir>`.
- After editing any covered module or modeled symbol, commit that clean tree, re-run every affected `verify_agystack.py` drive and `formal/<model>/check.sh` (with `FORMAL_PROOF_DIR` set) at that exact `HEAD`, then refresh manifests on a clean worktree:

```bash
uv run python scripts/verification_manifest.py --update \
  --proof <evidence-dir>/<feature>/proof.json \
  --formal-proof <formal-proof-dir>/<model>.proof.json
```

- `--update` requires a clean git worktree, same-HEAD `--proof` receipts for every drifted module's feature (or at least one same-HEAD `--proof` when zero modules or models drifted), and a same-HEAD `--formal-proof` for any drifted formal model.
- `verify_agystack.py` never calls `scripts/verification_manifest.py --check` against the live repository inside its feature drives; manifest verification tests run against temporary synthetic git repositories in `tests/test_verification_manifest.py` so `--update` has no self-referential cycle, while `make check-manifests` and CI enforce `scripts/verification_manifest.py --check` at the top level.

## Offline Boundaries and Governance

- Local and CI runs execute completely offline with Python socket and HTTP traps (`network_attempts == 0`) against isolated `/tmp` repositories, fake GCS storage objects, and temporary plugin archives. Live GitHub remote pushes, upstream PRs/issues, Vertex AI probes, Cloud Run Jobs, and live Google Cloud Storage remain `ship unproven` outside this harness.
- Refuse any new scheduled triggers, webhooks, or orchestration expansion until `verify-agystack` produces surviving CI evidence.
