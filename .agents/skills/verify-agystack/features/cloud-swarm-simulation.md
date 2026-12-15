# Cloud Swarm Simulation

Cloud Swarm Simulation verifies offline end-to-end Cloud Run swarm orchestration via `skills/cloud-swarm/scripts/simulate_cloud_swarm.py`, `cloud_dispatch.py --dry-run` manifest staging, `manifest_generator.py`, `result_harvester.py`, and `StorageMessenger` mailbox question/reply and CAS-protected steer round-trips against fake GCS storage.

## Sub-features

- `cs-simulate-offline` runs `simulate_cloud_swarm.py --skip-live-probe --tasks 3` inside a scratch working directory with `STORAGE_MESSENGER_LOCAL_DIR` pointed to scratch storage so zero network calls occur and `.slices/` stays out of the git tree.
- `cs-mailbox-roundtrip` drives `StorageMessenger` against an in-memory fake GCS client supporting `if_generation_match=0` and `PreconditionFailed`, verifying question/reply, steer CAS retry on conflict, and pending question cleanup.
- `cs-dispatch-and-harvest` runs `cloud_dispatch.py --dry-run`, `manifest_generator.py slices`, and `result_harvester.harvest_candidate_patches` on scratch fixtures.

## How to get to it (user POV)

- Run `uv run python skills/cloud-swarm/scripts/simulate_cloud_swarm.py --skip-live-probe --tasks 3` from a temporary directory to validate the local swarm pipeline.
- Run `uv run python skills/cloud-swarm/scripts/cloud_dispatch.py --dry-run --manifest <manifest.json> --repo <url> --project <id> --session <sid>` to inspect a Cloud Run Job dispatch plan.
- Run `uv run python skills/cloud-swarm/scripts/steer_cloud_task.py --task 0 --instruction "<text>" --session <sid>` to deliver a steering message.

## Driving it with verify_agystack.py

Preconditions

- `verify_agystack.py launch --run-id <id>` and `verify_agystack.py doctor --run-id <id>` completed cleanly.

- **Drive cloud-swarm-simulation.** Execute `uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py drive --run-id <id> cloud-swarm-simulation`. Exit code is `0` and `<evidence-dir>/cloud-swarm-simulation/proof.json` is written.
- **Run full 3-task simulation offline.** Sets `STORAGE_MESSENGER_LOCAL_DIR` and executes `simulate_cloud_swarm.py` inside `<scratch>/drive-cloud-swarm-simulation`, verifying `PASS` status across all tasks and validating harvested `score.json` payloads.
- **Verify StorageMessenger CAS and dry-run dispatch.** Confirms `send_steer` retries on simulated `PreconditionFailed`, `wait_for_reply` returns exact orchestrator replies, `cloud_dispatch.py --dry-run` renders valid job env vars, and `network_attempts == 0`.

## Gotchas

- `simulate_cloud_swarm.py` writes `.slices/harvested_scores.json` relative to the current working directory; running it from the repository root leaves untracked artifacts unless run inside a temporary cwd.
- Calling `StorageMessenger` without `STORAGE_MESSENGER_LOCAL_DIR`, `local_dir`, or `storage_client` attempts `google.cloud.storage.Client()` credential lookup when `google-cloud-storage` is installed.
- `skills/cloud-swarm/scripts/storage_messenger.py` is cross-linked with `formal/mailbox/MailboxProtocol.tla`; edits to modeled methods require updating `formal/traceability.json` with a valid `--formal-proof`.
