// refetchInterval rules for the RL reads. Each gets the raw API body: it runs before select.

const FIRST_RUN_POLL_MS = 3000;
const LIVE_POLL_MS = 30000;
const IDLE_POLL_MS = 60000;

const isLive = (run) =>
  run?.state === "running" || run?.held_out?.state === "running";

const pollMsFor = (runs) => (runs.some(isLive) ? LIVE_POLL_MS : IDLE_POLL_MS);

export const runsPollMs = (body, { listening }) => {
  if (!body) return false;
  if (listening && !body.count) return FIRST_RUN_POLL_MS;
  return pollMsFor(body.results ?? []);
};

export const workspaceRunsPollMs = (body) =>
  body ? pollMsFor((body.results ?? []).map((row) => row.run)) : false;

export const openRunPollMs = (run) => (run ? pollMsFor([run]) : false);

export const listAccessPollMs = (body, { inPlace }) =>
  body && !inPlace ? IDLE_POLL_MS : false;

// rl-access, while a trainer session is live, so the header's dot clears.
export const accessPollMs = (body) =>
  (body?.sessions ?? []).some((session) => session.status === "running")
    ? LIVE_POLL_MS
    : false;
