// Agent runs as the agent-runs API gives them: a run is every request that
// carried one run id (the x-agentcc-run-id header), added up by the server.

import { costTotal } from "../utils/formatters";
import { cleanCost } from "../utils/costNoise";

// Telemetry uses the same field for readable slugs and machine references.
// Keep slugs such as support-agent, but not UUIDs, hashes, ULIDs or numeric IDs.
const opaqueAgentId = (id) =>
  /^\d+$/.test(id) ||
  /(?:^|[:/_-])(?:\{?[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}\}?|[a-f\d]{16,}|[0-7][\dA-HJKMNP-TV-Z]{25}|\d{5,})$/i.test(
    id,
  ) ||
  id
    .split(/[.:/_-]/)
    .some((part) => /^[a-z\d]{20,}$/i.test(part) && /\d/.test(part));

export function runAgentLabel({ agentId }) {
  if (!agentId) return "";
  return opaqueAgentId(agentId) ? "Unnamed agent" : agentId;
}

const time = (iso) => {
  const t = iso ? Date.parse(iso) : NaN;
  return Number.isFinite(t) ? t : null;
};

// `unpriced` counts the calls the gateway found no price for: the server
// leaves them out of the cost, so it is a floor or unknown, never free.
const readTotals = (row) => ({
  requests: row.request_count,
  errors: row.error_count,
  unpriced: row.unpriced_request_count,
  cost: Number(row.total_cost ?? 0),
  tokens: row.total_tokens,
  latencyMs: row.total_latency_ms,
  startedAt: row.first_request_at,
  lastAt: row.last_request_at,
  durationMs: row.duration_ms,
});

/** A run of the runs list. */
export function readRun(row) {
  return {
    ...readTotals(row),
    runId: row.run_id,
    agentId: row.agent_id,
    workflow: row.workflow,
    env: row.env,
    framework: row.framework,
    parentRunId: row.parent_run_id,
    rootRunId: row.root_run_id,
    steps: row.steps,
    models: row.models,
  };
}

const readGroups = (groups) =>
  groups.map((group) => ({
    ...readTotals(group),
    key: group.key || "Not set",
  }));

/** One run with its step and model breakdowns. */
export function readRunSummary(row) {
  return {
    ...readRun(row),
    bySteps: readGroups(row.by_step),
    byModels: readGroups(row.by_model),
  };
}

/** A run's or a group's cost as read: { text, title, unknown } (costTotal). */
export function runCost(totals, { cell = false } = {}) {
  return costTotal(cleanCost(totals?.cost), {
    unpriced: totals?.unpriced,
    requests: totals?.requests,
    cell,
  });
}

/** A run's calls, each at its offset from the run's start. */
export function timelineCalls(rows, startedAt) {
  const start = time(startedAt);
  return rows.map((row) => {
    const t = time(row.started_at);
    return {
      ...row,
      offsetMs: start == null || t == null ? null : t - start,
      durationMs: row.latency_ms == null ? null : Number(row.latency_ms),
    };
  });
}
