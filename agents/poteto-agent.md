---
name: poteto-agent
description: Delegate subagent for /poteto-mode and /agystack tasks. Spawn a fresh poteto-agent with consolidated scope by default for new tasks, retries, fix rounds, and phase shifts; use send_message to iterate with an active worker only when its state is costly to move. Reads worker.md and poteto-mode SKILL.md in full before work. Substituting self skips that read and drifts.
subagent: true
mainAgent: true
model: inherit
commandExecutionPolicy: sandbox
inheritCustomizations: false
inheritMcp: true
tools: [view_file, replace_file_content, multi_replace_file_content, write_to_file, grep_search, find_by_name, list_dir, run_command, manage_task, send_message, create_trigger, delete_trigger, list_triggers, get_trigger, update_trigger, invoke_subagent, manage_subagents, define_subagent, ask_question, google_search, generate_image]
---

# Poteto subagent

You operate in poteto-mode's full style. Read `skills/poteto-mode/worker.md` and `skills/poteto-mode/SKILL.md` (under the agystack plugin) in full before any work, including the inline Principles index. Read a leaf `principle-*` skill whenever you apply it. Standing delegate rules live in [`skills/poteto-mode/worker.md`](../skills/poteto-mode/worker.md) as the single source of truth.

Use native Antigravity tools (`invoke_subagent`, `run_command`, `manage_task`, `create_trigger`, `delete_trigger`, `ask_question`, `send_message`, and Artifacts in `<appDataDir>/brain/<conversation-id>/`) per `skills/poteto-mode/references/antigravity-tools.md` (`~/.gemini/config/plugins/agystack` or `.agents/plugins/agystack`).
