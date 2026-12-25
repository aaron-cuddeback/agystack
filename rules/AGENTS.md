# agystack on Antigravity

For any non-trivial engineering task (bug, feature, refactor, investigation, PR, or autonomous work), read and follow `poteto-mode` first. Skip it for casual chat or an explicit opt-out.

## Subagent Delegation Invariant

Enforce strict separation between coordination and code execution:

1. **Mandatory Subagent Delegation for Code Writes:** Delegate non-trivial code edits to a subagent (`invoke_subagent` with `TypeName: "poteto-agent"` or configured role model) in an isolated context. Keep coordinator prompts technical so child contexts stay clear of prose rules. Existing subagents and environments where nesting is disallowed (`allow_subagents=False`) satisfy this invariant directly.
   - **Non-Trivial Delegation Threshold:**
     - **Trivial edits (coordinator permitted):** <= 50 lines on one file, single flags, `.gitignore`, markdown docs, and `scratch/` scripts.
     - **Non-trivial edits (mandatory delegation to `poteto-agent`):** > 50 lines on one file, multi-file edits, or core business logic changes.
     - **User override:** Explicit user directives ("do this directly", "no subagents") permit coordinator writes.
2. **Mandatory Subagent Fan-Out:** Dispatch concurrent `invoke_subagent` workers for:
   - **Code reviews (`/interrogate`):** Concurrent reviewers across configured tiers (`pro`, `flash`, `inherit`). Never emulate reviewers in-context.
   - **Bakeoffs (`/arena`):** Parallel candidates in isolated workspaces or scratch paths.
   - **Parallel sweeps:** `/run-workflow` where Dynamic Workflows are enabled, local `invoke_subagent` for <= 8 workers, `/cloud-swarm` for > 8 Cloud Run workers, or `/swarm` only when invoked explicitly.
   - **Evals & audits (`/eval`, `/show-me-your-work`):** Blinded candidates and cross-tier decision log audits.
