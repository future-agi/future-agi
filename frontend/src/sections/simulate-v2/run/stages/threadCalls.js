/*
  Helpers for the chat and email run views: which tool calls sit before which
  turn, where the scenario failed, and how a call reads on one line.
*/

const SETTLED_FAIL = ["failed", "flaky", "grading"];

/**
 * Tool calls by the turn they come before. Like the call timeline, the agent's
 * opening line is a greeting, so call k belongs to the agent's turn k + 1.
 * Returns { [stepIndex]: call[] }.
 */
export const callsBeforeTurns = (steps = [], calls = []) => {
  const out = {};
  const agentAt = steps
    .map((s, i) => (s.role === "agent" ? i : -1))
    .filter((i) => i >= 0)
    .slice(1);
  (calls || []).slice(0, agentAt.length).forEach((c, k) => {
    (out[agentAt[k]] ||= []).push(c);
  });
  return out;
};

/** Email has steps, not speech: calls follow the work steps after the first read. */
export const callsAfterSteps = (steps = [], calls = []) => {
  const out = {};
  const at = steps
    .map((s, i) => (i > 0 && s.kind !== "compose" ? i : -1))
    .filter((i) => i >= 0);
  (calls || []).slice(0, at.length).forEach((c, k) => {
    (out[at[k]] ||= []).push(c);
  });
  return out;
};

/** The step the scenario failed on, among those shown. -1 when none. */
export const flagIndexOf = (task, shown) => {
  const marked = task.steps.findIndex((s) => s.failedHere);
  if (marked >= 0) return marked < shown ? marked : -1;
  const at = task.failStep;
  if (SETTLED_FAIL.includes(task.status) && at != null && at < shown) return at;
  return -1;
};

/** "ok", "slow" or "error": the dot a call gets. */
export const callToneOf = (call) =>
  !call.status || call.status === "ok" || call.status === "success"
    ? "ok"
    : call.status === "slow"
      ? "slow"
      : "error";

const clip = (v, n) => {
  const s = typeof v === "string" ? v : JSON.stringify(v);
  return s.length > n ? `${s.slice(0, n - 1)}…` : s;
};

/** First argument or two, short: `id A-1042`. */
export const shortArgs = (args) =>
  Object.entries(args || {})
    .slice(0, 2)
    .map(([k, v]) => `${k} ${clip(v, 22)}`)
    .join(" · ");

/** What came back: "read 2 rows", "wrote 1 row". */
export const resultOf = (call) =>
  call.rows == null
    ? ""
    : `${call.wrote ? "wrote" : "read"} ${call.rows} ${call.rows === 1 ? "row" : "rows"}`;
