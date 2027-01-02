// refetchInterval rules for the RL reads. Each gets the raw API body: it runs before select.

// Listening for a trainer's first run.
const LISTEN_MS = 3000;
// runs/ is a heavy read, so a running held-out test re-checks at the header's live-dot rate.
export const LIVE_MS = 30000;
export const IDLE_MS = 60000;

const isLive = (run) =>
  run?.state === "running" || run?.held_out?.state === "running";

const listPollMs = (runs, runsCanStart) => {
  if (runs.some(isLive)) return LIVE_MS;
  return runsCanStart ? IDLE_MS : false;
};

export const runsPollMs = (body, { listening, runsCanStart }) => {
  if (!body) return false;
  if (listening && !body.count) return LISTEN_MS;
  return listPollMs(body.results ?? [], runsCanStart);
};

export const workspaceRunsPollMs = (body) => {
  const rows = body?.results ?? [];
  return listPollMs(
    rows.map((row) => row.run),
    rows.length
      ? rows.some((row) => row.active_lock || row.suite_release_id)
      : Boolean(body?.environments?.length),
  );
};

export const listAccessPollMs = (body, { inPlace }) =>
  body?.locked && !inPlace ? IDLE_MS : false;

// rl-access, while a trainer session is live, so the header's dot clears.
export const accessPollMs = (body) =>
  (body?.sessions ?? []).some((session) => session.status === "running")
    ? LIVE_MS
    : false;
