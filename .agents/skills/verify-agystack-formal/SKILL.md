---
name: verify-agystack-formal
description: Formal TLA+ model checking, non-vacuity mutation verification, deterministic statechart freshness checks, and trace conformance for agystack protocols.
---
# Verify agystack Formal Models

Run the `mailbox` and `upstream-sync` TLA+ models, non-vacuity mutation checks, real-implementation TLC trace conformance, and deterministic statechart freshness checks via `make test-formal` or directly with `FORMAL_PROOF_DIR` set:

```bash
export FORMAL_PROOF_DIR="/tmp/agystack-formal-proofs"
sh formal/mailbox/check.sh
sh formal/upstream-sync/check.sh
uv run python formal/lib/check_statecharts.py --check
uv run python scripts/verification_manifest.py --check
```

Use `/statechart` or `uv run python formal/lib/check_statecharts.py --write` to regenerate committed `statechart.md` artifacts when a model or `view.mjs` changes.

## Coverage Map

| Model | Spec | Modeled source modules | Safety invariants | Liveness property |
| --- | --- | --- | --- | --- |
| `mailbox` | `formal/mailbox/MailboxProtocol.tla` | `skills/cloud-swarm/scripts/storage_messenger.py` | `SteerSeqUnique`, `ReplyTargetsQuestion`, `NoLostAckedSteer`, `NoQuestionOverwrite` | `ReplyEventuallyAcked` |
| `upstream-sync` | `formal/upstream-sync/UpstreamSync.tla` | `scripts/upstream_sync.py` | `ForkOnlyPreserved`, `MultiTrailerKeptUnlessAllAbsorbed`, `AncestorGuardEnforced`, `DryRunReadOnly`, `NoStrandedTempBranch`, `CleanRollbackOnFailure` | `ReconcileCompletesCleanly` |

## Contract, Bounds, and Drift Detection

- `mailbox` has zero open protocol bugs: `MailboxProtocol-mut-no-cas.cfg` (`SteerSeqUnique`), `MailboxProtocol-mut-early-ack.cfg` (`NoLostAckedSteer`), and `MailboxProtocol-mut-q-overwrite.cfg` (`NoQuestionOverwrite`) are non-vacuity mutation checks proving each invariant breaks when its corresponding guard is disabled.
- `upstream-sync` proves non-vacuity across `UpstreamSync-mut-fork-only.cfg` (`ForkOnlyPreserved`), `UpstreamSync-mut-partial-multi.cfg` (`MultiTrailerKeptUnlessAllAbsorbed`), `UpstreamSync-mut-ancestor.cfg` (`AncestorGuardEnforced`), `UpstreamSync-mut-dry-run.cfg` (`DryRunReadOnly`), `UpstreamSync-mut-rollback.cfg` (`CleanRollbackOnFailure`), and `UpstreamSync-mut-temp-branch.cfg` (`NoStrandedTempBranch`).
- `formal/mailbox/trace_conformance_test.py` drives real `StorageMessenger` methods against an in-memory GCS client enforcing `if_generation_match=0` on pending steers and questions, crash-before-apply redelivery, apply-then-ack suppression, and restart-with-failing-`list_blobs` question CAS retry against `MailboxProtocol.tla`.
- `formal/upstream-sync/trace_conformance_test.py` drives real `upstream_sync.reconcile()` on temporary git repositories across happy rebuild classification, dry-run invariance, non-ancestor rejection, cherry-pick conflict rollback, and `pre-commit` manifest-commit failure rollback against `UpstreamSync.tla`.
- Bounded `mailbox` parameters stay finite (`MaxQ = 2`, `MaxS = 2`, `MaxRestarts = 1`, with `MailboxProtocol-chart.cfg` bounded at `MaxQ = 1`, `MaxS = 1`, `MaxRestarts = 1` for `/statechart`). Live Google Cloud Storage REST calls, Cloud Run execution, and remote git pushes remain outside the model boundary.
- `formal/lib/check_statecharts.py --check` discovers every model in `formal/traceability.json`, runs `skills/statechart/scripts/statechart` with verified `tla2tools-1.7.4.jar`, asserts `chart.mmd` emission, and checks `formal/<model>/statechart.md` byte-for-byte.
- `formal/traceability.json` pins LF SHA-256 digests of every modeled Python AST symbol in `skills/cloud-swarm/scripts/storage_messenger.py` and `scripts/upstream_sync.py` and cross-links with `.agents/skills/verify-agystack/coverage-manifest.json`.
- When `FORMAL_PROOF_DIR` is an absolute non-symlink directory and `check.sh` finishes `PASS`, each model writes `${FORMAL_PROOF_DIR}/<model>.proof.json` atomically with `kind == "formal-check"`, `model == "<model>"`, `status == "PASS"`, `head_sha == git rev-parse HEAD`, `clean_worktree == true`, and positive integer counters `tlc_holds_passed`, `mutation_checks_passed`, and `trace_checks_passed`.
- After editing any modeled function, commit that tree, re-run the affected `formal/<model>/check.sh` with `FORMAL_PROOF_DIR` set and `verify_agystack.py drive --run-id <id> <feature>` at that HEAD, update specs and `statechart.md` via `formal/lib/check_statecharts.py --write` if the protocol changed, and run `uv run python scripts/verification_manifest.py --update` with repeatable `--proof` and `--formal-proof` flags on a clean worktree.
