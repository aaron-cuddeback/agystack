# Purity Gate

Purity Gate checks that ported `pstack` base hashes match `.agystack-sync/pstack_base_hashes.json`, pstack-origin skills stay unmodified without `Upstream-Pstack-Commit` trailers, markdown docs remain clean of legacy tokens and unallowlisted tools, `--fail-on-skip` rejects skipped checks, and `scripts/verification_manifest.py` passes its synthetic-repository red-team suite.

## Sub-features

- `pg-clean-head-strict` runs `scripts/check_upstream_purity.py --fail-on-skip --json` against the working tree and confirms all five purity checks report `pass`.
- `pg-skip-fails-closed` verifies `--base-ref 0000000000000000000000000000000000000000` exits `0` without `--fail-on-skip` and exits `1` with `--fail-on-skip`.
- `pg-historical-violation-caught` verifies `--target-ref be6e9e5 --json` catches historical tool allowlist and model prose violations and exits `1`.
- `pg-manifest-redteam` runs `tests/test_verification_manifest.py` against disposable temporary repositories to verify proof validation and rollback guarantees without self-referential repo checks.

## How to get to it (user POV)

- Run `uv run python scripts/check_upstream_purity.py --fail-on-skip` from the repository root.
- Run `uv run python scripts/check_upstream_purity.py --target-ref <sha> --json` to audit a specific commit.
- Run `uv run python scripts/verification_manifest.py --check` at the top-level CI or `Makefile` boundary to verify committed manifest hashes.

## Driving it with verify_agystack.py

Preconditions

- `verify_agystack.py launch --run-id <id>` and `verify_agystack.py doctor --run-id <id>` completed on a full-history clone (`is-shallow-repository == false`).

- **Drive purity-gate.** Execute `uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py drive --run-id <id> purity-gate`. Exit code is `0` and `<evidence-dir>/purity-gate/proof.json` is written.
- **Assert strict no-skip pass.** The driver runs `scripts/check_upstream_purity.py --fail-on-skip --json`, asserting exit `0`, `"ok": true`, and zero `skip` or `fail` checks.
- **Assert skip escalation and historical failure.** The driver checks `--base-ref 0000000000000000000000000000000000000000` (exit `0` default, exit `1` with `--fail-on-skip`) and `--target-ref be6e9e5 --json` (exit `1`, `ok == false`).
- **Run synthetic manifest proof-gate tests.** The driver executes `pytest -v tests/test_verification_manifest.py` offline and rolls its test outcomes into `verdict`.

## Gotchas

- Shallow clones (`git clone --depth 1`) cause `fork_pollution_guard` to return `skip`, which `--fail-on-skip` intentionally treats as an error.
- Running `scripts/verification_manifest.py --check` on the live repo inside a `purity-gate` drive would create a bootstrap cycle whenever `check_upstream_purity.py` or `verification_manifest.py` is edited; keep live manifest checks at top-level CI and `make check-manifests`.
- Commit `be6e9e5` must exist in local git history; `doctor` fails fast on shallow checkouts.