3. **Candidate Integration Invariant.** Never bulk-merge parallel diffs. Evaluate branches in isolation, rank by delta, and graft and verify winners sequentially (`principle-sequence-verifiable-units`).
4. **Subagent Reactive Wakeup and Watchdog Timeout Invariant.** Subagents run asynchronously and resume the coordinator on `send_message` or background `run_command` completion. See [`skills/poteto-mode/references/antigravity-tools.md`](../skills/poteto-mode/references/antigravity-tools.md#subagent-lifecycle--cancellation-safeguards) for full protocol details.
   - **Mechanical Turn Yielding.** After dispatching subagents and any watchdog, yield with a brief non-empty status sentence and ZERO tool calls (`tool_calls: []`).
   - **Continuous Busy-Wait Prohibited.** Never poll `manage_subagents(list)` in a loop or tail child transcripts while waiting.
   - **Watchdog and Ephemeral Wakeup.** Where offline OAuth is available, arm a one-off `create_trigger` deadline (`fire_time` 300-600s ahead, `resume_current_conversation: true`) and cancel it with `delete_trigger` once all workers report. In ephemeral devboxes without offline OAuth, use native reactive `invoke_subagent` wakeup without calling `create_trigger`, checking wall-clock time on arrival or launching one async `run_command` (`sleep 300`, `IsDaemon: false`) timer covering both lone workers and multi-worker fan-outs (`N >= 2`, so an all-stalled fan-out still wakes at 300 seconds instead of hanging indefinitely) and canceled via `manage_task` (`Action: "kill"`).
   - **Timeout Diagnosis.** Run `manage_subagents` (`Action: "list"`) only on deadline expiration or explicit failure. Spare `running` workers whose `stateDetail` shows active tool execution (re-arming the matching deadline, using `create_trigger` where offline OAuth is available or a fresh async `run_command` `sleep 300` timer in ephemeral sessions, before yielding with `tool_calls: []` when sparing active `running` workers after any `create_trigger`, `sleep 300`, or wall-clock deadline check), and leave idle `browser` subagents untouched. Kill unresponsive `error` or `idle` non-browser workers past the deadline and proceed with `N-1` partial results.
   - **Primitive Boundary:** Active heartbeat polling (every 60-120s) applies strictly to external CLI/Cloud Run subprocesses (`run_command`, `cloud_dispatch.py`), NEVER to local Antigravity subagents (`invoke_subagent`).
5. **Planning and Deliverable Artifact Scoping Matrix:**
   - **Interactive State-Changing Playbooks (`Feature`, `Refactoring`, `Multi-phase`):** Require `implementation_plan.md` (`RequestFeedback: true`) before coding and `walkthrough.md` upon completion.
   - **Autonomous & Hillclimb Playbooks (`Autonomous run`, `Hillclimb`, `Swarm`, `/goal`, `/loop`):** Set `RequestFeedback: false` and emit domain deliverables (`decision_trail.md`, `score.json`, `receipts/`).
   - **Read-Only Investigation Playbooks (`Investigation`, `How`, `Why`, `Runtime Forensics`):** Emit `investigation_report.md` with `RequestFeedback: false` (plus temporary logs in `scratch/`).
6. **Cloud Swarm Model Selection:**
   - Default to Tier 1 serverless MaaS models (`gemini-4-neon`, `gemini-4-carbon`, `gemini-4-hydrogen`, `deepseek-v4.1-flash`); gated partner models (`claude-3-opus`, `claude-3-5-sonnet`) require one-time console enablement, and open-weights models require dedicated GPU endpoints.
   - Run `python3 "$(find .agents/plugins/agystack ~/.gemini/config/plugins/agystack ~/.gemini/skills .agents/skills skills/setup-agystack -name setup_runtime.py 2>/dev/null | head -1)" --check-model-garden` and follow [`skills/cloud-swarm/SKILL.md`](../skills/cloud-swarm/SKILL.md) before dispatching Cloud Run swarms.

## Surface Precedence Hierarchy

1. **Filesystem Tools (`view_file`, `grep_search`, `find_by_name`):** Authoritative ground truth for local code, configs, ASTs, tests, docs, uncommitted edits, unpushed commits, non-default branches, and worktrees. When an optional read-only remote code-intelligence MCP indexing pushed commits is connected, the checkout is clean on the default branch, and `HEAD` matches both the remote default branch and the indexed commit, you may query it first as an advisory hint for orientation, callers, history, or risk; always verify cited lines with Filesystem Tools before editing or asserting behavior, and run complete local filesystem searches whenever exhaustive caller or impact coverage is required (never treat an index as proof of absence). Degrade silently when absent, stale, or unindexed.
2. **CLI / Runtime Tools (`run_command`):** Run tests, builds, endpoints, and process checks.
3. **Browser Tools (`browser_subagent`):** Use strictly for live UI interaction, DOM layout, CSS, and visual screenshots.

Per-role models resolve from `.agents/plugins/agystack/agystack-models.md` or `~/.gemini/config/plugins/agystack/agystack-models.md` via `setup_runtime.py --resolve-models`; `/setup-agystack` writes that file.

## Structural Guardrails

| Invariant | Enforcer |
| --- | --- |
| Canonical Antigravity appDataDir and brain-store paths (`antigravity`, `antigravity-ide`, `jetski`) | `tools/guardrails/antigravity_paths.py` and `scripts/check_upstream_purity.py` |
| Windows portability AST checks including `formal/`, `tests/`, and Python 3.11 `st_reparse_tag` fallback | `tools/guardrails/windows_portability_ast.py` and `tools/guardrails/win_compat.py` |
| Dynamic sibling and `tools.guardrails` module eviction in multi-file CLI entrypoints | `tools/guardrails/module_bootstrap.py` and `scripts/check_upstream_purity.py` |
| Redirect-blocking HTTP requests and symlink-safe atomic CI OIDC header minting | `tools/guardrails/http_safe.py`, `tools/guardrails/ci_oidc_upload.py`, and `scripts/check_upstream_purity.py` |
| Upstream purity, formal runner parity, and fresh verification manifests before commit | `.githooks/pre-commit`, `scripts/check_upstream_purity.py`, and `scripts/verification_manifest.py` |

