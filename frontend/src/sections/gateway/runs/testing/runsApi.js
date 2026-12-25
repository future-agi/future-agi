// Answers the reads of the Runs pages from request-log rows, as the API does:
// a page of runs, one run's totals, and a page of its requests. Use it with
//
//   mockGet.mockImplementation(runsApi(ROWS));

const EMPTY_TEXT = "";

const sum = (rows, field) =>
  rows.reduce((total, row) => total + Number(row[field] || 0), 0);
const isUnpriced = (row) =>
  (row.cost_source ?? row.metadata?.cost_source) === "unpriced";
const start = (row) => Date.parse(row.started_at);
const oldestFirst = (rows) => [...rows].sort((a, b) => start(a) - start(b));
const first = (rows, field) =>
  rows.map((row) => row[field]).find(Boolean) || EMPTY_TEXT;
const every = (rows, field) => [
  ...new Set(rows.map((row) => row[field]).filter(Boolean)),
];

function totals(rows) {
  const priced = rows.filter((row) => !isUnpriced(row));
  const ends = rows.map((row) => start(row) + Number(row.latency_ms || 0));
  return {
    request_count: rows.length,
    error_count: rows.filter((row) => row.is_error).length,
    unpriced_request_count: rows.length - priced.length,
    total_cost: priced.length ? sum(priced, "cost").toFixed(6) : null,
    total_tokens: sum(rows, "total_tokens"),
    total_latency_ms: sum(rows, "latency_ms"),
    first_request_at: rows[0].started_at,
    last_request_at: rows[rows.length - 1].started_at,
    duration_ms: Math.max(...ends) - start(rows[0]),
  };
}

function groupBy(rows, field) {
  const groups = new Map();
  oldestFirst(rows).forEach((row) => {
    const key = row[field] || EMPTY_TEXT;
    groups.set(key, [...(groups.get(key) || []), row]);
  });
  return [...groups.entries()];
}

function serverRun([runId, rows]) {
  return {
    ...totals(rows),
    run_id: runId,
    agent_id: first(rows, "agent_id"),
    workflow: first(rows, "agent_workflow"),
    env: first(rows, "agent_env"),
    framework: first(rows, "agent_framework"),
    parent_run_id: first(rows, "agent_parent_run_id"),
    root_run_id: first(rows, "agent_root_run_id"),
    steps: every(rows, "agent_step"),
    models: every(rows, "model"),
  };
}

const breakdown = (rows, field) =>
  groupBy(rows, field).map(([key, group]) => ({ key, ...totals(group) }));

/** The runs in these rows as the API lists them, newest first. */
export const serverRuns = (rows) =>
  groupBy(rows, "agent_run_id")
    .filter(([runId]) => runId)
    .map(serverRun)
    .sort(
      (a, b) => Date.parse(b.last_request_at) - Date.parse(a.last_request_at),
    );

const pageOf = (rows, { page, limit }) => ({
  data: {
    count: rows.length,
    results: rows.slice((page - 1) * limit, page * limit),
  },
});

// A row holds when it was stored in stored_at; without it, before any list.
function runsPage(rows, params) {
  const asOf = params.as_of || new Date().toISOString();
  const stored = rows.filter((row) => !(row.stored_at > asOf));
  const { data } = pageOf(serverRuns(stored), params);
  return { data: { ...data, as_of: asOf } };
}

export function runsApi(rows) {
  return async (url, { params }) => {
    if (url === "/agentcc/agent-runs/") return runsPage(rows, params);
    const calls = oldestFirst(
      rows.filter((row) => row.agent_run_id === params.run_id),
    );
    if (url === "/agentcc/request-logs/") return pageOf(calls, params);
    if (url !== "/agentcc/agent-runs/summary/")
      throw new Error(`Unexpected read of ${url}`);
    if (calls.length === 0)
      throw Object.assign(new Error("No requests carry this run id"), {
        statusCode: 404,
      });
    const reached = calls.filter((row) => row.error_category !== "denied");
    return {
      data: {
        result: {
          ...serverRun([params.run_id, calls]),
          by_step: breakdown(calls, "agent_step"),
          by_model: breakdown(reached, "model"),
        },
      },
    };
  };
}
