---
name: setup-agystack
description: Configure models and execution runtime for agystack. Configures Antigravity model tiers per role and calibrated local, Cloud Run, and Spot execution routing.
---

# Setup agystack

Configure model tiers in `~/.gemini/config/plugins/agystack/agystack-models.md` or `.agents/plugins/agystack/agystack-models.md`, and configure Cloud Run settings in `~/.gemini/config/plugins/agystack/agystack-runtime.json`.

## Prerequisites

- `bun` (v1.0+) for PR babysitting (`watch-pr`) and multi-agent orchestration (`orch`). Node.js is not supported.
- `gh` (GitHub CLI) for PR automation and preflight checks.
- `gt` (Graphite CLI, optional) for stacked PRs.
- `google-cloud-storage`, `google-genai`, and `google-cloud-run` (optional Python packages) for GCS storage, preflight probes, and Cloud Run monitoring.

Verify dependencies and hooks via `--doctor`:

```bash
python3 "$(find ~/.gemini/config/plugins/agystack ~/.gemini/skills .agents/plugins/agystack skills/setup-agystack -name "setup_runtime.py" 2>/dev/null | head -1)" --doctor
```

## Steps

### 1. Select execution runtime

Choose the execution runtime for parallel swarms:
- **Local Runtime (Default):** Runs up to 8 concurrent workers via `invoke_subagent` with zero cloud setup.
- **Cloud Run Runtime:** Runs 10 to 100+ isolated container workers via Google Cloud Run Jobs.

Before asking the user to choose Cloud Run, explain these four facts:
1. Cloud Run is an on-demand batch runner that starts containers only when you trigger `/cloud-swarm` or request a large parallel swarm.
2. Cloud Run never runs continuously as an always-on server.
3. Cloud Run costs `$0` when idle.
4. Daily tasks (edits, bug fixes, refactoring, `/interrogate`, and local subagents) always run locally.

If Cloud Run is selected, never print manual commands with placeholders for the user to run. Discover `SETUP_RUNTIME="$(find ~/.gemini/config/plugins/agystack ~/.gemini/skills .agents/plugins/agystack skills/setup-agystack -name "setup_runtime.py" 2>/dev/null | head -1)"` and run each command directly via `python3 "$SETUP_RUNTIME"`.

1. **Verify Quotas and Permissions:**
   - **Google AI Studio (`GEMINI_API_KEY`):** Confirm paid billing (Pay-as-you-go or Tier 1+). Free-tier keys (5 RPM) fail under parallel workers.
   - **Vertex AI Mode:** Confirm `aiplatform.googleapis.com` is enabled and the caller holds `roles/aiplatform.user`. Global-only serverless models (`gemini-helium`, `gemini-4-neon`, `gemini-4-carbon`, legacy `gemini-4-hydrogen`, legacy `gemini-3.8-flash`, and `deepseek-v4.1-flash`) require `locations/global` because regional endpoints return HTTP 404. Before adopting or renaming any model ID, run a live read-only Vertex model-ID probe against `locations/global` with `X-Goog-User-Project` so unverified aliases are never assumed available.
2. **Check Requirements**: Run `python3 "$SETUP_RUNTIME" --check` to verify `gcloud`. In headless or remote-VM sessions where `gcloud` is unauthenticated, sign in with `gcloud auth login --no-browser --update-adc` (or `gcloud auth login --no-launch-browser --update-adc`), warn the user upfront that the `localhost` redirect will show "connection refused", and paste the full address-bar redirect URL back into the prompt. Immediately after headless login completes and before running Vertex AI preflight checks, run `gcloud config set project <PROJECT_ID>` and `gcloud auth application-default set-quota-project <PROJECT_ID>`.
3. **Select Project**: Run `python3 "$SETUP_RUNTIME" --list-projects`, then ask the user which project to use or whether to create a new one.
4. **Provisioning**: Run `python3 "$SETUP_RUNTIME" --project <PROJECT_ID> --auto-provision`, or pass `--create-project <PROJECT_ID>` when creating a new project. Pass `--scripts-dir "$(dirname "$(find ~/.gemini/config/plugins/agystack ~/.gemini/skills .agents/plugins/agystack skills/cloud-swarm -name "Dockerfile" 2>/dev/null | head -1)")"` if needed, or let `setup_runtime.py` resolve `cloud-swarm/scripts`.

Complete deployment end-to-end instead of leaving manual steps for the user.

### 2. Detect available models

