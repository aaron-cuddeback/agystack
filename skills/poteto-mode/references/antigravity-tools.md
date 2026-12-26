# Antigravity tool, model, and path map

agystack is built natively for Google Antigravity. Use standard Antigravity primitives for all agent actions.

## Surface Precedence Hierarchy

Always operate on the most direct, authoritative surface for the task:

1. **Filesystem Tools (`view_file`, `grep_search`, `find_by_name`)**: Authoritative ground truth for local code, configs, AST, tests, repo documentation, uncommitted edits, unpushed commits, non-default branches, and worktrees. When an optional read-only remote code-intelligence MCP indexing pushed commits is connected, the checkout is clean on the default branch, and `HEAD` matches both the remote default branch and the indexed commit, you may start orientation, callers, history, or risk there as an advisory hint; always verify cited lines with Filesystem Tools before editing or asserting behavior, and run complete local filesystem searches whenever exhaustive caller or impact coverage is required (never treat an index as proof of absence). Degrade silently when absent, stale, or unindexed.
2. **CLI / Runtime Tools (`run_command`)**: Test suites, API endpoints, build/server logs, process lifecycles, and exit codes.
3. **Browser Tools (`browser_subagent` / Chrome DevTools MCP)**: Strictly for live UI interaction, DOM layout, CSS styles, user events, and rendered visual screenshots.

## Tools

| Cursor / pstack legacy | Antigravity Native Tool & Argument |
| --- | --- |
| `Task` tool | `invoke_subagent` taking a `Subagents` array of entry objects (each entry carries `TypeName`, `Role`, `Prompt`, `Model`, `Workspace`) |
| `subagent_type: generalPurpose` | `TypeName: "self"` (clone of parent context and capabilities) |
| `subagent_type: "poteto-agent"` | `TypeName: "poteto-agent"` (fall back to `TypeName: "self"` when `poteto-agent` is not registered on the host) |
| `subagent_type: "Comment Sicko"` | `TypeName: "comment-sicko"` (fall back to `TypeName: "research"` or `TypeName: "self"` when `comment-sicko` is not registered on the host) |
| `readonly: true` exploration | `TypeName: "research"` (read-only search, view, grep, and web tools) |
| `readonly: false` general work | `TypeName: "self"` or `TypeName: "poteto-agent"` (use `TypeName: "self"` when `poteto-agent` is absent) |
| `run_in_background: true` | Default. Antigravity subagents and background commands run concurrently |
| Subagent workspace isolation | `Workspace: "branch"` (isolated git branch or worktree), `Workspace: "share"`, or explicit temporary `git worktree` checkouts with `Workspace: "inherit"` when the host blocks `Workspace: "branch"` |
| `environment: "local"` | `Workspace: "inherit"` (default parent workspace) |
| Worker iteration / message passing | `send_message` with `Recipient` and `Message` |
| Parallel fan-out (Local N <= 8) | Multiple concurrent entries in `invoke_subagent` `Subagents` array (see Local fan-out) |
| Deterministic scripted sweeps | Dynamic Workflows (`/run-workflow`, `run_workflow` with `parallel()` / `pipeline()`, available only where Dynamic Workflows are enabled) |
| Parallel fan-out (Cloud N > 8) | `python3 "$(find ~/.gemini/config/plugins/agystack ~/.gemini/skills .agents/plugins/agystack .agents/skills skills/cloud-swarm/scripts -name "cloud_dispatch.py" 2>/dev/null | head -1)" --manifest <manifest-json> --parallelism 16 --confirm-cloud-cost` |
| Cloud container worker | `python skills/cloud-swarm/scripts/cloud_worker.py` entrypoint in Cloud Run |
| `AskQuestion` | `ask_question` tool for interactive questions |
| Background Wake / Scheduling | `create_trigger` (`schedule_type: "one_off"` with `fire_time`, or `"cron"` with `cron_expression`) and `delete_trigger` where offline OAuth is available, or native reactive wakeup plus async `run_command` (`sleep 300`, `IsDaemon: false`) timer without `create_trigger` in ephemeral cloud devboxes |
| Background processes | `run_command` (async) + `manage_task` (`list`, `status`, `send_input`, `kill`) strictly for background OS processes |
| Subagent lifecycle management | `manage_subagents` with `Action: "list"`, `"kill"`, or `"kill_all"` |
| `/deslop` | Bundled natively in this plugin under `skills/deslop/SKILL.md` |
| Visual parity / UI diffs | `generate_image` / visual diffs / artifact carousels (`<!-- slide -->`) |
| Performance traces / Benchmarks | Profiling capture (`cpuprofile`, `trace`, heap snapshot) via `run_command` + `perf_report.md` |
| Scratch / temporary storage | `<appDataDir>/brain/<conversation-id>/scratch/` |
| Plans / Design documents / RFCs | Antigravity Artifacts: `<appDataDir>/brain/<conversation-id>/implementation_plan.md` |
| Verification receipts / Walkthroughs | Antigravity Artifacts: `<appDataDir>/brain/<conversation-id>/walkthrough.md` |

