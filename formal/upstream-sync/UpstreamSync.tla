---- MODULE UpstreamSync ----
EXTENDS FiniteSets

CONSTANTS
  EnforceAncestorGuard,
  PreserveForkOnly,
  KeepPartialMultiTrailer,
  EnforceDryRunGuard,
  ResetOnRollback

VARIABLES
  phase,
  ancestorOk,
  dryRun,
  classified,
  keptCommits,
  droppedCommits,
  replayedCommits,
  headAt,
  origBranchAt,
  tempBranchExists,
  worktreeDirty,
  manifestState

vars == <<phase, ancestorOk, dryRun, classified, keptCommits, droppedCommits,
          replayedCommits, headAt, origBranchAt, tempBranchExists,
          worktreeDirty, manifestState>>

CommitKinds == {"fork_only", "multi_partial", "absorbed", "manifest_only"}

TerminalPhases == {"done", "dry_run_done", "rejected", "rolled_back"}

Phases == {
  "idle",
  "rejected",
  "dry_run_done",
  "fast_path_staged",
  "fast_path_rolling_back",
  "rebuilding",
  "manifest_staged",
  "manifest_committed",
  "swapped",
  "rolling_back",
  "rollback_cleaned",
  "done",
  "rolled_back"
}

ClassifyKept(present) ==
  { c \in present :
      \/ (c = "fork_only" /\ PreserveForkOnly)
      \/ (c = "multi_partial" /\ KeepPartialMultiTrailer)
  }

ClassifyDropped(present) == present \ ClassifyKept(present)

TypeOK ==
  /\ phase \in Phases
  /\ ancestorOk \in BOOLEAN
  /\ dryRun \in BOOLEAN
  /\ classified \in BOOLEAN
  /\ keptCommits \subseteq CommitKinds
  /\ droppedCommits \subseteq CommitKinds
  /\ replayedCommits \subseteq CommitKinds
  /\ headAt \in {"orig", "temp"}
  /\ origBranchAt \in {"orig", "rebuilt"}
  /\ tempBranchExists \in BOOLEAN
  /\ worktreeDirty \in BOOLEAN
  /\ manifestState \in {"initial", "staged", "updated"}

Init ==
  /\ phase = "idle"
  /\ ancestorOk = TRUE
  /\ dryRun = FALSE
  /\ classified = FALSE
  /\ keptCommits = {}
  /\ droppedCommits = {}
  /\ replayedCommits = {}
  /\ headAt = "orig"
  /\ origBranchAt = "orig"
  /\ tempBranchExists = FALSE
  /\ worktreeDirty = FALSE
  /\ manifestState = "initial"

RejectNonAncestor ==
  /\ phase = "idle"
  /\ ancestorOk' = FALSE
  /\ phase' = "rejected"
  /\ UNCHANGED <<dryRun, classified, keptCommits, droppedCommits, replayedCommits,
               headAt, origBranchAt, tempBranchExists, worktreeDirty, manifestState>>

BypassAncestorGuard ==
  /\ phase = "idle"
  /\ ~EnforceAncestorGuard
  /\ ancestorOk' = FALSE
  /\ dryRun' = FALSE
  /\ classified' = TRUE
  /\ keptCommits' = {}
  /\ droppedCommits' = {}
  /\ replayedCommits' = {}
  /\ tempBranchExists' = TRUE
  /\ headAt' = "temp"
  /\ phase' = "rebuilding"
  /\ UNCHANGED <<origBranchAt, worktreeDirty, manifestState>>

NoOpReconcile ==
  /\ phase = "idle"
  /\ phase' = "done"
  /\ UNCHANGED <<ancestorOk, dryRun, classified, keptCommits, droppedCommits, replayedCommits,
               headAt, origBranchAt, tempBranchExists, worktreeDirty, manifestState>>

RunDryRun(present) ==
  /\ phase = "idle"
  /\ present \in SUBSET CommitKinds
  /\ dryRun' = TRUE
  /\ classified' = TRUE
  /\ keptCommits' = ClassifyKept(present)
  /\ droppedCommits' = ClassifyDropped(present)
  /\ IF EnforceDryRunGuard
     THEN /\ worktreeDirty' = worktreeDirty
          /\ manifestState' = manifestState
     ELSE /\ worktreeDirty' = TRUE
          /\ manifestState' = "updated"
  /\ phase' = "dry_run_done"
  /\ UNCHANGED <<ancestorOk, replayedCommits, headAt, origBranchAt, tempBranchExists>>

