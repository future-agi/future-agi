// The dataset's score trend: one line per evaluator, one point per finished
// run in time order. The server (GET datasets/{id}/experiment-trend/) reads
// the stored run summaries; this only shapes them for the chart.

const runName = (run) =>
  [run.label, run.name].filter(Boolean).join(" ") || run.run_id;

/** `{categories, series, baselineIndex, runs}` for the chosen evaluators. */
export function trendChartModel(trend, selectedKeys) {
  const runs = trend?.runs ?? [];
  const chosen = new Set(selectedKeys);
  const evaluators = (trend?.evaluators ?? []).filter((e) => chosen.has(e.key));
  const index = new Map(runs.map((run, i) => [run.run_id, i]));
  const series = evaluators.map((evaluator) => {
    const data = runs.map(() => null);
    const counts = runs.map(() => null);
    evaluator.points.forEach((point) => {
      const i = index.get(point.run_id);
      if (i === undefined) return;
      data[i] = point.value;
      counts[i] = point.n;
    });
    return {
      key: evaluator.key,
      name: evaluator.name,
      kind: evaluator.kind,
      data,
      counts,
    };
  });
  return {
    runs,
    categories: runs.map((run) => run.label || runName(run)),
    series,
    baselineIndex: runs.findIndex((run) => run.is_baseline),
  };
}

/** Lines are percentages for pass rates and plain numbers for means. */
export const formatTrendValue = (kind, value) =>
  value == null
    ? "–"
    : kind === "pass_rate"
      ? `${(value * 100).toFixed(1)}%`
      : String(Math.round(value * 1000) / 1000);

export const tooltipLine = (run, series, i) =>
  `${runName(run)}: ${formatTrendValue(series.kind, series.data[i])} · ${
    series.counts[i] ?? 0
  } rows`;

/** Every evaluator is shown until the viewer narrows the picker. */
export const defaultSelection = (trend) =>
  (trend?.evaluators ?? []).map((e) => e.key);
