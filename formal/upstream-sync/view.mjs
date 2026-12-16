export const title = "Dual-Upstream Reconcile Engine";

export const colors = {
  "Guard and Preflight": "blue",
  "Dry Run": "yellow",
  "Temp-Branch Rebuild": "teal",
  "Finalize and Sync": "purple",
  "Rollback and Recovery": "orange",
  Rejected: "pink",
};

const STATE_LABELS = {
  idle: "Ready to reconcile",
  rejected: "Rejected non-descendant target",
  dry_run_done: "Dry-run report complete",
  fast_path_staged: "Manifest staged on branch",
  fast_path_rolling_back: "Fast-path commit failed",
  rebuilding: "Replaying kept commits on temp branch",
  manifest_staged: "Manifest staged on temp branch",
  manifest_committed: "Temp branch ready to swap",
  swapped: "Original branch updated",
  rolling_back: "Rebuild failure detected",
  rollback_cleaned: "Worktree reset and branch restored",
  done: "Reconcile complete",
  rolled_back: "Rolled back cleanly",
};

const PHASE_GROUPS = {
  idle: "Guard and Preflight",
  fast_path_staged: "Guard and Preflight",
  dry_run_done: "Dry Run",
  rebuilding: "Temp-Branch Rebuild",
  manifest_staged: "Temp-Branch Rebuild",
  manifest_committed: "Temp-Branch Rebuild",
  swapped: "Finalize and Sync",
  done: "Finalize and Sync",
  fast_path_rolling_back: "Rollback and Recovery",
  rolling_back: "Rollback and Recovery",
  rollback_cleaned: "Rollback and Recovery",
  rolled_back: "Rollback and Recovery",
  rejected: "Rejected",
};

export const state = (v) => STATE_LABELS[v.phase] ?? v.phase;

export const group = (v) => PHASE_GROUPS[v.phase];

const STEP_LABELS = {
  RejectNonAncestor: "ancestor check fails",
  BypassAncestorGuard: "ancestor guard bypassed",
  NoOpReconcile: "already up to date",
  RunDryRun: "preview changes read-only",
  BeginFastPath: "stage manifest update",
  FastPathCommitOk: "commit manifest update",
  FastPathCommitFail: "manifest commit fails",
  FastPathRollback: "unstage and restore manifest",
  BeginRebuild: "create temp branch and classify commits",
  CherryPickApply: "replay kept commit cleanly",
  CherryPickSkipEmpty: "skip empty cherry-pick",
  CherryPickConflict: "cherry-pick conflicts and aborts",
  StageManifestOnTemp: "stage updated manifest",
  SkipUnchangedManifest: "manifest already matches",
  CommitManifestOk: "commit manifest on temp branch",
  CommitManifestFail: "manifest commit fails",
  SwapOrigBranch: "move original branch to rebuilt commit",
  DeleteTempBranch: "delete temp branch",
  RollbackResetAndCheckout: "reset tracked state and restore branch",
  RollbackDeleteTempBranch: "delete temp branch",
  Done: "finished",
};

export const step = (action) => STEP_LABELS[action] ?? action;