List the models accepted across `invoke_subagent`, `cloud_dispatch.py`, and native `swarm`. Query resolved tiers for any surface via `python3 "$SETUP_RUNTIME" --resolve-models --surface invoke_subagent` (see [antigravity-tools.md](../poteto-mode/references/antigravity-tools.md#models)).

- **Local `invoke_subagent` tiers:** `inherit` (or `auto`, inherits parent chat model), `pro`, `flash`, and `flash_lite`.
- **Gemini effort-balanced identifiers:** `gemini-4-neon-{low,medium,high,xhigh}` (512K context), `gemini-4-carbon-{low,medium,high}`, and `gemini-helium-{low,medium,high,xhigh}` (512K context, default fast execution model).
- **Orchestrator & partner models:** **Orchestrator** (`gemini-pro-orchestrator`) pairs a frontier planner (`Gemini Neon`, `Gemini Carbon`, or `Claude Opus 5.5`) with a fast executor (`Gemini Helium`, legacy `Gemini Hydrogen`, or `Claude Sonnet 5.5`). Paid plans also support `Claude Opus 5.5 (thinking)` and `Claude Sonnet 5.5 (thinking)`.
- **Legacy & deprecated models:** `gemini-4-hydrogen-*` remains accepted as a legacy fallback; `gemini-4-argon-*`, `gemini-3.8-flash-*`, `Claude 4.6`, and `GPT-OSS-120b` are deprecated.
- **Cloud Run tiers (`cloud_dispatch.py`):** Tier 1 serverless MaaS (`gemini-4-neon`, `gemini-4-carbon`, `gemini-helium`, legacy `gemini-4-hydrogen`, `deepseek-v4.1-flash`, legacy `gemini-4-argon`, `gemini-3.8-flash`), Tier 2 gated partner MaaS (`claude-3-7-sonnet`, `claude-3-5-sonnet`, `claude-3-opus`; requires one-time console agreement), and Tier 3 dedicated GPU (`glm-5-3-flash`, `llama-3.3-70b`).

### 3. Load current state

Read `.agents/plugins/agystack/agystack-models.md` or `~/.gemini/config/plugins/agystack/agystack-models.md` if present; otherwise start from defaults. Present both presets or allow per-role overrides:

- **Preset 1: Universal Tiers (Default).** Assigns `inherit`, `flash`, and `pro` so sessions on any active parent model work without model assumptions.
- **Preset 2: Gemini Effort-Balanced (Neon / Carbon / Helium).** Assigns Gemini effort-suffixed identifiers, which `setup_runtime.py` maps per tool surface.

### 4. Map and confirm

Show every role with its model assignment and confirm:
- Single roles: `feature, refactoring`, `bug-fix`, `perf-issue`, `hillclimb`, `judgment and prose`, `hardest tasks`, `how explorer`, `why investigators`, `reflect tooling`, `reflect judgment, divergent, synthesizer`, `swarm workers`
- Panel roles: `arena runners`, `arena cross-judge pool`, `interrogate reviewers`

### 5. Write the model rule

Write the chosen preset with `setup_runtime.py` instead of hand-editing role lines. Pass `--models-output .agents/plugins/agystack/agystack-models.md` for workspace-local installs, or omit it for `~/.gemini/config/plugins/agystack/agystack-models.md`. For non-interactive project or VM bootstrap (models, runtime config, and lifecycle hooks including `SessionStart` drift checks), run `setup_runtime.py --bootstrap-local`.

**Preset 1: Universal Tiers (Default):**

```
# agystack model configuration (universal preset). One line per role.
# Universal tiers: inherit, pro, flash, flash_lite
# Gemini effort-balanced: gemini-4-neon-{low,medium,high,xhigh}, gemini-4-carbon-{low,medium,high}, gemini-helium-{low,medium,high,xhigh} (legacy: gemini-4-hydrogen-*)

feature, refactoring: inherit
bug-fix: inherit
perf-issue: inherit
hillclimb: inherit
judgment and prose: inherit
hardest tasks: inherit
how explorer: flash
why investigators: flash
reflect tooling: inherit
reflect judgment, divergent, synthesizer: inherit
arena runners: inherit, flash, pro
arena cross-judge pool: inherit, flash, pro
swarm workers: flash
interrogate reviewers: inherit, flash, pro
```

**Preset 2: Gemini Effort-Balanced (Neon / Carbon / Helium):**

```
feature, refactoring: gemini-4-neon-high
bug-fix: gemini-4-neon-high
perf-issue: gemini-4-carbon-high
hillclimb: gemini-4-carbon-high
judgment and prose: gemini-4-neon-high
hardest tasks: gemini-4-neon-xhigh
how explorer: gemini-helium-medium
why investigators: gemini-helium-medium
reflect tooling: gemini-helium-medium
reflect judgment, divergent, synthesizer: gemini-4-neon-high
arena runners: gemini-4-neon-high, gemini-4-carbon-high, gemini-helium-high
arena cross-judge pool: gemini-4-neon-high, gemini-4-carbon-high, gemini-helium-high
swarm workers: gemini-helium-medium
interrogate reviewers: gemini-4-neon-high, gemini-4-carbon-high, gemini-helium-medium
```

```bash
python3 "$SETUP_RUNTIME" --preset universal
# Or Preset 2:
python3 "$SETUP_RUNTIME" --preset cascaded
# Non-interactive project / fresh-VM bootstrap (idempotent):
python3 "$SETUP_RUNTIME" --bootstrap-local
# Workspace-local install:
python3 "$SETUP_RUNTIME" --preset universal --models-output .agents/plugins/agystack/agystack-models.md
# Query resolved tiers for invoke_subagent:
python3 "$SETUP_RUNTIME" --resolve-models --surface invoke_subagent
```

### 6. Confirm

Confirm that the model rule and runtime settings are active for new sessions.

### 7. Offer a verification skill (optional)

If the project lacks an end-to-end verification harness, offer `/create-verification-skill`. For high-consequence concurrency, consensus, state machines, or critical parsers, also offer `/create-formal-verification-skill`.