BeginFastPath ==
  /\ phase = "idle"
  /\ manifestState' = "staged"
  /\ worktreeDirty' = TRUE
  /\ phase' = "fast_path_staged"
  /\ UNCHANGED <<ancestorOk, dryRun, classified, keptCommits, droppedCommits,
               replayedCommits, headAt, origBranchAt, tempBranchExists>>

FastPathCommitOk ==
  /\ phase = "fast_path_staged"
  /\ manifestState' = "updated"
  /\ worktreeDirty' = FALSE
  /\ phase' = "done"
  /\ UNCHANGED <<ancestorOk, dryRun, classified, keptCommits, droppedCommits,
               replayedCommits, headAt, origBranchAt, tempBranchExists>>

FastPathCommitFail ==
  /\ phase = "fast_path_staged"
  /\ phase' = "fast_path_rolling_back"
  /\ UNCHANGED <<ancestorOk, dryRun, classified, keptCommits, droppedCommits, replayedCommits,
               headAt, origBranchAt, tempBranchExists, worktreeDirty, manifestState>>

FastPathRollback ==
  /\ phase = "fast_path_rolling_back"
  /\ IF ResetOnRollback
     THEN /\ manifestState' = "initial"
          /\ worktreeDirty' = FALSE
     ELSE /\ manifestState' = manifestState
          /\ worktreeDirty' = worktreeDirty
  /\ phase' = "rolled_back"
  /\ UNCHANGED <<ancestorOk, dryRun, classified, keptCommits, droppedCommits,
               replayedCommits, headAt, origBranchAt, tempBranchExists>>

BeginRebuild(present) ==
  /\ phase = "idle"
  /\ present \in SUBSET CommitKinds
  /\ classified' = TRUE
  /\ keptCommits' = ClassifyKept(present)
  /\ droppedCommits' = ClassifyDropped(present)
  /\ replayedCommits' = {}
  /\ tempBranchExists' = TRUE
  /\ headAt' = "temp"
  /\ phase' = "rebuilding"
  /\ UNCHANGED <<ancestorOk, dryRun, origBranchAt, worktreeDirty, manifestState>>

CherryPickApply(c) ==
  /\ phase = "rebuilding"
  /\ c \in (keptCommits \ replayedCommits)
  /\ replayedCommits' = replayedCommits \cup {c}
  /\ UNCHANGED <<phase, ancestorOk, dryRun, classified, keptCommits, droppedCommits,
               headAt, origBranchAt, tempBranchExists, worktreeDirty, manifestState>>

CherryPickSkipEmpty(c) ==
  /\ phase = "rebuilding"
  /\ c \in (keptCommits \ replayedCommits)
  /\ replayedCommits' = replayedCommits \cup {c}
  /\ UNCHANGED <<phase, ancestorOk, dryRun, classified, keptCommits, droppedCommits,
               headAt, origBranchAt, tempBranchExists, worktreeDirty, manifestState>>

CherryPickConflict(c) ==
  /\ phase = "rebuilding"
  /\ c \in (keptCommits \ replayedCommits)
  /\ worktreeDirty' = TRUE
  /\ phase' = "rolling_back"
  /\ UNCHANGED <<ancestorOk, dryRun, classified, keptCommits, droppedCommits, replayedCommits,
               headAt, origBranchAt, tempBranchExists, manifestState>>

StageManifestOnTemp ==
  /\ phase = "rebuilding"
  /\ replayedCommits = keptCommits
  /\ manifestState' = "staged"
  /\ worktreeDirty' = TRUE
  /\ phase' = "manifest_staged"
  /\ UNCHANGED <<ancestorOk, dryRun, classified, keptCommits, droppedCommits,
               replayedCommits, headAt, origBranchAt, tempBranchExists>>

SkipUnchangedManifest ==
  /\ phase = "rebuilding"
  /\ replayedCommits = keptCommits
  /\ manifestState' = "updated"
  /\ phase' = "manifest_committed"
  /\ UNCHANGED <<ancestorOk, dryRun, classified, keptCommits, droppedCommits,
               replayedCommits, headAt, origBranchAt, tempBranchExists, worktreeDirty>>

CommitManifestOk ==
  /\ phase = "manifest_staged"
  /\ manifestState' = "updated"
  /\ worktreeDirty' = FALSE
  /\ phase' = "manifest_committed"
  /\ UNCHANGED <<ancestorOk, dryRun, classified, keptCommits, droppedCommits,
               replayedCommits, headAt, origBranchAt, tempBranchExists>>

