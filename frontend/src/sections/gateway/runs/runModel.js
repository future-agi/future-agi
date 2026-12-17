// Agent runs, built from the request logs that carried a run id (the
// x-agentcc-run-id header). There is no runs endpoint: the list groups the
// newest requests by run, and a run's page reads every request with its id
// through the logs API's run_id filter.

import { sumMoneyValues } from "src/sections/common/format/money";
import { costTotal, isUnpriced } from "../utils/formatters";
import { cleanCost } from "../utils/costNoise";

const text = (value) => (value == null ? "" : String(value).trim());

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

export function runAgentLabel({ agentName, agentId }) {
  const name = typeof agentName === "string" ? agentName.trim() : "";
  if (name && !opaqueAgentId(name)) return name;
  if (!agentId) return "";
  return opaqueAgentId(agentId) ? "Unnamed agent" : agentId;
}

function runAgent(rows) {
  const agentId = rows.map((row) => text(row.agent_id)).find(Boolean) || "";
  const agentName = rows
    .filter((row) => text(row.agent_id) === agentId)
    .map((row) => row.agent_name ?? row.agent?.agent_name)
    .find((name) => typeof name === "string" && name.trim());
  return { agentId, agentName };
}

const num = (value) => {
  const n = Number(value);
  return value != null && value !== "" && Number.isFinite(n) ? n : 0;
};

const time = (iso) => {
  const t = iso ? Date.parse(iso) : NaN;
  return Number.isFinite(t) ? t : null;
};

const isError = (row) => Boolean(row.is_error) || num(row.status_code) >= 400;

function pushUnique(list, value) {
  const v = text(value);
  if (v && !list.includes(v)) list.push(v);
}

function oldestFirst(rows) {
  return [...rows].sort(
    (a, b) => (time(a.started_at) ?? 0) - (time(b.started_at) ?? 0),
  );
}

function span(rows) {
  let start = null;
  let end = null;
  rows.forEach((row) => {
    const t = time(row.started_at);
    if (t == null) return;
    start = start == null ? t : Math.min(start, t);
    end = Math.max(end ?? t, t + num(row.latency_ms));
  });
  return { start, end, durationMs: start == null ? 0 : end - start };
}

// `unpriced` counts the calls the gateway found no price for: each is
// stored at 0, so a cost over them is a floor or unknown, never free
//.
function totals(rows) {
  const sums = rows.reduce(
    (acc, row) => {
      acc.requests += 1;
      acc.errors += isError(row) ? 1 : 0;
      acc.unpriced += isUnpriced(row) ? 1 : 0;
      acc.cost.push(String(cleanCost(num(row.cost))));
      acc.tokens += num(row.total_tokens);
      return acc;
    },
    { requests: 0, errors: 0, unpriced: 0, cost: [], tokens: 0 },
  );
  // Decimal sum: adding floats makes $0.04 + $0.08 read $0.12000000000000001.
  const cost = sumMoneyValues(sums.cost);
  return { ...sums, cost: cost === null ? 0 : Number(cost) };
}

/** A run's or a group's cost as read: { text, title, unknown } (costTotal). */
export function runCost(totalsRow, { cell = false } = {}) {
  return costTotal(cleanCost(totalsRow?.cost), {
    unpriced: totalsRow?.unpriced,
    requests: totalsRow?.requests,
    cell,
  });
}

/** Runs in these requests, newest first. */
export function groupRuns(rows) {
  const byRun = new Map();
  (Array.isArray(rows) ? rows : []).forEach((row) => {
    const runId = text(row.agent_run_id);
    if (!runId) return;
    if (!byRun.has(runId)) byRun.set(runId, []);
    byRun.get(runId).push(row);
  });

  const runs = [...byRun.entries()].map(([runId, calls]) => {
    const ordered = oldestFirst(calls);
    const steps = [];
    const models = [];
    let workflow = "";
    let env = "";
    let parentRunId = "";
    ordered.forEach((row) => {
      pushUnique(steps, row.agent_step);
      pushUnique(models, row.model);
      workflow = workflow || text(row.agent_workflow);
      env = env || text(row.agent_env);
      parentRunId = parentRunId || text(row.agent_parent_run_id);
    });
    const { start, end, durationMs } = span(ordered);
    return {
      runId,
      ...runAgent(ordered),
      workflow,
      env,
      parentRunId,
      steps,
      models,
      ...totals(ordered),
      startedAt: ordered[0]?.started_at ?? null,
      lastAt: ordered[ordered.length - 1]?.started_at ?? null,
      durationMs,
      _sort: end ?? start ?? 0,
    };
  });

  return runs
    .sort((a, b) => (time(b.lastAt) ?? 0) - (time(a.lastAt) ?? 0))
    .map(({ _sort, ...run }) => run);
}

function breakdown(rows, keyOf) {
  const groups = new Map();
  rows.forEach((row) => {
    const key = text(keyOf(row)) || "Not set";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(row);
  });
  return [...groups.entries()].map(([key, group]) => ({
    key,
    ...totals(group),
    latencyMs: group.reduce((sum, row) => sum + num(row.latency_ms), 0),
  }));
}

/** One run's calls on its own time axis, with step and model breakdowns. */
export function summarizeRun(rows) {
  const calls = oldestFirst(Array.isArray(rows) ? rows : []);
  const { start, durationMs } = span(calls);
  const first = (key) =>
    calls.map((row) => text(row[key])).find(Boolean) || null;
  const { agentId, agentName } = runAgent(calls);
  return {
    ...totals(calls),
    agentId: agentId || null,
    agentName,
    workflow: first("agent_workflow"),
    env: first("agent_env"),
    framework: first("agent_framework"),
    parentRunId: first("agent_parent_run_id"),
    rootRunId: first("agent_root_run_id"),
    startedAt: calls[0]?.started_at ?? null,
    totalMs: durationMs,
    calls: calls.map((row) => {
      const t = time(row.started_at);
      return {
        ...row,
        offsetMs: start == null || t == null ? null : t - start,
        durationMs: row.latency_ms == null ? null : num(row.latency_ms),
      };
    }),
    bySteps: breakdown(calls, (row) => row.agent_step),
    // A denied tool call never reached a model, so it has no model bucket.
    byModels: breakdown(
      calls.filter((row) => row.error_category !== "denied"),
      (row) => row.model,
    ),
  };
}
