// refetchInterval rules for the RL reads. Each gets the raw API body: it runs before select.

// Listening for a trainer's first run.
const LISTEN_MS = 3000;
// runs/ is a heavy read, so a running held-out test re-checks at the header's live-dot rate.
const LIVE_MS = 30000;

// Training runs (runs/): hidden while a run or a comparison is open in place of the list.
export const runsPollMs = (body, { listening, inPlace }) => {
  if (inPlace || !body) return false;
  if (listening && !body.count) return LISTEN_MS;
  return (body.results ?? []).some((run) => run.held_out?.state === "running")
    ? LIVE_MS
    : false;
};

// rl-access, while a trainer session is live, so the header's dot clears.
export const accessPollMs = (body) =>
  (body?.sessions ?? []).some((session) => session.status === "running")
    ? LIVE_MS
    : false;
