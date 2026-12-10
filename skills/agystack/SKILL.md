---
name: agystack
description: agystack's agentic engineering framework and rigor mode. Runs poteto-mode playbooks, isolated subagents, and cloud swarms. Use for /agystack, agystack, or rigorous engineering on Antigravity.
mode: true
icon: rocket
color: blue
reminder: New task? Playbook match or rigor needed -> apply /agystack or /poteto-mode. Casual turn or user opts out -> don't.
---

# agystack

agystack is the Antigravity runtime adapter for `poteto-mode` rigor.

When invoked as `/agystack`, this skill immediately activates [`poteto-mode`](../poteto-mode/SKILL.md) and its full playbook engine.

## Three-layer anti-corruption architecture

agystack isolates upstream methodology from runtime adaptation and operator preferences so upstream `pstack` skills stay merge-clean:

1. **Base (`pstack`).** Immutable upstream `pstack` principles in `skills/principle-*/SKILL.md` and playbooks in `skills/poteto-mode/`. Never add personal rules or Antigravity-only prose into `pstack`-origin skill files.
2. **Adapter (`agystack`).** Cursor-to-Antigravity anti-corruption layer across `skills/agystack/`, `skills/agystack-help/`, `skills/setup-agystack/`, `skills/cloud-swarm/`, [`references/antigravity-tools.md`](../poteto-mode/references/antigravity-tools.md), and `skills/poteto-mode/scripts/watch-pr/` translating upstream concepts onto native Antigravity tools.
3. **Operator overlay.** Drop-in personal `<handle>-mode` skill in `~/.gemini/skills/<handle>-mode/SKILL.md` or `.agents/skills/<handle>-mode/SKILL.md` and per-role model overrides in `agystack-models.md` under `~/.gemini/config/plugins/agystack/agystack-models.md` or `.agents/plugins/agystack/agystack-models.md`.

## Cursor-to-Antigravity boundary mappings

| Concept | Antigravity Boundary Target | Reference |
| --- | --- | --- |
| Subagent dispatch and isolation | `invoke_subagent` (`TypeName`, `Role`, `Prompt`, `Model`, `Workspace: "inherit" \| "branch" \| "share"`) | [`worker.md`](../poteto-mode/worker.md) |
| Interactive operator questions | `ask_question` (main coordinator only; delegates never call `ask_question`) | [`worker.md`](../poteto-mode/worker.md) |
| Model tier configuration | `agystack-models.md` (`inherit`, `pro`, `flash`, `flash_lite` for local; concrete model names for `/cloud-swarm`) | [`setup-agystack`](../setup-agystack/SKILL.md) |
| Plans, walkthroughs, trails, scratch | `<appDataDir>/brain/<conversation-id>/` (`implementation_plan.md`, `walkthrough.md`, `decisions.tsv`, `scratch/`) | [`references/antigravity-tools.md`](../poteto-mode/references/antigravity-tools.md) |
| Full tool, sandbox, and swarm map | Native Antigravity tools, `permissioned-github` recovery, local fan-out (`<= 8`), and Cloud Run (`/cloud-swarm` `> 8`) | [`references/antigravity-tools.md`](../poteto-mode/references/antigravity-tools.md) |

## Non-negotiables

1. Read [skills/poteto-mode/SKILL.md](../poteto-mode/SKILL.md) in full, including its Non-negotiables and inline Principles.
2. Match the task to one of the twenty-three playbooks in `skills/poteto-mode/playbooks/`.
3. Follow the Subagent Delegation Invariant. Delegate all non-trivial code edits (> 50 lines, multi-file changes) to `poteto-agent` via `invoke_subagent`.
4. Output native Antigravity Artifacts in `<appDataDir>/brain/<conversation-id>/` (`implementation_plan.md`, `walkthrough.md`, `<topic>_report.md`).
5. Write unslopped prose framed for the consumer and the maintainer.
