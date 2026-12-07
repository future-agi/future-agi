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
// evals. Real columns (pass rate, tasks, avg duration) come from the executions
// row; per-eval scores come from that run's kpis (or, under the QA switch, from
// the mock run itself). Tokens and cost have no field on the runs list, so they
// are null here and render as a dashed cell, never a fabricated number.

// One run → the summary table's row shape. `scores` is the run's {evalId: 0–100}
// map (kpis-derived for a real run, inline for a mock one); absent → {}.
export function buildSummaryRow(run, scores) {
  const total = run?.total ?? 0;
  return {
    id: run?.id,
    executionId: run?.executionId ?? run?.id,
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
    runState: run?.runState ?? run?.status,
    stoppable: !!run?.stoppable,
    unfinished: run?.unfinished ?? null,
    at: run?.finishedAt || run?.startedAt || null,
    tasks: total,
    scenarioCount: run?.scenarioCount ?? null,
    scenarioIds: run?.scenarioIds ?? [],
    trials: run?.trials ?? 1,
    // Null when no call passed or failed.
    passRate: run?.passRate,
    scenarioPassRate: run?.scenarioPassRate ?? null,
    scenarioCounts: run?.scenarioCounts ?? null,
    previousRunId: run?.previousRunId ?? null,
    deltaScenarioPassRate: run?.deltaScenarioPassRate ?? null,
    deltaFlaky: run?.deltaFlaky ?? null,
    durationS: run?.durationS ?? null,
    scores: scores || {},
    tokens: null,
    cost: null,
  };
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
