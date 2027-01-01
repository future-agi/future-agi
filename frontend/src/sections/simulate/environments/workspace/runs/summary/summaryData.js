import { STATUS_META } from "../runs.constants";
import { formatAgentVersionLabel } from "../agentVersionLabel";

// A backend score key ("task_success") → a display name ("Task success"). The
// kpis payload keys the eval metrics by snake_case; the graph legend and the
// table header want the human label. Sentence case (first word capitalised
// only), matching the designer.
function humanizeEvalKey(key) {
  const s = String(key).replace(/[_-]+/g, " ").trim();
  return s.charAt(0).toUpperCase() + s.slice(1);
}

// Pure adapters for the Runs summary — the populated Runs tab's graph + table.
//
// A summary row is one completed run, read against the environment's applied
// evals. Real columns (pass rate, tasks, avg duration, tokens, cost) come from
// the executions row; per-eval scores come from that run's kpis (or, under the
// QA switch, from the mock run itself). When a run has no tokens or cost, they
// stay null and render as a dashed cell, never a fabricated number.

// One run → the summary table's row shape. `scores` is the run's {evalId: 0–100}
// map (kpis-derived for a real run, inline for a mock one); absent → {}.
export function buildSummaryRow(run, scores) {
  const total = run?.total ?? 0;
  return {
    id: run?.id,
    executionId: run?.adaptationJobId ? null : run?.executionId ?? run?.id,
    adaptationJobId: run?.adaptationJobId,
    compositionId: run?.compositionId,
    statusLabel: run?.statusLabel,
    canCancel: run?.canCancel,
    ordinal: run?.ordinal,
    label: run?.label,
    agentVersion: run?.agentVersion ?? null,
    pinnedAgentVersion: run?.pinnedAgentVersion ?? null,
    environmentVersion: run?.environmentVersion ?? null,
    suiteVersion: run?.suiteVersion ?? null,
    split: run?.split ?? null,
    lockedVersion: run?.lockedVersion ?? null,
    agentDiffers: Boolean(run?.agentDiffers),
    status: run?.status,
    lifecycleState: run?.runState ?? null,
    runState: run?.runState ?? run?.status,
    capacityQueue: run?.capacityQueue ?? null,
    statusReason: run?.statusReason ?? null,
    stop: run?.stop ?? null,
    stoppable: !!run?.stoppable,
    unfinished: run?.unfinished ?? null,
    startedFrom: run?.startedFrom ?? null,
    startedBy: run?.startedBy ?? null,
    at: run?.finishedAt || run?.startedAt || null,
    tasks: run?.adaptationJobId ? null : total,
    scenarioCount: run?.scenarioCount ?? null,
    scenarioIds: run?.scenarioIds ?? [],
    trials: run?.trials ?? 1,
    // Null when no call passed or failed.
    passRate: run?.passRate,
    passPassed: run?.passPassed ?? null,
    passMeasured: run?.passMeasured ?? null,
    scenarioPassRate: run?.scenarioPassRate ?? null,
    scenarioCounts: run?.scenarioCounts ?? null,
    previousRunId: run?.previousRunId ?? null,
    deltaScenarioPassRate: run?.deltaScenarioPassRate ?? null,
    deltaFlaky: run?.deltaFlaky ?? null,
    defaultBaseline: run?.defaultBaseline ?? null,
    durationS: run?.durationS ?? null,
    scores: scores || {},
    tokens:
      typeof run?.tokens === "number" && Number.isFinite(run.tokens)
        ? run.tokens
        : null,
    cost: run?.cost ?? null,
  };
}

// Identity key for the environment + scenario version pairing a run used.
// Runs only compare against a baseline that shares both versions.
export function versionKeyOf(row) {
  const envKey =
    row?.environmentVersion?.id ?? row?.environmentVersion?.label ?? "";
  const suiteKey = row?.suiteVersion?.id ?? row?.suiteVersion?.label ?? "";
  return `${envKey}::${suiteKey}`;
}

export function sameRunVersion(a, b, versionOf = versionKeyOf) {
  return Boolean(a && b) && versionOf(a) === versionOf(b);
}

const NON_BASELINE_STATES = new Set([
  "queued",
  "waiting_for_capacity",
  "booting",
  "running",
  "grading",
  "cancelling",
  "stop_requested",
  "stopped",
  "stop_unconfirmed",
  "cleanup_failed",
  "cancelled",
  "timed_out",
  "error",
]);

// Whether a row finished with measured results, so it can serve as (or be read
// against) a baseline.
export function isFinishedBaselineCandidate(row) {
  if (!row) return false;
  if (row.lifecycleState != null) {
    if (row.lifecycleState !== "finished") return false;
  } else if (NON_BASELINE_STATES.has(row.runState)) {
    return false;
  }
  return row.passRate != null || row.scenarioPassRate != null;
}

// The baseline run `row` measures its changes against: the user's picked
// baseline (when finished, scored and on the same environment & scenario
// version), else the server-resolved `row.defaultBaseline` when older.
export function baselineForRow(row, pickedBaseline = null) {
  if (!isFinishedBaselineCandidate(row)) return null;
  if (isFinishedBaselineCandidate(pickedBaseline)) {
    if (pickedBaseline.id === row.id) return null;
    return sameRunVersion(pickedBaseline, row) ? pickedBaseline : null;
  }
  const base = row.defaultBaseline;
  if (!base || base.id === row.id) return null;
  return base.ordinal != null &&
    row.ordinal != null &&
    base.ordinal < row.ordinal
    ? base
    : null;
}

