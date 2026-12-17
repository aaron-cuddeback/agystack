# Verified TLC Model: `mailbox`

- **Spec:** `formal/mailbox/MailboxProtocol.tla`
- **Config:** `formal/mailbox/MailboxProtocol-chart.cfg`
- **Full Verification Config:** `formal/mailbox/MailboxProtocol.cfg` (full bounds verified by `check.sh`)
- **Reduced Chart Bounds:** omits full fault/concurrency bounds from `formal/mailbox/MailboxProtocol.cfg` (MaxQ=1 (base 2), MaxS=1 (base 2); full bounds exceed 500 states; policy/exceptions.json waiver `EXC-MAILBOX-CHART-001`)
- **View:** `formal/mailbox/view.mjs`
- **Regenerate:** `skills/statechart/scripts/statechart formal/mailbox/MailboxProtocol.tla --config formal/mailbox/MailboxProtocol-chart.cfg --view formal/mailbox/view.mjs --out <out-dir>` (or `python3 -s formal/lib/check_statecharts.py --write`)

```mermaid
---
title: "Cloud Swarm Mailbox Protocol"
---
stateDiagram-v2
  direction LR
  state "At the same time" as all {
    state "Question" as r0 {
      s0: No question
      s1: Awaiting reply
      s2: Reply ready
      s3: Reply confirmed
      [*] --> s0
      s0 --> s1: worker sends question if slot is free
      s1 --> s2: orchestrator posts a reply
      s2 --> s3: worker confirms the reply
    }
    --
    state "Steering" as r1 {
      s4: No steer
      s5: Steer queued
      s6: Steer polled
      s7: Steer applied locally
      s8: Steer acknowledged
      s9: Steer applied before restart
      [*] --> s4
      s4 --> s5: orchestrator queues steer if slot is free
      s5 --> s6: worker polls steer read-only
      s6 --> s5: worker crashes and restarts
      s6 --> s7: worker applies steer locally
      s7 --> s8: worker writes steer acknowledgment
      s7 --> s9: worker crashes and restarts
      s9 --> s7: restarted worker re-polls applied steer
    }
  }
```

# MailboxProtocol

TLC reached 69 states and 126 steps. The chart draws 10 states and 10 arrows.
The chart does not draw 17 steps that stay in one chart state.

## Rules that hold
TypeOK, SteerSeqUnique, ReplyTargetsQuestion, NoLostAckedSteer, NoQuestionOverwrite, ReplyEventuallyAcked
