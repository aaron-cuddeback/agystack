# agystack model configuration. One line per role. Delete a line to fall back to the skill default.
#
# Supported Model Identifiers:
# 1. Universal Tiers (Default, compatible with Gemini Helium/Neon/Carbon, Orchestrator, and any active parent session model):
#    - inherit    (Runs on the active parent chat session model, e.g. Gemini Neon, Gemini Carbon, Gemini Helium, or Orchestrator)
#    - pro        (High-capability tier: deep reasoning, large refactors, complex design)
#    - flash      (Fast / balanced reasoning tier: exploration, reading, standard generation; maps to gemini-helium on cloud swarms)
#    - flash_lite (Lightweight tier: fast mechanical scans and lookups)
#
# 2. Gemini Effort-Balanced Identifiers (Automatically translated at each tool boundary):
#    - gemini-4-neon-{low,medium,high,xhigh}   (512K context; maps to 'pro' on invoke_subagent, 'gemini-4-neon' on /cloud-swarm, exact ID on native swarm)
#    - gemini-4-carbon-{low,medium,high}       (maps to 'pro' on invoke_subagent, 'gemini-4-carbon' on /cloud-swarm, exact ID on native swarm)
#    - gemini-helium-{low,medium,high,xhigh}   (512K context, default fast execution model; maps to 'flash' on invoke_subagent, 'gemini-helium' on /cloud-swarm, exact ID on native swarm)
#    - Legacy fallback aliases retained for compatibility: gemini-4-hydrogen-{low,medium,high,xhigh}, gemini-4-argon-{low,medium,high}, gemini-3.8-flash-{low,medium,high}, Claude 4.6, GPT-OSS-120b.
#    - Partner models (paid plans): Claude Opus 5.5 (thinking), Claude Sonnet 5.5 (thinking).
#    - Orchestrator mode: pairs a frontier planner (Gemini Neon, Gemini Carbon, or Claude Opus 5.5) with a fast executor (Gemini Helium, legacy Gemini Hydrogen, or Claude Sonnet 5.5).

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

