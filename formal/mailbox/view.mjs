export const title = "Cloud Swarm Mailbox Protocol";

export const state = (v) => {
  const qDone = v.inboxReply["1"] === "acked";
  const qReplied = v.inboxReply["1"] === "pending";
  const qSent = v.outboxQ["1"] === "pending";
  const sDone = v.inboxSteer["1"] === "acked";
  const sQueued = v.inboxSteer["1"] === "pending";
  const sPolled = v.seenSteers.includes(1);
  const sApplied = v.appliedSteers.includes(1);

  const q = qDone
    ? "Reply confirmed"
    : qReplied
      ? "Reply ready"
      : qSent
        ? "Awaiting reply"
        : "No question";

  const s = sDone
    ? "Steer acknowledged"
    : sQueued
      ? sApplied
        ? sPolled
          ? "Steer applied locally"
          : "Steer applied before restart"
        : sPolled
          ? "Steer polled"
          : "Steer queued"
      : "No steer";

  return { Question: q, Steering: s };
};

export const step = (action, from) => {
  if (action === "SendQuestion") return "worker sends question if slot is free";
  if (action === "SendReply") return "orchestrator posts a reply";
  if (action === "AckReply") return "worker confirms the reply";
  if (action === "SendSteer") return "orchestrator queues steer if slot is free";
  if (action === "PollSteer") {
    return from.appliedSteers.includes(1)
      ? "restarted worker re-polls applied steer"
      : "worker polls steer read-only";
  }
  if (action === "ApplySteer") return "worker applies steer locally";
  if (action === "AckSteer") return "worker writes steer acknowledgment";
  if (action === "WorkerRestart") return "worker crashes and restarts";
  if (action === "Done") return "protocol finished";
  return action;
};