> [!NOTE]
> **Tool Differentiation.** `manage_subagents` manages AI subagent lifecycles (`invoke_subagent` instances), whereas `manage_task` controls background `run_command` OS processes (`list`, `status`, `send_input`, `kill`) strictly and never cancels triggers or subagents.

> [!WARNING]
> **Remote-VM CLI OAuth.** Before running a CLI OAuth login on a remote VM that redirects to `localhost`, warn the user upfront that the browser will show "connection refused" after approval and instruct them to copy the full address-bar URL back into the prompt.

## Sandbox & GitHub Permission Recovery

When operating in enterprise environments with policy sandboxes, commands interact with explicit security boundaries and permission tiers.

### Antigravity `permissioned-github` Grant Schema

- **Read permissions:** `git.read`, `gh.read`
- **Write / mutation permissions:** `git.update`, `git.create`, `gh.create`, `gh.update`
- **Destructive permissions:** `git.delete`, `gh.delete`

### Recovery Invariant

When a command encounters exit code 126/127 or sandbox permission denial (`PermissionDenied`, `EACCES`, `operation not permitted by sandbox policy`):
1. **Never apologize or retry the identical command in a loop.** Policy blocks do not resolve with repeated attempts.
2. **Check if the query is investigatory and can be satisfied via native read tools.** Read-only queries against repository contents, code symbols, files, or commit logs can be satisfied using native filesystem tools (`view_file`, `find_by_name`, `grep_search`).
3. **If external mutation is required, explain the exact required permission grant or present the command.** Explicitly state the missing grant under `permissioned-github` (e.g. `gh.create` or `git.update`) or present the exact command for the human operator to run directly on the host.
4. **Fail fast on HTTP 403 from forge check-status endpoints.** On the first `HTTP 403` authorization denial from commit check-status endpoints, stop polling that endpoint, switch immediately to workflow-run and review-thread queries or `watch-pr`, and record external app checks as unobservable.

## Local fan-out

For 8 or fewer independent parallel workers, verification lanes, or candidate races, use a local `invoke_subagent` fan-out rather than spinning up cloud infrastructure.

### Routing Table

| Need | Use |
| --- | --- |
| 8 or fewer independent workers, verification lanes | Local fan-out (`invoke_subagent`, multiple parallel calls in one turn) |
| Deterministic scripted sweeps across files/packages or staged reviewer-fixer loops | Dynamic Workflows (`/run-workflow`, `run_workflow` with `parallel()` / `pipeline()`, available only where Dynamic Workflows are enabled) |
| Workers that talk to each other on a shared message board | Native `/swarm` (all plans, opt-in; never invoke unprompted outside `/swarm`) |
| More than 8 workers, headless, patch harvest from GCS | `/cloud-swarm` (Cloud Run) |

### Recipe

