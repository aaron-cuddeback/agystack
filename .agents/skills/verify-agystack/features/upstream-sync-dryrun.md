# Upstream Sync Dry-Run

Upstream Sync Dry-Run verifies that `.github/workflows/upstream-sync.yml` enforces read-only dry-runs on automated cron triggers and manual defaults, and exercises `scripts/upstream_sync.py` drift detection, reconcile dry-run, local branch replay, and branch hygiene in isolated `/tmp` git repositories.

## Sub-features

- `us-workflow-cron-guard` parses `.github/workflows/upstream-sync.yml` and verifies `workflow_dispatch.inputs.dry_run.default` is `true` and `DRY_RUN` evaluates truthy on scheduled cron events.
- `us-detect-drift-offline` builds synthetic upstream `agystack` and `pstack` git repositories inside `/tmp` and runs `scripts/upstream_sync.py detect-drift --json --fail-on-drift`.
- `us-reconcile-dryrun-and-idempotency` proves `reconcile --dry-run --json` leaves `HEAD` and `.agystack-sync/manifest.json` untouched, while live local `reconcile` drops absorbed ports, preserves local commits, and is idempotent on rerun.
- `us-branch-hygiene` confirms `verify-branch-hygiene` rejects fork-only infrastructure paths and accepts clean upstream port branches.

## How to get to it (user POV)

- Trigger `Upstream Sync` manually from GitHub Actions (`workflow_dispatch`, defaulting `dry_run` to `true`, or explicitly setting `dry_run: false`).
- Run `uv run python scripts/upstream_sync.py detect-drift --manifest .agystack-sync/manifest.json --json` locally.
- Run `uv run python scripts/upstream_sync.py reconcile --manifest .agystack-sync/manifest.json --dry-run` before applying upstream commits.
- Run `uv run python scripts/upstream_sync.py verify-branch-hygiene --upstream-ref upstream/main` before opening an upstream PR.

## Driving it with verify_agystack.py

Preconditions

- `verify_agystack.py launch --run-id <id>` and `verify_agystack.py doctor --run-id <id>` completed cleanly.

- **Drive upstream-sync-dryrun.** Execute `uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py drive --run-id <id> upstream-sync-dryrun`. Exit code is `0` and `<evidence-dir>/upstream-sync-dryrun/proof.json` is written.
- **Inspect workflow cron hardening.** Reads `.github/workflows/upstream-sync.yml` directly and asserts `default: true` under `workflow_dispatch.inputs.dry_run` and `github.event_name == 'schedule' || inputs.dry_run != false` in `env.DRY_RUN`.
- **Exercise offline drift, dry-run, and reconcile.** Runs `upstream_sync.py detect-drift`, `reconcile --dry-run`, `reconcile`, second-pass `reconcile`, and `verify-branch-hygiene` inside `/tmp/verify-agystack-<id>/drive-upstream-sync-dryrun` with zero network attempts.

## Gotchas

- Never run `upstream_sync.py detect-drift` without `--pstack-repo` inside an offline sandbox unless a `pstack` remote is configured locally; otherwise `upstream_sync.py` attempts `git clone` against `pstack_upstream`.
- Running `reconcile` without `--dry-run` on a dirty worktree raises `SyncError`; synthetic fixtures must commit all files before calling `reconcile`.
- Reconciling absorbed ports relies on exact `Upstream-Pstack-Commit` or `Upstream-Pstack-PR` trailers matching upstream commits.
- `scripts/upstream_sync.py` is cross-linked with `formal/upstream-sync/UpstreamSync.tla`; edits to modeled functions require updating `formal/traceability.json` with a valid `--formal-proof`.
