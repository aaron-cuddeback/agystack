# Verified TLC Model: `upstream-sync`

- **Spec:** `formal/upstream-sync/UpstreamSync.tla`
- **Config:** `formal/upstream-sync/UpstreamSync.cfg`
- **View:** `formal/upstream-sync/view.mjs`
- **Regenerate:** `skills/statechart/scripts/statechart formal/upstream-sync/UpstreamSync.tla --config formal/upstream-sync/UpstreamSync.cfg --view formal/upstream-sync/view.mjs --out <out-dir>` (or `python3 -s formal/lib/check_statecharts.py --write`)

```mermaid
---
title: "Dual-Upstream Reconcile Engine"
---
stateDiagram-v2
  state "Legend" as legend {
    lg0: Guard and Preflight
    lg1: Dry Run
    lg2: Temp-Branch Rebuild
    lg3: Finalize and Sync
    lg4: Rollback and Recovery
    lg5: Rejected
  }
  class lg0 blue
  class lg1 yellow
  class lg2 teal
  class lg3 purple
  class lg4 orange
  class lg5 pink
  s0: Ready to reconcile
  s1: Reconcile complete
  s2: Dry-run report complete
  s3: Manifest staged on branch
  s4: Replaying kept commits on temp branch
  s5: Rejected non-descendant target
  s6: Fast-path commit failed
  s7: Temp branch ready to swap
  s8: Manifest staged on temp branch
  s9: Rebuild failure detected
  s10: Worktree reset and branch restored
  s11: Rolled back cleanly
  s12: Original branch updated
  [*] --> s0
  s0 --> s1: already up to date
  s0 --> s2: preview changes read-only
  s0 --> s3: stage manifest update
  s0 --> s4: create temp branch and classify commits
  s0 --> s5: ancestor check fails
  s3 --> s1: commit manifest update
  s3 --> s6: manifest commit fails
  s4 --> s9: cherry-pick conflicts and aborts
  s4 --> s7: manifest already matches
  s4 --> s8: stage updated manifest
  s6 --> s11: unstage and restore manifest
  s7 --> s12: move original branch to rebuilt commit
  s8 --> s7: commit manifest on temp branch
  s8 --> s9: manifest commit fails
  s9 --> s10: reset tracked state and restore branch
  s10 --> s11: delete temp branch
  s12 --> s1: delete temp branch
  class s0 blue
  class s1 purple
  class s2 yellow
  class s3 blue
  class s4 teal
  class s5 pink
  class s6 orange
  class s7 teal
  class s8 teal
  class s9 orange
  class s10 orange
  class s11 orange
  class s12 purple
```

# UpstreamSync

TLC reached 231 states and 346 steps. The chart draws 13 states and 17 arrows.
The chart does not draw 120 steps that stay in one chart state.

## Rules that hold
TypeOK, ForkOnlyPreserved, MultiTrailerKeptUnlessAllAbsorbed, AncestorGuardEnforced, DryRunReadOnly, NoStrandedTempBranch, CleanRollbackOnFailure, NoDeadlock, ReconcileCompletesCleanly
