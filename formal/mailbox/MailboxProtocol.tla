---- MODULE MailboxProtocol ----
EXTENDS Integers, FiniteSets

CONSTANTS MaxQ, MaxS, MaxRestarts, UseSteerCAS, EarlyAckBeforeApply, UseQuestionCAS

VARIABLES
  outboxQ,
  qWrites,
  inboxReply,
  inboxSteer,
  steerWrites,
  workerQSeq,
  seenSteers,
  ackedSteers,
  appliedSteers,
  workerRestarts

vars == <<outboxQ, qWrites, inboxReply, inboxSteer, steerWrites,
          workerQSeq, seenSteers, ackedSteers, appliedSteers, workerRestarts>>

Statuses == {"none", "pending", "acked"}

TypeOK ==
  /\ outboxQ \in [1..MaxQ -> {"none", "pending"}]
  /\ qWrites \in [1..MaxQ -> 0..2]
  /\ inboxReply \in [1..MaxQ -> Statuses]
  /\ inboxSteer \in [1..MaxS -> Statuses]
  /\ steerWrites \in [1..MaxS -> 0..2]
  /\ workerQSeq \in 0..MaxQ
  /\ seenSteers \subseteq (1..MaxS)
  /\ ackedSteers \subseteq (1..MaxS)
  /\ appliedSteers \subseteq (1..MaxS)
  /\ workerRestarts \in 0..MaxRestarts

Init ==
  /\ outboxQ = [q \in 1..MaxQ |-> "none"]
  /\ qWrites = [q \in 1..MaxQ |-> 0]
  /\ inboxReply = [q \in 1..MaxQ |-> "none"]
  /\ inboxSteer = [s \in 1..MaxS |-> "none"]
  /\ steerWrites = [s \in 1..MaxS |-> 0]
  /\ workerQSeq = 0
  /\ seenSteers = {}
  /\ ackedSteers = {}
  /\ appliedSteers = {}
  /\ workerRestarts = 0

SendQuestion ==
  IF UseQuestionCAS THEN
    \E q \in 1..MaxQ :
      /\ outboxQ[q] = "none"
      /\ \A k \in 1..MaxQ : k < q => outboxQ[k] # "none"
      /\ outboxQ' = [outboxQ EXCEPT ![q] = "pending"]
      /\ qWrites' = [qWrites EXCEPT ![q] = IF @ < 2 THEN @ + 1 ELSE 2]
      /\ workerQSeq' = q
      /\ UNCHANGED <<inboxReply, inboxSteer, steerWrites, seenSteers, ackedSteers, appliedSteers, workerRestarts>>
  ELSE
    /\ workerQSeq < MaxQ
    /\ LET q == workerQSeq + 1
       IN /\ outboxQ' = [outboxQ EXCEPT ![q] = "pending"]
          /\ qWrites' = [qWrites EXCEPT ![q] = IF @ < 2 THEN @ + 1 ELSE 2]
          /\ workerQSeq' = q
    /\ UNCHANGED <<inboxReply, inboxSteer, steerWrites, seenSteers, ackedSteers, appliedSteers, workerRestarts>>

SendReply(q) ==
  /\ outboxQ[q] = "pending"
  /\ inboxReply[q] = "none"
  /\ inboxReply' = [inboxReply EXCEPT ![q] = "pending"]
  /\ UNCHANGED <<outboxQ, qWrites, inboxSteer, steerWrites, workerQSeq, seenSteers, ackedSteers, appliedSteers, workerRestarts>>

AckReply(q) ==
  /\ inboxReply[q] = "pending"
  /\ inboxReply' = [inboxReply EXCEPT ![q] = "acked"]
  /\ UNCHANGED <<outboxQ, qWrites, inboxSteer, steerWrites, workerQSeq, seenSteers, ackedSteers, appliedSteers, workerRestarts>>

