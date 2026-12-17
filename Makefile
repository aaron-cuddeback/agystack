.PHONY: test test-statechart test-statechart-fuzz test-formal lint typecheck doctor package-check check-manifests verify ci clean

test:
	uv run pytest -v --timeout=60 tests/
	cd skills/poteto-mode/scripts && bun test

test-statechart:
	unset TLA2TOOLS; \
	fuzz_test=""; \
	if [ "$${STATECHART_FUZZ:-0}" = "1" ]; then \
		fuzz_test="skills/statechart/scripts/test/config-fuzz.test.ts"; \
	fi; \
	node --test \
		skills/statechart/scripts/test/pipeline.test.ts \
		skills/statechart/scripts/test/messages.test.ts \
		skills/statechart/scripts/test/chart.test.ts \
		skills/statechart/scripts/test/cli.test.ts \
		$${fuzz_test} \
		skills/statechart/scripts/test/corpus.test.ts \
		skills/statechart/scripts/test/plain-tlc.test.ts \
		skills/statechart/scripts/test/tlc-out.test.ts \
		skills/statechart/scripts/test/lean-deps.test.ts \
		skills/statechart/scripts/test/lean-steps.test.ts \
		skills/statechart/scripts/test/lean-view.test.ts \
		skills/statechart/scripts/test/lean-cli.test.ts \
		skills/statechart/scripts/test/lean-live.test.ts

test-statechart-fuzz:
	node --test skills/statechart/scripts/test/config-fuzz.test.ts

test-formal:
	PATH="$(CURDIR)/.venv/bin:$$PATH" sh formal/mailbox/check.sh
	PATH="$(CURDIR)/.venv/bin:$$PATH" sh formal/upstream-sync/check.sh
	uv run python formal/lib/check_statecharts.py --check
	uv run python tools/guardrails/formal_runner/sync_runners.py --target-root . --check

lint:
	uv run ruff check .
	bash -n scripts/package-plugin.sh skills/poteto-mode/scripts/worktree-audit.sh skills/show-me-your-work/scripts/log.sh
	sh -n formal/lib/tlc.sh tools/guardrails/formal_runner/tlc.sh formal/mailbox/check.sh formal/upstream-sync/check.sh .githooks/pre-commit
	@if command -v shellcheck >/dev/null 2>&1; then \
		shellcheck -S warning scripts/package-plugin.sh skills/poteto-mode/scripts/worktree-audit.sh skills/show-me-your-work/scripts/log.sh formal/lib/tlc.sh tools/guardrails/formal_runner/tlc.sh formal/mailbox/check.sh formal/upstream-sync/check.sh; \
	else \
		echo "WARNING: shellcheck not found on PATH; skipping shellcheck."; \
	fi

typecheck:
	cd skills/poteto-mode/scripts && bun run typecheck

doctor:
	uv run python skills/setup-agystack/scripts/setup_runtime.py --doctor

package-check:
	@if command -v agy >/dev/null 2>&1; then \
		bash scripts/package-plugin.sh --test; \
	else \
		bash scripts/package-plugin.sh --test --allow-missing-agy --exception-id EXC-AGY-001; \
	fi

check-manifests:
	uv run python scripts/check_upstream_purity.py --fail-on-skip
	uv run python scripts/verification_manifest.py --check

verify:
	@run_id="local-$$(date -u +%Y%m%d%H%M%S)-$$$$"; \
	ev_dir="/tmp/verify-agystack-evidence-$${run_id}"; \
	uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py launch --run-id "$${run_id}" --evidence-dir "$${ev_dir}"; \
	status=0; \
	uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py doctor --run-id "$${run_id}" && \
	uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py drive --run-id "$${run_id}" all || status=$$?; \
	uv run python .agents/skills/verify-agystack/scripts/verify_agystack.py cleanup --run-id "$${run_id}" --evidence-dir "$${ev_dir}"; \
	exit $$status

ci: lint typecheck doctor test test-formal package-check check-manifests

clean:
	rm -rf .pytest_cache .ruff_cache __pycache__ *.egg-info dist build