// Row ids marked with the `Baseline` chip: the valid picked baseline, else
// rows whose server-resolved `defaultBaseline` is the row itself.
export function baselineRowIds(rows, pickedBaseline = null) {
  if (isFinishedBaselineCandidate(pickedBaseline)) {
    return new Set([pickedBaseline.id]);
  }
  const list = Array.isArray(rows) ? rows : [];
  return new Set(
    list
      .filter((r) => Boolean(r?.id) && r.defaultBaseline?.id === r.id)
      .map((r) => r.id),
  );
}

export function formatEnvironmentVersionLabel(row) {
  const parts = [
    row?.environmentVersion?.label &&
      `environment ${row.environmentVersion.label}`,
    row?.suiteVersion?.label && `scenarios ${row.suiteVersion.label}`,
  ].filter(Boolean);
  return parts.length ? parts.join(" · ") : null;
}

export function statusLabelOf(runState) {
  if (!runState) return null;
  if (STATUS_META[runState]?.label) return STATUS_META[runState].label;
  return humanizeEvalKey(runState);
}

export function runFilterFacets(row) {
  const agent = formatAgentVersionLabel(
    row?.pinnedAgentVersion,
    row?.agentVersion,
  );
  const status = statusLabelOf(row?.runState);
  const env = formatEnvironmentVersionLabel(row);
  return {
    agent: agent && agent !== "N/A" ? [agent] : [],
    status: status ? [status] : [],
    env: env ? [env] : [],
    via: row?.startedFrom ? [row.startedFrom] : [],
    startedBy: row?.startedBy ? [row.startedBy] : [],
  };
}

// Filter schema for the runs bar: only properties shown in the table, hiding
// any property with no choices in the index or active filters.
export function buildRunFilterFields(rows, activeFilters = {}) {
  const list = Array.isArray(rows) ? rows : [];
  const active =
    activeFilters && typeof activeFilters === "object" ? activeFilters : {};
  const activeValuesFor = (key) => {
    const pos = Array.isArray(active[key]) ? active[key] : [];
    const neg = Array.isArray(active[`${key}_not`]) ? active[`${key}_not`] : [];
    return [...pos, ...neg];
  };
  const choicesFor = (key) => [
    ...new Set([
      ...list.flatMap((r) => runFilterFacets(r)[key] || []),
      ...activeValuesFor(key),
    ]),
  ];
  return [
    {
      value: "agent",
      label: "Agent version",
      type: "enum",
      choices: choicesFor("agent").sort(),
    },
    {
      value: "status",
      label: "Status",
      type: "enum",
      choices: choicesFor("status"),
    },
    {
      value: "env",
      label: "Environment version",
      type: "enum",
      choices: choicesFor("env"),
    },
    {
      value: "via",
      label: "Started from",
      type: "enum",
      choices: choicesFor("via"),
    },
    {
      value: "startedBy",
      label: "Started by",
      type: "enum",
      choices: choicesFor("startedBy").sort(),
    },
  ].filter((field) => field.choices.length > 0);
}

export function countRunFilters(filters) {
  if (!filters || typeof filters !== "object") return 0;
  return Object.values(filters).reduce(
    (sum, vals) => sum + (Array.isArray(vals) ? vals.length : 0),
    0,
  );
}

export function normalizeRunFilters(result) {
  return result && typeof result === "object" && !Array.isArray(result)
    ? result
    : {};
}

export function matchesRunFilters(row, filters) {
  if (!filters || typeof filters !== "object") return true;
  const facets = runFilterFacets(row);
  return Object.entries(filters).every(([key, vals]) => {
    if (!Array.isArray(vals) || vals.length === 0) return true;
    const negative = key.endsWith("_not");
    const field = negative ? key.slice(0, -4) : key;
    const rowVals = facets[field] || [];
    return negative
      ? vals.every((v) => !rowVals.includes(v))
      : vals.some((v) => rowVals.includes(v));
  });
}

// Distinct scenarios the runs covered. Runs that carry no ids (older or mock
// runs) can't add to the union, so they are skipped; only when no run has ids
// does the environment total stand in.
export function countCoveredScenarios(rows, fallback) {
  const keyed = (rows || []).filter((r) => r?.scenarioIds?.length);
  if (!keyed.length) return fallback;
  return new Set(keyed.flatMap((r) => r.scenarioIds)).size;
}

// The environment's eval set for the summary, derived from the union of the
// runs' score keys (first-seen order) — so the graph lines and the table's eval
// columns come from the same source the scores do, and always agree. Each entry
// carries a humanised name and a stable identity colour index (resolved against the data palette). No scores → no evals.
export function deriveEvals(rows) {
  const seen = [];
  (rows || []).forEach((r) => {
    Object.keys(r?.scores || {}).forEach((key) => {
      if (!seen.includes(key)) seen.push(key);
    });
  });
  return seen.map((id, i) => ({
    id,
    name: humanizeEvalKey(id),
    colorIndex: i,
  }));
}

// The graph series: one line per applied eval, its data the eval's score for
// each run in chronological order (a null gap where a run never scored it, so
// the line breaks rather than inventing a point). No applied evals → no series.
export function buildEvalSeries(rowsChrono, evals) {
  return (evals || []).map((e) => ({
    id: e.id,
    name: e.name,
    colorIndex: e.colorIndex,
    data: (rowsChrono || []).map((r) => {
      const v = r?.scores?.[e.id];
      return v == null ? null : v;
    }),
  }));
}