\* Models two concurrent send_steer callers resolving max_seq from stale list_blobs
SendSteer(s) ==
  /\ (UseSteerCAS => inboxSteer[s] = "none")
  /\ \A k \in 1..MaxS : k < s => inboxSteer[k] # "none"
  /\ inboxSteer' = [inboxSteer EXCEPT ![s] = "pending"]
  /\ steerWrites' = [steerWrites EXCEPT ![s] = IF @ < 2 THEN @ + 1 ELSE 2]
  /\ UNCHANGED <<outboxQ, qWrites, inboxReply, workerQSeq, seenSteers, ackedSteers, appliedSteers, workerRestarts>>

PollSteer(s) ==
  /\ inboxSteer[s] = "pending"
  /\ s \notin seenSteers
  /\ seenSteers' = seenSteers \cup {s}
  /\ IF EarlyAckBeforeApply
     THEN /\ inboxSteer' = [inboxSteer EXCEPT ![s] = "acked"]
          /\ ackedSteers' = ackedSteers \cup {s}
     ELSE /\ inboxSteer' = inboxSteer
          /\ ackedSteers' = ackedSteers
  /\ UNCHANGED <<outboxQ, qWrites, inboxReply, steerWrites, workerQSeq, appliedSteers, workerRestarts>>

ApplySteer(s) ==
  /\ s \in seenSteers
  /\ s \notin appliedSteers
  /\ appliedSteers' = appliedSteers \cup {s}
  /\ UNCHANGED <<outboxQ, qWrites, inboxReply, inboxSteer, steerWrites, workerQSeq, seenSteers, ackedSteers, workerRestarts>>

AckSteer(s) ==
  /\ ~EarlyAckBeforeApply
  /\ inboxSteer[s] = "pending"
  /\ s \in seenSteers
  /\ s \in appliedSteers
  /\ inboxSteer' = [inboxSteer EXCEPT ![s] = "acked"]
  /\ ackedSteers' = ackedSteers \cup {s}
  /\ UNCHANGED <<outboxQ, qWrites, inboxReply, steerWrites, workerQSeq, seenSteers, appliedSteers, workerRestarts>>

\* Worker crash/restart clears in-memory seenSteers and resets question seq on stale list/restart
WorkerRestart ==
  /\ workerRestarts < MaxRestarts
  /\ workerRestarts' = workerRestarts + 1
  /\ seenSteers' = {}
  /\ workerQSeq' = 0
  /\ UNCHANGED <<outboxQ, qWrites, inboxReply, inboxSteer, steerWrites, ackedSteers, appliedSteers>>

Done ==
  /\ \A q \in 1..MaxQ : outboxQ[q] = "pending" /\ inboxReply[q] = "acked"
  /\ \A s \in 1..MaxS : inboxSteer[s] = "acked"
  /\ UNCHANGED vars

Next ==
  \/ SendQuestion
  \/ \E q \in 1..MaxQ : SendReply(q) \/ AckReply(q)
  \/ \E s \in 1..MaxS : SendSteer(s) \/ PollSteer(s) \/ ApplySteer(s) \/ AckSteer(s)
  \/ WorkerRestart
  \/ Done

Spec == Init /\ [][Next]_vars

FairSpec ==
  Spec
  /\ \A q \in 1..MaxQ : WF_vars(AckReply(q))

SteerSeqUnique == \A s \in 1..MaxS : steerWrites[s] <= 1
ReplyTargetsQuestion == \A q \in 1..MaxQ : inboxReply[q] # "none" => outboxQ[q] = "pending"
ReplyEventuallyAcked == \A q \in 1..MaxQ : [](inboxReply[q] = "pending" => <>(inboxReply[q] = "acked"))
NoLostAckedSteer == \A s \in 1..MaxS : inboxSteer[s] = "acked" => s \in appliedSteers
NoQuestionOverwrite == \A q \in 1..MaxQ : qWrites[q] <= 1

====