1. **Batch Spawn.** Dispatch all workers in one turn via `invoke_subagent` passing the `Subagents` array of entry objects with `TypeName: "poteto-agent"` (fall back to `TypeName: "self"` when `poteto-agent` is not registered on the host, or `TypeName: "research"` for read-only work), `Role: "Worker (<slice>)"`, `Workspace: "branch"`, and the model resolved from `swarm workers` in `.agents/plugins/agystack/agystack-models.md`, `~/.gemini/config/plugins/agystack/agystack-models.md`, or `~/.gemini/skills/` fallbacks (default `flash`). When the host blocks `Workspace: "branch"` (such as cloud devboxes), create one explicit temporary `git worktree` checkout per concurrent writer and spawn each worker with `Workspace: "inherit"` pointed at its assigned worktree path.
2. **Standalone Brief, SHAs, and Measurement Method.** Give each writing worker its own writable workspace (`Workspace: "branch"`, or an explicit temporary `git worktree` checkout with `Workspace: "inherit"` when `Workspace: "branch"` is blocked). When concurrent local worktrees equal or exceed host CPU cores (`W >= nproc`), instruct workers to run targeted single-process test runs (`pytest -n 0`) per worktree instead of nested `-n auto` to prevent CPU oversubscription. Apply **memory-aware local fan-out partitioning**: keep lightweight read-only/search readers (`TypeName: "research"`) parallel, while partitioning or serializing heavy memory-bound workers (JVM/TLC model checks, full test suites, static analyzers, native builds) so combined RSS stays safely below container RAM limits. Every brief stands alone with goal, scope, exact slice or race arm, verification command, and report format (`PASS`, `ISSUES`, or `BLOCKED` with evidence). A worker proving a defect lists every provable issue, not only the first. When workers verify or measure commits, name the exact SHAs in each brief, and for measurements also name the method, including sample count, what one sample is, and execution order. Require every worker to echo both in its `send_message` result.
3. **Mandatory Reporting Contract.** In each worker's prompt, provide `{PARENT_CONVERSATION_ID}` and mandate that upon completing work and verification, the worker MUST invoke `send_message` with `Recipient: "{PARENT_CONVERSATION_ID}"` and its findings and status.
4. **Reactive Watchdog Protocol.** Arm any `create_trigger` watchdog (or a background `run_command` `sleep 300` timer where offline OAuth is unavailable), yield immediately with a brief non-empty status sentence and ZERO tool calls (`tool_calls: []`), and cancel active watchdogs once all workers report. Follow [Subagent Lifecycle & Cancellation Safeguards](#subagent-lifecycle--cancellation-safeguards) for the full wakeup, timeout diagnosis, and `manage_task` vs `manage_subagents` rules.
5. **Aggregation, `N-1` Dropout Rule, and Echo Gate.**
   - If a worker drops out or fails to report before the watchdog deadline (`manage_subagents(Action: "list")`), proceed with `N-1` and record the dropout explicitly.
   - Drop any result that omits the exact SHAs or measurement method named in its brief, and respawn that worker once. After a second miss, record a gap. A gap never counts as a pass.
   - For coverage sweeps, every required slice needs a result. For races, apply the selection rule declared up front (`first pass`, `rank all`, or `best-of`), verify winning candidates sequentially, and never paste raw worker dumps or bulk-merge candidate diffs.

## Parallel Cloud Agent Execution (Cloud Run Runtime)

When running massive swarms (N > 8) or when Cloud Run runtime is configured, agystack uses Google Cloud Run Jobs for serverless parallel execution.

### Runtime Profile and Cost Model

- **On-Demand Batch Runner Only:** Cloud Run does not run continuously and is never an always-on server. Containers spin up strictly on demand.
- **Zero Idle Cost:** Costs $0 when idle. Charges apply only to active container execution seconds during a swarm job.
- **Local Daily Work:** Daily tasks (pair programming, routine edits, bug fixes, refactoring, code reviews via `/interrogate`, and local subagents) always run locally on your machine.
- **Explicit Swarm Trigger:** Cloud Run only spins up containers when you explicitly trigger `/cloud-swarm` (or ask to swarm a task across many parallel workers).

### Architecture

1. **Coordinator:** Generates task briefs into a JSON manifest and invokes `cloud_dispatch.py` via dynamic discovery.
2. **Cloud Run Job:** Spawns up to 100+ container tasks concurrently across Google Cloud compute.
3. **Container Instances:** Each instance executes `cloud_worker.py`, index-matched to its `CLOUD_RUN_TASK_INDEX`.
4. **Zero-Push Patch Delivery:** Worker clones, executes task, uploads score.json and patch.diff if verified PASS under zero-push architecture.
5. **Aggregation:** The dispatcher aggregates container logs and outputs a structured execution report.

### Runtime Configuration (`agystack-runtime.json`)

Saved at `~/.gemini/config/plugins/agystack/agystack-runtime.json`, `~/.gemini/skills/agystack/agystack-runtime.json`, or `.agents/plugins/agystack/agystack-runtime.json`:

```json
{
  "runtime": "cloud-run",
  "project_id": "my-gcp-project",
  "region": "us-central1",
  "job_name": "agystack-swarm-worker",
  "image": "us-central1-docker.pkg.dev/my-gcp-project/agystack/worker:latest",
  "parallelism": 16,
  "model": "gemini-helium"
}
```

(`"model"` defaults to `"gemini-helium"` or the configured `swarm workers` entry in `agystack-models.md`.)

### Credentials & Security

- `GH_TOKEN`: **Never** forward local VM `gh auth token` or plaintext `GH_TOKEN` into Cloud Run Job `--update-env-vars`. Require a GCP Secret Manager `secretKeyRef` (`agystack-gh-token` via `--set-secrets GH_TOKEN=agystack-gh-token:latest` or `secrets.GH_TOKEN` in `agystack-runtime.json`), or use zero-token GCS source-bundle staging (`--source-bundle-gcs`). Plaintext credentials in `agystack-runtime.json` are rejected.
- `GEMINI_API_KEY`: Used only in `--no-vertex` (AI Studio) mode, preferring GCP Secret Manager `secretKeyRef`; omitted entirely in Vertex AI mode (`auth_mode: "vertex"`).
- Remote-env GCP auth: When `CLOUDSDK_AUTH_ACCESS_TOKEN` or `CLOUDSDK_AUTH_ACCESS_TOKEN_FILE` is active, pass `--billing-project=<PROJECT>` on project-scoped `gcloud` commands and `X-Goog-User-Project: <PROJECT>` on direct GCP REST requests.
- Remote-devbox IAM identity-token limit: Ephemeral remote-devbox access tokens cannot mint Cloud Run OIDC identity tokens (`iamcredentials.googleapis.com` / `gcloud auth print-identity-token`); use Cloud Run Jobs execution APIs or IAM-authenticated service callers rather than assuming OIDC ID tokens exist in devboxes.
- Cloud admission & cost guardrails: Live remote dispatch requires `--confirm-cloud-cost` (or `AGYSTACK_CONFIRM_CLOUD_COST=1`), repo policy `.agystack-cloud-policy.json` (`"cloud_swarm_allowed": true`), and hard task caps.
- Ephemeral cloud-VM credentials: Remote cloud devboxes reset `$HOME` across fresh sessions. Cloud-VM hooks and CLIs should prefer saved environment secrets over home-directory credential files and be verified live with an isolated empty `HOME`.
- Rotating saved Antigravity credentials: Never re-emit `<credential-card>` with an `env-var` name that is already saved, because the UI rejects duplicate names. Direct the user to update the existing entry in **Settings > Credentials** instead.
- All tokens, token files, and `Authorization` headers are redacted from dry-run displays, diagnostics, and error logs.

## Antigravity Native Artifacts

Antigravity stores native artifacts under `<appDataDir>/brain/<conversation-id>/`.

**Path binding:**
- `<appDataDir>` binds to the environment's `App Data Directory` (for example `~/.gemini/antigravity` in AGY 2.0, `~/.gemini/antigravity-ide` in IDE, or `~/.gemini/jetski` on cloud devboxes).
- `<conversation-id>` binds to the active `Conversation ID`.
- `<appDataDir>/brain/<conversation-id>/` resolves directly to the session's `Artifact Directory Path`.

Antigravity 2.13.0 introduces a dedicated Scratch Files sidebar section, automatically hiding `<appDataDir>/brain/<conversation-id>/scratch/` (scratch scripts, temporary data files, raw logs) from the primary artifacts list to keep user-facing deliverables clean. It also includes a virtualized data viewer for large tabular artifacts like `decisions.tsv` and `results.tsv`, enabling smooth interactive sorting, filtering, and inspection of execution trails.

Pass `ArtifactMetadata` as an argument to the `write_to_file` tool call when creating or updating artifacts:
`ArtifactMetadata: { Summary: "...", UserFacing: true, RequestFeedback: true|false }`

### Standard Artifact Types

1. **Implementation Plan (`implementation_plan.md`)**:
   - Path: `<appDataDir>/brain/<conversation-id>/implementation_plan.md`
   - Purpose: Detailed design document, component changes (`[MODIFY]`, `[NEW]`, `[DELETE]`), user review items, and verification plan.
   - Metadata: `ArtifactMetadata: { Summary: "...", UserFacing: true, RequestFeedback: true }` when awaiting user approval.
2. **Walkthrough (`walkthrough.md`)**:
   - Path: `<appDataDir>/brain/<conversation-id>/walkthrough.md`
   - Purpose: End-of-task verification proof, changes completed, tests executed, and visual receipts.
3. **Domain Reports & Deliverables**:
   - Investigation reports: `investigation_report.md` or `<subsystem>_investigation.md`
   - Architecture specs & ADRs: `architecture_design.md` or `design_sketch.md`
   - Performance & benchmarks: `perf_report.md` or `hillclimb_report.md`
   - Runtime & trace forensics: `forensics_report.md`
   - Decision trail: `decisions.tsv` paired with a human-readable `decision_trail.md`
   - Multi-phase plans: `multi_phase_plan.md`

### Rich Formatting Capabilities

- **GitHub Alerts**: Use `> [!NOTE]`, `> [!TIP]`, `> [!IMPORTANT]`, `> [!WARNING]`, and `> [!CAUTION]`.
- **Mermaid Diagrams**: Fenced code blocks with `mermaid` language tag for state machines, architectures, and flows.
- **Carousels**: Four backticks with `carousel` language identifier and `<!-- slide -->` separators for side-by-side or sequential comparisons.
- **File Links**: Always use clickable GitHub markdown links with `file://` scheme and basenames (e.g. `[server.ts](file:///path/to/server.ts#L10-L25)`).
- **Media Embedding**: Copy any screenshot, trace plot, or video into `<appDataDir>/brain/<conversation-id>/` first, then embed using `![caption](/absolute/path/to/media.png)`. DOM snapshots, screenshot carousels, and console assertions are the primary verification receipts. Video recording is an optional enhancement for complex motion.
- **LaTeX Math**: Use KaTeX syntax (`\$` for literal dollars, `\(...\)` for inline math, `\[...\]` for display math).

### Chat Pointer Discipline

When creating or updating an artifact:
- **Do NOT dump the full artifact contents in the chat message.**
- Point to the artifact using a markdown link with its basename (`[implementation_plan.md](file:///path)`).
- Provide a crisp, unslopped summary of key decisions, trade-offs, or open questions requiring human input.

## Verification Harness Matrix

Every playbook completion requires concrete proof on the real target surface before declaring done. Never rely on simulated output or self-report.

| Test Surface | Antigravity Tooling & Primitives | Artifact & Evidence Receipt | Key Invariants |
| --- | --- | --- | --- |
| **Automated test suites** | `run_command` (`bun test`, `cargo test`, `pytest`, `vitest`, `go test`) | Embed stdout/stderr exit codes and test run stats in `walkthrough.md` | Run real test runner commands against workspace code; inspect any non-zero skipped count and resolve missing preconditions before claiming local checks match CI. |
| **CLI / TUI interactive** | `run_command` (async background) + `manage_task` (`send_input`, `status`, `kill`) | Capture interactive terminal logs and exit codes in `walkthrough.md` | Verify interactive prompts, ANSI escapes, signals, and exit statuses end-to-end. |
| **Web UI / Browser** | Chrome DevTools MCP (`browser_subagent`) and application feature maps (`.agents/skills/verify-<app>/features/`) | Save DOM snapshots, console logs, and screenshots into `<appDataDir>/brain/<conversation-id>/` | Probe live server over CDP or HTTP; confirm layout, navigation, and console error absence. Generic driver is built-in; leverage comes from the app feature map. |
| **Visual parity** | `generate_image` / visual diffs / screenshot captures | Carousel slides (`carousel` code blocks with `<!-- slide -->`) in `walkthrough.md` | Side-by-side before/after comparison with 0 pixel drift or deliberate design delta. |
| **Performance traces** | Profiling capture (`cpuprofile`, `trace`, `spindump`, heap snapshot) via `run_command` | Dedicated `perf_report.md` artifact with flamegraph/metric delta tables | Measure against baseline; log before/after timing and resource deltas. For stochastic LLM benchmarks, run multi-trial interleaved replicates and include a zero-counter positive control proving telemetry counters fire when work executes. |
| **Verification receipts** | `write_to_file` with `ArtifactMetadata` | `walkthrough.md` artifact at `<appDataDir>/brain/<conversation-id>/walkthrough.md` | Required for all completed multi-step work before handoff. |
| **Caller-path reachability** | AST or integration check in `verify-*.py` / CI | Passing reachability proof asserting new helpers are imported and invoked by production entrypoints | Unit tests on standalone modules do not prove live wiring; verify the real caller path imports and calls every new runtime module. |
| **Remote API & skill mutations** | Connected plugin CLIs (`gh`, `gdrive`) or `save_skill` / `update_skill` | Immediate live readback receipt (PR/commit URL, Drive ID, or `lookup_skill` output) in `walkthrough.md` | After mutating any external API or persisted skill, immediately read back the live target via the same API or skill tool and cite that live receipt rather than relying on local writes or cached success. |

Inspect any non-zero skipped test count before claiming local checks match CI. Resolve missing preconditions, such as shallow git history or absent local dependencies, and re-run the suite when a skip hides unverified paths.

## Models

Antigravity subagents and Dynamic Workflows use model tiers (`inherit`, `pro`, `flash`, `flash_lite`), while `/cloud-swarm` and native `/swarm` accept concrete model identifiers and effort suffixes.

- **Universal `invoke_subagent` tiers:** `inherit` (inherits parent model), `pro` (deep reasoning and architecture), `flash` (fast exploration and generation), and `flash_lite` (lightweight scans).
- **Flagship Antigravity models & effort suffixes:** `agystack-models.md` supports **Gemini 4 Neon** (`gemini-4-neon-{low,medium,high,xhigh}`, 512K context), **Gemini 4 Carbon** (`gemini-4-carbon-{low,medium,high}`), **Gemini Helium** (`gemini-helium-{low,medium,high,xhigh}`, 512K context, default fast execution model on all plans), **Orchestrator** (`gemini-pro-orchestrator`, pairing a frontier planner and fast executor), and paid partner models (`Claude Opus 5.5 (thinking)`, `Claude Sonnet 5.5 (thinking)`). Legacy **Gemini 4 Hydrogen** (`gemini-4-hydrogen-*`), `gemini-4-argon-*`, and `gemini-3.8-flash-*` aliases remain accepted as fallback compatibility aliases.

### Cross-Surface Boundary Translation

Resolve configured `.agents/plugins/agystack/agystack-models.md`, `~/.gemini/config/plugins/agystack/agystack-models.md`, or `~/.gemini/skills/` fallback entries deterministically for any tool boundary via `setup_runtime.py --resolve-models` (`setup_runtime.normalize_model_for_surface`):

```bash
python3 "$(find .agents/plugins/agystack ~/.gemini/config/plugins/agystack ~/.gemini/skills .agents/skills skills/setup-agystack -name setup_runtime.py 2>/dev/null | head -1)" --resolve-models --surface invoke_subagent
```

`--surface` accepts `invoke_subagent`, `cloud_swarm` (strips effort suffixes), or `native_swarm` (keeps exact effort-suffixed IDs). Keep panels diverse across configured entries; one subagent runs per list item.

### Quota / Single-Tier Fallback

If an account only has access to a single model tier (such as Gemini Helium or legacy Gemini 4 Hydrogen) or encounters HTTP 429 `RESOURCE_EXHAUSTED` when spawning a `pro` or `flash` subagent via `invoke_subagent`, fall back immediately to `Model: "inherit"` so all subagents and multi-reviewer panel slots complete on the active session model without dropping coverage.

## Antigravity Slash Commands & Multi-Agent Capabilities

### User-Facing Slash Commands vs Programmatic Tools

Antigravity separates user-facing chat slash commands from programmatic agent tools:
- **User-Facing Slash Commands (`/run-workflow`, `/swarm`, `/boost`, `/teamwork`, `/interrogate`, `/schedule`).** Shortcuts typed by human users in chat; agents recommend them or invoke the underlying programmatic tools.
- **Programmatic Tools (`invoke_subagent`, `run_workflow`, `run_command`, `manage_task`, `create_trigger`, `delete_trigger`, `ask_question`).** Callable agent tools (`run_workflow` only where Dynamic Workflows are enabled, and `create_trigger` where offline OAuth is configured).

| Capability | Plan | Best For | Mechanics |
| --- | --- | --- | --- |
| **Orchestrator** (model mode) | Pro, Ultra, Enterprise | Day-to-day feature, bug fix, and refactor in one conversation | Frontier planner (`Gemini 4 Neon`/`Gemini 4 Carbon`/`Claude Opus 5.5`) plans and reviews; faster executor (`Gemini Helium`/legacy `Gemini 4 Hydrogen`/`Claude Sonnet 5.5`) runs tools and edits. |
| **Subagents (`invoke_subagent`)** | All plans | Focused background delegation (`<= 8` workers, code delegates, review panels) | Passes a `Subagents` object array (`TypeName`, `Role`, `Prompt`, `Model`, `Workspace`); include multiple entries in one `invoke_subagent` call for local fan-out. |
| **Dynamic Workflows (`/run-workflow`, `run_workflow`)** | All plans (where Dynamic Workflows are enabled) | Predictable scripted fan-out across many files/packages or staged reviewer-fixer loops | Agent writes and runs a short Python script using `agent()`, `parallel()`, `pipeline()`, `phase()`, `log()`, JSON `schema`, `workspace`, `model`, and `type_name`. |
| **Swarm (`/swarm`)** | All plans | Broad tasks dividing cleanly across independent files, packages, or tracks with peer coordination | Coordinator splits work across named workers, `@verifier`, and `@monitor` on one shared live message board (`@mentions`). Never invoke the native `swarm` tool unprompted outside `/swarm`. |
| **Cloud Swarm (`/cloud-swarm`)** | GCP / Cloud Run | Headless batch sweeps with `> 8` workers and GCS patch harvesting | On-demand Cloud Run Jobs via `cloud_dispatch.py` and `cloud_worker.py` (`$0` when idle). |
| **Boost (`/boost`)** | Paid plans | Hard rather than broad problems (tough bugs, race conditions, algorithms) | Iterative deep-reasoning pipeline (`Orchestrator` -> `DeepCoder`/`DeepInvestigator`) where workers implement, challenge, fix, and re-verify. |
| **Teamwork (`/teamwork`)** | Paid plans | Long-horizon multi-milestone projects (repo migrations, simulations, formal proofs) | Starts with a Phase 1 scoping interview, then runs `Sentinel`, `Project Orchestrator`, `Workers`, and `Critic`/`Challenger`/`Auditor`/`Success Auditor` gates in `~/teamwork_projects/{PROJECT_NAME}`. |

### Antigravity Python SDK (`google-antigravity`)

For programmatic agent or eval runners built on the `google-antigravity` Python SDK, configure `LocalAgentConfig`, `CapabilitiesConfig`, `SubagentConfig`, `skills_paths` (pointing to this plugin's `skills/` directory), and `BuiltinTools`.

### agystack Skills vs Native Platform Modes

agystack skills (`/interrogate`, `/arena`, `/architect`, `/cloud-swarm`) compose native Antigravity tools (`invoke_subagent`, `run_command`, `create_trigger`, `delete_trigger`, Brain Artifacts, and `run_workflow` where Dynamic Workflows are enabled) across isolated context windows, diverse model tiers, and isolated workspaces (`Workspace: "branch"`, temporary `git worktree` checkouts with `Workspace: "inherit"`, or Cloud Run containers).

## Paths

| Artifact / Config | Antigravity Path |
| --- | --- |
| Role models configuration | `.agents/plugins/agystack/agystack-models.md`, `~/.gemini/config/plugins/agystack/agystack-models.md`, or `~/.gemini/skills/` fallback |
| Runtime execution config | `.agents/plugins/agystack/agystack-runtime.json`, `~/.gemini/config/plugins/agystack/agystack-runtime.json`, or `~/.gemini/skills/` fallback |
| Agent conversation transcripts | `<appDataDir>/brain/<conversation-id>/.system_generated/logs/transcript.jsonl` (discovered across `~/.gemini/antigravity/brain/`, `~/.gemini/antigravity-ide/brain/`, and `~/.gemini/jetski/brain/`; fall back to `.system_generated/tasks/task-*.log`, `decisions.tsv`, and saved `scratch/` receipts or session digests when `transcript.jsonl` is absent on cloud devboxes) |
| Session artifacts | `<appDataDir>/brain/<conversation-id>/` |
| Cloud worker scripts | `skills/cloud-swarm/scripts/` |
| Project-local skills | `.agents/skills/` in the project, or this plugin's `skills/` |
| User global skills | `~/.gemini/skills/`, `~/.gemini/config/skills/`, or `~/.gemini/config/plugins/agystack/skills/` |

### Remote Cloud Devbox Path Ephemerality

- Container paths on remote cloud devboxes (including `<appDataDir>/brain/<conversation-id>/`, `/tmp/*`, and container-local checkouts) are ephemeral and unreachable from the user's workstation once the session ends.
- Persist durable outputs through connected APIs (GitHub commits/PRs via `gh`, Google Drive/Docs via connected workspace plugins) and persist reusable/personal skills via `save_skill` / `update_skill` tracked in the overlay git repo rather than leaving final deliverables solely on container disk.

## Custom agents in this plugin

- `poteto-agent`. Code-writing delegate inside a playbook that reads `poteto-mode` first. Fall back to `TypeName: "self"` when `poteto-agent` is not registered on the host.
- `comment-sicko`. Read-only comment review spawned by `/no-comments`. Fall back to `TypeName: "research"` or `TypeName: "self"` when `comment-sicko` is not registered on the host.

## Subagent Execution Policy

See `rules/AGENTS.md` for delegation thresholds and fan-out requirements. When iterating with an active worker, follow **Iterative Worker Loops vs Fresh Spawns**: use `send_message` for tight sequential adjustments when checkout state is costly to move, and spawn fresh subagents for retries, fix rounds, and phase shifts.

### Subagent Lifecycle & Cancellation Safeguards

- **Reactive Wakeup.** Subagents run in isolated background sessions and resume the coordinator on `send_message` or async background `run_command` completion. Never run busy-wait polling loops (`manage_subagents(list)` every few seconds) or tail child transcripts while waiting.
- **Mechanical Turn Yielding.** Immediately after dispatching local subagents and any watchdog timer, yield the turn by outputting a brief non-empty status sentence with ZERO tool calls (`tool_calls: []`), because empty output text with zero tool calls fails model output validation and emitting any tool call breaks reactive sleep.
- **Global Watchdog Deadline.** Where offline OAuth is available, arm a one-off `create_trigger` watchdog deadline (`schedule_type: "one_off"`, `fire_time` 300 to 600 seconds ahead, `resume_current_conversation: true`) before yielding, and cancel it with `delete_trigger` once all workers report. In ephemeral cloud devboxes lacking offline OAuth, use native reactive `invoke_subagent` wakeup without calling `create_trigger` (this restriction applies strictly to subagent watchdogs and never blocks user `/schedule` trigger requests). Check elapsed wall-clock time on each arriving wakeup, and launch one async background `run_command` OS sleep timer (`sleep 300`, `IsDaemon: false`) for both lone workers and multi-worker fan-outs (`N >= 2`, so an all-stalled fan-out still wakes at 300 seconds instead of hanging indefinitely), canceling it via `manage_task` (`Action: "kill"`) once all subagents report. Keep `manage_task` strictly for background `run_command` OS processes (`list`, `status`, `send_input`, `kill`), never for triggers or subagents.
- **Timeout Diagnosis & State-Aware Inspection.** Call `manage_subagents` (`Action: "list"`) only when the deadline fires or an explicit error occurs. Inspect `state` and `stateDetail` before calling `manage_subagents(kill)`: do not kill a `running` worker whose `stateDetail` shows active tool execution, and when active `running` workers are spared after any deadline check (`create_trigger`, `sleep 300`, or wall-clock check), re-arm the matching deadline (`create_trigger` where offline OAuth is available, or a fresh async `run_command` `sleep 300` timer in ephemeral sessions) before yielding with `tool_calls: []`; leave idle `browser` subagents untouched per host browser rules (never kill `browser` subagents on idle checks). Terminate unresponsive non-browser workers (`error` or `idle` without messaging past the deadline) and proceed with `N-1` partial results. Read child transcripts only for post-mortem diagnostics.
- **Local Verification Before Teardown.** In candidate races (`/arena`, `/cloud-swarm`, local fan-out), verify the winning candidate's patch locally before tearing down surviving runners, and restrict cancellations to phase boundaries.
- **Subagent Context Guard Invariant.** Set `inheritCustomizations: false` on dedicated worker agents (`poteto-agent`, `comment-sicko`) so child contexts stay clear of unrelated global skills and `rules/AGENTS.md`; pass technical specs, signatures, and test commands in the dispatch prompt. When a read-only remote code-intelligence MCP indexing pushed commits is connected and the checkout is clean on the default branch with `HEAD` matching both the remote default branch and the indexed commit, include that advisory MCP hint only in briefs for MCP-capable read-only investigators (`TypeName: "self"` or a read-only `define_subagent` with `enable_mcp_tools: true` and `enable_write_tools: false`, matching `recall` and `why`), never for sandboxed `research` workers lacking MCP access and never as ground truth for local worktree writers.
