// The API behind the Runs pages, for their tests: a test gives request rows,
// the logs list answers them as they are and the runs list grouped by run, in
// the shape GET /agentcc/request-logs/runs/ answers (AgentccRunSerializer in
// futureagi/agentcc/serializers/request_log.py).

export const LOGS_URL = "/agentcc/request-logs/";
export const RUNS_URL = "/agentcc/request-logs/runs/";
export const RUN_ENDPOINTS = {
  gateway: { requestLogs: LOGS_URL, requestLogRuns: () => RUNS_URL },
};

const unique = (values) => [...new Set(values.filter(Boolean))];
const isUnpriced = (row) =>
  (row.cost_source || row.metadata?.cost_source) === "unpriced";

/** The grouped runs of these request rows, last active first. */
export function apiRuns(rows) {
  const byRun = new Map();
  rows
    .filter((row) => row.agent_run_id)
    .forEach((row) => {
      const calls = byRun.get(row.agent_run_id) || [];
      byRun.set(row.agent_run_id, [...calls, row]);
    });
  return [...byRun.entries()]
    .map(([runId, unordered]) => {
      const calls = [...unordered].sort(
        (a, b) => Date.parse(a.started_at) - Date.parse(b.started_at),
      );
      const priced = calls.filter((row) => !isUnpriced(row));
      const first = (key) => calls.map((row) => row[key]).find(Boolean) ?? null;
      const starts = calls.map((row) => Date.parse(row.started_at));
      return {
        run_id: runId,
        agent_id: first("agent_id"),
        workflow: first("agent_workflow"),
        env: first("agent_env"),
        parent_run_id: first("agent_parent_run_id"),
        steps: unique(calls.map((row) => row.agent_step)),
        models: unique(calls.map((row) => row.model)),
        request_count: calls.length,
        error_count: calls.filter(
          (row) => row.is_error || Number(row.status_code) >= 400,
        ).length,
        unpriced_request_count: calls.length - priced.length,
        // A decimal sum, as the database answers it.
        total_cost: priced.length
          ? priced
              .reduce((sum, row) => sum + Number(row.cost || 0), 0)
              .toFixed(6)
          : null,
        total_tokens: calls.reduce((sum, r) => sum + (r.total_tokens || 0), 0),
        first_request_at: calls[0].started_at,
        last_request_at: calls[calls.length - 1].started_at,
        duration_ms:
          Math.max(...starts.map((at, i) => at + (calls[i].latency_ms || 0))) -
          Math.min(...starts),
      };
    })
    .sort(
      (a, b) => Date.parse(b.last_request_at) - Date.parse(a.last_request_at),
    );
}

export const runsPage = (rows, over = {}) => {
  const results = apiRuns(rows);
  return {
    count: results.length,
    next: null,
    previous: null,
    results,
    total_pages: 1,
    current_page: 1,
    unrecorded_request_count: 0,
    ...over,
  };
};

/** axios.get for both lists; `count` is the logs list's. */
export const serveRequests =
  (rows, { count = rows.length, page } = {}) =>
  async (url) => ({
    data: url === RUNS_URL ? runsPage(rows, page) : { count, results: rows },
  });