CommitManifestFail ==
  /\ phase = "manifest_staged"
  /\ phase' = "rolling_back"
  /\ UNCHANGED <<ancestorOk, dryRun, classified, keptCommits, droppedCommits, replayedCommits,
               headAt, origBranchAt, tempBranchExists, worktreeDirty, manifestState>>

SwapOrigBranch ==
  /\ phase = "manifest_committed"
  /\ origBranchAt' = "rebuilt"
  /\ headAt' = "orig"
  /\ phase' = "swapped"
  /\ UNCHANGED <<ancestorOk, dryRun, classified, keptCommits, droppedCommits,
               replayedCommits, tempBranchExists, worktreeDirty, manifestState>>

DeleteTempBranch ==
  /\ phase = "swapped"
  /\ tempBranchExists' = FALSE
  /\ phase' = "done"
  /\ UNCHANGED <<ancestorOk, dryRun, classified, keptCommits, droppedCommits,
               replayedCommits, headAt, origBranchAt, worktreeDirty, manifestState>>

RollbackResetAndCheckout ==
  /\ phase = "rolling_back"
  /\ IF ResetOnRollback
     THEN /\ worktreeDirty' = FALSE
          /\ manifestState' = "initial"
          /\ headAt' = "orig"
          /\ origBranchAt' = "orig"
          /\ phase' = "rollback_cleaned"
     ELSE /\ phase' = "rolled_back"
          /\ UNCHANGED <<worktreeDirty, manifestState, headAt, origBranchAt>>
  /\ UNCHANGED <<ancestorOk, dryRun, classified, keptCommits, droppedCommits,
               replayedCommits, tempBranchExists>>

RollbackDeleteTempBranch ==
  /\ phase = "rollback_cleaned"
  /\ tempBranchExists' = FALSE
  /\ phase' = "rolled_back"
  /\ UNCHANGED <<ancestorOk, dryRun, classified, keptCommits, droppedCommits,
               replayedCommits, headAt, origBranchAt, worktreeDirty, manifestState>>

Done ==
  /\ phase \in TerminalPhases
  /\ UNCHANGED vars

Next ==
  \/ RejectNonAncestor
  \/ BypassAncestorGuard
  \/ NoOpReconcile
  \/ \E present \in SUBSET CommitKinds : RunDryRun(present) \/ BeginRebuild(present)
  \/ BeginFastPath
  \/ FastPathCommitOk
  \/ FastPathCommitFail
  \/ FastPathRollback
  \/ \E c \in CommitKinds : CherryPickApply(c) \/ CherryPickSkipEmpty(c) \/ CherryPickConflict(c)
  \/ StageManifestOnTemp
  \/ SkipUnchangedManifest
  \/ CommitManifestOk
  \/ CommitManifestFail
  \/ SwapOrigBranch
  \/ DeleteTempBranch
  \/ RollbackResetAndCheckout
  \/ RollbackDeleteTempBranch
  \/ Done

Spec == Init /\ [][Next]_vars

FairSpec ==
  Spec
  /\ WF_vars(FastPathCommitOk)
  /\ WF_vars(FastPathRollback)
  /\ \A c \in CommitKinds : WF_vars(CherryPickApply(c))
  /\ WF_vars(StageManifestOnTemp)
  /\ WF_vars(CommitManifestOk)
  /\ WF_vars(SwapOrigBranch)
  /\ WF_vars(DeleteTempBranch)
  /\ WF_vars(RollbackResetAndCheckout)
  /\ WF_vars(RollbackDeleteTempBranch)

ForkOnlyPreserved ==
  classified => ("fork_only" \notin droppedCommits)

MultiTrailerKeptUnlessAllAbsorbed ==
  classified => (
    /\ "multi_partial" \notin droppedCommits
    /\ "absorbed" \notin keptCommits
    /\ "manifest_only" \notin keptCommits
  )

AncestorGuardEnforced ==
  (phase \notin {"idle", "rejected"}) => ancestorOk

DryRunReadOnly ==
  dryRun => (
    /\ headAt = "orig"
    /\ origBranchAt = "orig"
    /\ ~tempBranchExists
    /\ ~worktreeDirty
    /\ manifestState = "initial"
  )

NoStrandedTempBranch ==
  (phase \in TerminalPhases) => ~tempBranchExists

CleanRollbackOnFailure ==
  (phase = "rolled_back") => (
    /\ ~worktreeDirty
    /\ headAt = "orig"
    /\ origBranchAt = "orig"
    /\ manifestState = "initial"
    /\ ~tempBranchExists
  )

ReconcileCompletesCleanly ==
  []((phase # "idle") => <>(phase \in TerminalPhases))

====
