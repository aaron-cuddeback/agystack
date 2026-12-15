---
name: verify-agystack-formal
description: Formal TLA+ model checking, non-vacuity mutation verification, and StorageMessenger TLC trace conformance for agystack protocols.
---
# Verify agystack Formal Models

Run the `mailbox` TLA+ model, CAS non-vacuity mutation check, open-bug checks, and real `StorageMessenger` TLC trace conformance via `make test-formal` or directly with `FORMAL_PROOF_DIR` set:

```bash
export FORMAL_PROOF_DIR="/tmp/agystack-formal-proofs"
sh formal/mailbox/check.sh --allow-open-bugs
uv run python scripts/verification_manifest.py --check
```

Use `/statechart` to render or inspect verified TLC state graphs and shortest counterexample traces.

## Coverage Map

| Model | Spec | Modeled source modules | Safety invariants | Liveness property |
| --- | --- | --- | --- | --- |
| `mailbox` | `formal/mailbox/MailboxProtocol.tla` | `skills/cloud-swarm/scripts/storage_messenger.py` | `SteerSeqUnique`, `ReplyTargetsQuestion` | `ReplyEventuallyAcked` |

## Contract, Bounds, and Drift Detection

- `MailboxProtocol-mut-no-cas.cfg` disables steer CAS (`UseSteerCAS = FALSE`) and is proven to violate `SteerSeqUnique`.
- `MailboxProtocol-open-early-ack.cfg` (`NoLostAckedSteer`) and `MailboxProtocol-open-q-overwrite.cfg` (`NoQuestionOverwrite`) capture open protocol gaps in `StorageMessenger` (`EarlyAckBeforeApply = TRUE`, `UseQuestionCAS = FALSE`); running `formal/mailbox/check.sh` without `--allow-open-bugs` exits non-zero until those protocol fixes land.
- `formal/mailbox/trace_conformance_test.py` drives real `StorageMessenger` methods against an in-memory GCS client supporting `if_generation_match` and `PreconditionFailed`, enforcing CAS preconditions on `send_steer` and checking observed traces against `MailboxProtocol.tla` via TLC.
- Bounded parameters stay finite (`MaxQ = 2`, `MaxS = 2`, `MaxRestarts = 1`). Live Google Cloud Storage REST calls, Cloud Run execution, and `gcloud` remain outside the model boundary.
- Refuse any new scheduled triggers, webhooks, or orchestration expansion until `verify-agystack` produces surviving CI evidence.
- `formal/traceability.json` pins LF SHA-256 digests of every modeled Python AST symbol in `skills/cloud-swarm/scripts/storage_messenger.py` and cross-links with `.agents/skills/verify-agystack/coverage-manifest.json`.
- When `FORMAL_PROOF_DIR` is an absolute non-symlink directory and `check.sh` finishes `PASS`, it writes `${FORMAL_PROOF_DIR}/mailbox.proof.json` atomically with `kind == "formal-check"`, `model == "mailbox"`, `status == "PASS"`, `head_sha == git rev-parse HEAD`, and positive integer counters `tlc_holds_passed`, `mutation_checks_passed`, and `trace_checks_passed`.
- After editing any modeled function, commit that tree, re-run `formal/mailbox/check.sh --allow-open-bugs` with `FORMAL_PROOF_DIR` set and `verify_agystack.py drive --run-id <id> cloud-swarm-simulation` at that HEAD, update `MailboxProtocol.tla` if the protocol changed, and run `uv run python scripts/verification_manifest.py --update` with repeatable `--proof` and `--formal-proof` flags on a clean worktree.
