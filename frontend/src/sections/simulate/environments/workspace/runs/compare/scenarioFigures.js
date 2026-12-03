// A scenario line's figures when its runs ran several trials: each figure is
// the mean over the run's trials, and its change is measured against the
// baseline's mean the way the server measures a call's change.
// shortcut: averaged in the browser from the trials this response already
// holds; swap for server scenario aggregates once compare-runs sends them.

const FIGURES = [
  "csat",
  "turns",
  "latencyMs",
  "stopLatencyMs",
  "aiInterruptions",
  "tokens",
];
// The diff's measure name for each figure, and whether less is better (the
// server's LOWER_IS_BETTER).
const MEASURE = {
  csat: ["csat", false],
  turns: ["turns", true],
  latencyMs: ["latency", true],
  stopLatencyMs: ["stopLatency", true],
  aiInterruptions: ["aiInterruptions", true],
  tokens: ["tokens", true],
};

const mean = (values) => {
  const nums = values.filter((v) => typeof v === "number");
  return nums.length ? nums.reduce((a, b) => a + b, 0) / nums.length : null;
};

const callsOf = (row, runId) =>
  (row.trials ?? []).flatMap((trial) => trial.calls[runId] ?? []);

// `better` is null for a run not comparable with the baseline, as the server sends it.
const change = (after, before, lowerIsBetter, judged = true) => {
  if (after == null || before == null || after === before) return null;
  const up = after > before;
  return {
    up,
    better: judged ? up !== lowerIsBetter : null,
    change: Math.abs(after - before),
  };
};

/**
 * The run's trials of a scenario as one call: mean figures and eval scores,
 * with a `diff` against the baseline's mean. Null when the run has no call.
 * `judged` is false for a run not comparable with the baseline.
 */
export function scenarioFigures(row, runId, baselineId, judged = true) {
  const calls = callsOf(row, runId);
  if (!calls.length) return null;
  const base = runId === baselineId ? [] : callsOf(row, baselineId);
  // Rounded the way each cell shows it, so a change never reads finer.
  const ROUND = {
    csat: 10,
    turns: 1,
    tokens: 1,
    aiInterruptions: 1,
    latencyMs: 1,
    stopLatencyMs: 1,
  };
  const figureOf = (list, key) => {
    const value = mean(list.map((c) => c[key]));
    if (value == null || !ROUND[key]) return value;
    return Math.round(value * ROUND[key]) / ROUND[key];
  };
  const figures = Object.fromEntries(
    FIGURES.map((key) => [key, figureOf(calls, key)]),
  );
  const evalIds = [
    ...new Set(calls.flatMap((c) => (c.evalResults ?? []).map((r) => r.id))),
  ];
  const scoreOf = (list, id) =>
    mean(list.map((c) => c.evalResults?.find((r) => r.id === id)?.score));
  const evalResults = evalIds.map((id) => {
    const first = calls
      .flatMap((c) => c.evalResults ?? [])
      .find((r) => r.id === id);
    // An average has no one call's reason or label behind it.
    return { ...first, score: scoreOf(calls, id), reason: null, label: null };
  });
  const diff = base.length
    ? {
        was: null,
        subGoals: null,
        measures: Object.fromEntries(
          FIGURES.map((key) => {
            const [measure, lower] = MEASURE[key];
            return [
              measure,
              change(figures[key], figureOf(base, key), lower, judged),
            ];
          }),
        ),
        evals: Object.fromEntries(
          evalIds.map((id) => [
            id,
            // Eval changes are in points, as the server words them.
            change(
              scoreOf(calls, id) == null
                ? null
                : Math.round(scoreOf(calls, id) * 100),
              scoreOf(base, id) == null
                ? null
                : Math.round(scoreOf(base, id) * 100),
              false,
              judged,
            ),
          ]),
        ),
      }
    : null;
  return { ...calls[0], ...figures, evalResults, diff };
}
