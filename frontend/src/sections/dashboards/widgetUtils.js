import { formatExactMoney } from "src/sections/common/format/money";
import { getExactAggregationReadState } from "src/utils/queryReadState";

export const DEFAULT_DECIMALS = 2;

// Eval score distribution. The query returns equal-width score buckets for one
// numeric trace eval; these helpers mirror the backend's rules for that query.
export const DISTRIBUTION_CHART_TYPE = "distribution";
export const DISTRIBUTION_QUERY_MODE = "distribution";

const DISTRIBUTION_OUTPUT_TYPES = new Set(["SCORE", "NUMERIC"]);
export const TRACE_METRIC_SOURCES = new Set(["traces", "both", "all"]);

export const isDistributionQuery = (queryConfig) =>
  queryConfig?.query_mode === DISTRIBUTION_QUERY_MODE;

export const isDistributionMetric = (metric) => {
  const type = metric?.type || metric?.category;
  // A missing output type is read as a score, as the backend does.
  const outputType = String(
    metric?.output_type || metric?.outputType || "SCORE",
  ).toUpperCase();
  return (
    ["eval_metric", "evalMetric"].includes(type) &&
    TRACE_METRIC_SOURCES.has(metric?.source || "traces") &&
    DISTRIBUTION_OUTPUT_TYPES.has(outputType)
  );
};

// Breakdowns count only once they have an id, as in the query that is sent.
export const getDistributionConfigError = (metrics = [], breakdowns = []) => {
  if (metrics.length !== 1) {
    return "A score distribution needs exactly one eval metric.";
  }
  if (!isDistributionMetric(metrics[0])) {
    return "A score distribution needs a trace eval with a numeric score.";
  }
  if (breakdowns.some((breakdown) => breakdown?.id)) {
    return "A score distribution cannot be broken down. Remove the breakdown.";
  }
  return null;
};

// Buckets hold row counts, so the query always counts. A histogram covers the
// whole time range in one, so it sends no granularity.
export const buildDistributionQueryConfig = ({
  granularity: _granularity,
  ...queryConfig
}) => ({
  ...queryConfig,
  query_mode: DISTRIBUTION_QUERY_MODE,
  metrics: (queryConfig.metrics || []).map((metric) => ({
    ...metric,
    aggregation: "count",
  })),
});

// Bucket edges arrive unrounded. Keep enough decimals to tell neighbouring
// edges apart and drop the float noise past that.
const formatBucketEdge = (value, width) => {
  const decimals =
    width > 0
      ? Math.min(6, Math.max(0, Math.ceil(-Math.log10(width)) + 1))
      : 6;
  return String(Number(value.toFixed(decimals)));
};

export const formatDistributionBucketLabel = (point) => {
  const start = Number(point?.bucket_start);
  const end = Number(point?.bucket_end);
  if (
    point?.bucket_start == null ||
    point?.bucket_end == null ||
    !Number.isFinite(start) ||
    !Number.isFinite(end)
  ) {
    return "Unknown range";
  }
  const width = end - start;
  const from = formatBucketEdge(start, width);
  return width > 0 ? `${from}–${formatBucketEdge(end, width)}` : from;
};

export const formatDistributionCount = (value) => {
  const count = Number(value);
  return Number.isFinite(count)
    ? count.toLocaleString(undefined, { maximumFractionDigits: 0 })
    : "-";
};

export const describeUnscoredEvaluations = (count) => {
  const total = Number(count) || 0;
  if (total <= 0) return null;
  return total === 1
    ? "1 evaluation without a numeric score is not shown."
    : `${formatDistributionCount(total)} evaluations without a numeric score are not shown.`;
};

// When every score is equal the backend returns ten zero-width buckets with
// all rows in the first. One bar at that score says the same thing without
// ten identical labels.
const toDistributionPoints = (data) => {
  const points = data.map((point) => ({
    x: formatDistributionBucketLabel(point),
    y: point.value != null ? Number(point.value) : null,
    bucketStart: point.bucket_start,
    bucketEnd: point.bucket_end,
  }));
  const [first] = points;
  const allAtOneScore =
    points.length > 1 &&
    points.every(
      (point) =>
        point.bucketStart === first.bucketStart &&
        point.bucketEnd === first.bucketStart,
    );
  if (!allAtOneScore) return points;
  return [
    {
      ...first,
      y: points.reduce((total, point) => total + (point.y || 0), 0),
    },
  ];
};

export const getDashboardMetricSeriesState = (
  metrics = [],
  { distribution = false } = {},
) => {
  const metricReadStates = (Array.isArray(metrics) ? metrics : []).map(
    (metric) => ({
      metric,
      readState: getExactAggregationReadState(metric),
    }),
  );
  const hasSampledMetrics = metricReadStates.some(
    ({ readState }) => readState === "sampled",
  );
  const hasDegradedMetrics = metricReadStates.some(
    ({ readState }) => readState === "degraded" || readState === "error",
  );
  const hasPendingMetrics = metricReadStates.some(
    ({ readState }) => readState === "pending",
  );
  const hasUnavailableMetrics =
    hasSampledMetrics || hasDegradedMetrics || hasPendingMetrics;
  const renderableMetrics = hasUnavailableMetrics
    ? []
    : metricReadStates.filter(({ readState }) => readState === "complete");
  const series = [];

  // Rank each copy of a repeated metric (same id and aggregation) by how many
  // copies follow it in the response, which keeps query order. See
  // makeSeriesKey for why the last copy gets rank 0.
  const duplicateRanks = new Map();
  const laterCopies = new Map();
  for (let i = metricReadStates.length - 1; i >= 0; i -= 1) {
    const entry = metricReadStates[i];
    const identity = makeSeriesKey(entry.metric, "");
    const rank = laterCopies.get(identity) ?? 0;
    laterCopies.set(identity, rank + 1);
    duplicateRanks.set(entry, rank);
  }

  for (const [metricIndex, entry] of renderableMetrics.entries()) {
    const { metric } = entry;
    const duplicateRank = duplicateRanks.get(entry);
    for (const metricSeries of metric.series || []) {
      const isSingleMetric = renderableMetrics.length === 1;
      let name;
      if (metricSeries.name === "total") {
        name = `${metric.name} (${metric.aggregation})`;
      } else if (isSingleMetric) {
        name = metricSeries.name;
      } else {
        name = `${metric.name} / ${metricSeries.name} (${metric.aggregation})`;
      }
      series.push({
        name,
        key: makeSeriesKey(metric, metricSeries.name, duplicateRank),
        // The key a selection saved before ranks existed holds for this series.
        legacyKey: makeSeriesKey(metric, metricSeries.name),
        metricIndex,
        metricName: metric.name,
        aggregation: metric.aggregation,
        aggregateValue: metricSeries.aggregate_value,
        // The API caps breakdowns and reports the pre-cap count per metric.
        seriesTotal: metric.series_total ?? null,
        seriesTruncated: metric.series_truncated === true,
        seriesShown: metric.series_shown,
        unit: UNIT_LESS_AGGREGATIONS.has(metric.aggregation)
          ? ""
          : metric.unit ?? "",
        breakdownName: metricSeries.name,
        // Distribution points carry score bucket bounds, not a timestamp.
        data: distribution
          ? toDistributionPoints(metricSeries.data || [])
          : (metricSeries.data || []).map((point) => ({
              x: new Date(point.timestamp).getTime(),
              y: point.value != null ? Number(point.value) : null,
              // Preserve advisory metadata only when present. Ordinary chart
              // point shapes stay unchanged; persisted metric cards use the
              // same series.
              ...(Object.hasOwn(point, "ci_low") ||
              Object.hasOwn(point, "ci_reason")
                ? {
                    ci_low: point.ci_low,
                    ci_high: point.ci_high,
                    ci_reason: point.ci_reason,
                  }
                : {}),
            })),
      });
    }
  }

  return {
    metricReadStates,
    renderableMetrics,
    series,
    hasSampledMetrics,
    hasDegradedMetrics,
    hasPendingMetrics,
  };
};

/**
 * A missing aggregate bucket is not a zero, and nothing is drawn for it. Apex
 * still emits a node per point it is handed, so a minute-granularity range
 * spends thousands of nodes on buckets that render nothing (TH-7757) — a column
 * chart over five days drew 7,201 paths for 36 observed values.
 *
 * How they are dropped depends on stacking, and the difference is not cosmetic:
 *
 * - Unstacked, each series is positioned by its own point's x, so each may drop
 *   its own empty buckets. A line then connects across the gap, which is the
 *   behaviour line and area charts have always had.
 * - Stacked, ApexCharts sums BY ARRAY INDEX, not by x. The backend pads every
 *   series over one shared bucket list precisely so index j is the same instant
 *   everywhere. Filtering per series destroys that: a series would land on the
 *   baseline and cover its neighbour instead of resting on it, and the stacked
 *   totals Apex derives would be wrong. So only buckets that no series reported
 *   are dropped, which keeps every series the same length and still collapses
 *   the sparse case. A series that did not report a kept bucket is padded with
 *   a zero, because a null in the stack baseline makes the next series render
 *   above the grid, and the pad is marked `absent` so the tooltip can still
 *   say the bucket had no data (`isAbsentChartPoint`).
 *
 * Either way the exact response is untouched for the table, the CSV export and
 * the metric card, which all distinguish "no data" from zero.
 */
export const getPlottedChartSeries = (
  series = [],
  { stacked = false } = {},
) => {
  const rows = Array.isArray(series) ? series : [];

  if (!stacked) {
    return rows.map((item) => ({
      ...item,
      data: (item?.data || []).filter((point) => point?.y != null),
    }));
  }

  const width = rows.reduce(
    (widest, item) => Math.max(widest, item?.data?.length || 0),
    0,
  );
  const kept = [];
  for (let index = 0; index < width; index += 1) {
    if (!rows.some((item) => item?.data?.[index]?.y != null)) continue;
    // Carry the bucket's own x so a series missing this index can still be
    // padded at the right instant rather than collapsing the row.
    kept.push({
      index,
      x: rows.find((item) => item?.data?.[index])?.data?.[index]?.x,
    });
  }
  return rows.map((item) => ({
    ...item,
    data: kept.map(({ index, x }) => {
      const point = item?.data?.[index];
      const y = point?.y;
      const at = point ? point.x : x;
      return Number.isFinite(y) ? { x: at, y } : { x: at, y: 0, absent: true };
    }),
  }));
};

/**
 * Whether the stacked point Apex is asking about is a pad added by
 * `getPlottedChartSeries` rather than a value the backend reported. `w` is the
 * chart context Apex passes to its formatters.
 */
export const isAbsentChartPoint = (w, seriesIndex, dataPointIndex) =>
  w?.config?.series?.[seriesIndex]?.data?.[dataPointIndex]?.absent === true;

/**
 * Past this many plotted points, ApexCharts' draw-in animation stops paying for
 * itself: it re-serialises the entire SVG path on every frame, so its cost
 * scales with the point count rather than with the amount of real data. A
 * minute-granularity widget spanning days carries thousands of buckets and
 * blocks the main thread for seconds per frame (TH-7757). Past the budget the
 * chart is drawn in a single static pass, and its dense series lose their
 * resting markers (`getChartMarkerSizes`).
 */
export const CHART_DENSE_POINT_BUDGET = 400;

/**
 * On a chart past the budget, a series with more points than this draws no
 * resting markers. Apex emits a node per point for any series with a marker
 * size, and past a few dozen dots across a widget they overlap into the line
 * anyway. A sparser series keeps them: on a few points spread over a long
 * range they are the only thing showing where observations sit, and without
 * them the line reads as continuous data.
 */
export const CHART_MARKER_SERIES_LIMIT = 60;

export const countPlottedPoints = (series = []) =>
  (Array.isArray(series) ? series : []).reduce(
    (total, item) => total + (item?.data?.length || 0),
    0,
  );

export const isDenseChartSeries = (series = []) =>
  countPlottedPoints(series) > CHART_DENSE_POINT_BUDGET;

/**
 * Apex `markers.size` for the plotted series: `size` for all of them within
 * the budget, otherwise one size per series with 0 for each dense one. A
 * per-series 0 is what actually keeps the nodes out: any `markers.discrete`
 * entry makes Apex draw a node for every point of every series.
 */
export const getChartMarkerSizes = (series = [], size = 0) => {
  if (!size || !isDenseChartSeries(series)) return size;
  return series.map((item) =>
    (item?.data?.length || 0) > CHART_MARKER_SERIES_LIMIT ? 0 : size,
  );
};

/**
 * Empty buckets are dropped before plotting, so the points alone describe only
 * the stretch that reported values — left to infer the axis from them, Apex
 * collapses a week-long widget onto the three days that happen to have data
 * (TH-7757). The response states the window the backend actually queried,
 * independently of which buckets survived, so pin the axis to that instead: an
 * empty stretch then reads as empty rather than vanishing.
 *
 * Returns null when the response omits or malforms the window, leaving Apex to
 * fall back to its own inference rather than rendering an inverted axis.
 */
export const getChartTimeWindow = (result) => {
  const start = Date.parse(result?.time_range?.start ?? "");
  const end = Date.parse(result?.time_range?.end ?? "");
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start)
    return null;

  // The window is the instant the query resolved to, but buckets snap to the
  // start of their period, so the first bucket precedes it by up to a full
  // granularity step. Pinning the axis at the raw instant puts that bucket
  // outside the grid, where it is drawn off-canvas and silently lost.
  let first = null;
  let last = null;
  for (const metric of result?.metrics || []) {
    for (const item of metric?.series || []) {
      const data = item?.data || [];
      if (!data.length) continue;
      const head = Date.parse(data[0]?.timestamp ?? "");
      const tail = Date.parse(data[data.length - 1]?.timestamp ?? "");
      if (Number.isFinite(head) && (first === null || head < first))
        first = head;
      if (Number.isFinite(tail) && (last === null || tail > last)) last = tail;
    }
  }

  return {
    min: first === null ? start : Math.min(start, first),
    max: last === null ? end : Math.max(end, last),
  };
};

/**
 * A widget's table renders one cell per bucket per series, and a
 * minute-granularity widget spanning days carries thousands of buckets
 * (TH-7757).
 *
 * A table that already fits renders every bucket, empty ones included: a gap in
 * a short range is information the reader wants. Only once the range is too
 * long to read at all do empty buckets get dropped, which leaves the observed
 * buckets adjacent instead of stranded in a wall of dashes; whatever survives is
 * then capped so a dense series cannot render an unbounded table either. CSV
 * export builds from the full response and is deliberately left alone.
 */
export const TABLE_BUCKET_LIMIT = 500;

/**
 * How a table should describe what it left out, or null when it left out
 * nothing. Shared so the three tables cannot drift apart in wording: a capped
 * table says which end it kept, one that only dropped empty buckets does not
 * claim to have truncated.
 */
export const describeTableBuckets = ({
  shown,
  total,
  omitted,
  truncated,
} = {}) => {
  if (!omitted || omitted <= 0) return null;
  const kept = Number(shown || 0).toLocaleString();
  const all = Number(total || 0).toLocaleString();
  return truncated
    ? `latest ${kept} of ${all} buckets`
    : `${kept} of ${all} buckets`;
};

export const getTableBucketPlan = (
  series = [],
  { limit = TABLE_BUCKET_LIMIT } = {},
) => {
  const rows = (Array.isArray(series) ? series : []).filter(Boolean);
  const total = rows.reduce(
    (widest, item) => Math.max(widest, item?.data?.length || 0),
    0,
  );

  const everyBucket = Array.from({ length: total }, (_, index) => index);
  if (total <= limit) {
    return {
      indices: everyBucket,
      total,
      shown: total,
      omitted: 0,
      truncated: false,
    };
  }

  const observed = everyBucket.filter((index) =>
    rows.some((item) => item?.data?.[index]?.y != null),
  );
  // With nothing observed anywhere, keep a window of buckets so the table still
  // shows a time axis instead of collapsing to a bare header row.
  const candidates = observed.length > 0 ? observed : everyBucket;
  // The tail, not the head: a dashboard reader wants the most recent buckets,
  // and slicing from the front silently discarded the newest days.
  const indices = candidates.slice(-limit);

  return {
    indices,
    total,
    shown: indices.length,
    omitted: total - indices.length,
    truncated: candidates.length > limit,
  };
};

/**
 * Dashboard responses are all-or-nothing aggregates. A single sampled,
 * degraded, or failed metric makes the payload non-renderable.
 */
export const getExactDashboardResult = (payload) => {
  if (!payload || getExactAggregationReadState(payload) !== "complete") {
    return null;
  }

  const result = payload?.data?.result ?? payload?.result;
  if (!result || !Array.isArray(result.metrics)) return null;
  const metricState = getDashboardMetricSeriesState(result.metrics);
  return metricState.hasSampledMetrics ||
    metricState.hasDegradedMetrics ||
    metricState.hasPendingMetrics
    ? null
    : result;
};

const toAxisPayload = ({ prefixSuffix, outOfBounds, ...axis } = {}) => ({
  ...axis,
  ...(prefixSuffix !== undefined && { prefix_suffix: prefixSuffix }),
  ...(outOfBounds !== undefined && { out_of_bounds: outOfBounds }),
});

const fromAxisPayload = ({ prefix_suffix, out_of_bounds, ...axis } = {}) => ({
  ...axis,
  ...(prefix_suffix !== undefined && { prefixSuffix: prefix_suffix }),
  ...(out_of_bounds !== undefined && { outOfBounds: out_of_bounds }),
});

export const toAxisConfigPayload = ({
  leftY,
  rightY,
  xAxis,
  seriesAxis,
  ...config
} = {}) => ({
  ...config,
  ...(leftY !== undefined && { left_y: toAxisPayload(leftY) }),
  ...(rightY !== undefined && { right_y: toAxisPayload(rightY) }),
  ...(xAxis !== undefined && { x_axis: xAxis }),
  ...(seriesAxis !== undefined && { series_axis: seriesAxis }),
});

export const fromAxisConfigPayload = ({
  left_y,
  leftY,
  right_y,
  rightY,
  x_axis,
  xAxis,
  series_axis,
  seriesAxis,
  ...config
} = {}) => ({
  ...config,
  leftY: fromAxisPayload(left_y ?? leftY),
  rightY: fromAxisPayload(right_y ?? rightY),
  xAxis: x_axis ?? xAxis ?? {},
  seriesAxis: series_axis ?? seriesAxis ?? {},
});

export const escapeHtml = (str) => {
  if (typeof str !== "string") return str;
  return str
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
};

// Aggregations whose bucket values recombine exactly by summing. Keep the
// count family complete: the dataset metrics add pass_count/fail_count, and
// averaging a count reports a per-bucket figure as if it were the total.
//
// count_distinct is deliberately absent. The backend evaluates it as
// `uniq({col})` per time bucket, so an entity present in several buckets is
// counted once per bucket and summing multiplies it by the bucket count.
const ADDITIVE_AGGREGATIONS = new Set([
  "sum",
  "count",
  "pass_count",
  "fail_count",
]);

// Whether adding this aggregation's values together yields a real quantity.
// Summing per-slice averages or maxima does not — a pie of avg latency by
// project has no meaningful grand total to print in the middle.
export const isAdditiveAggregation = (aggregation) =>
  ADDITIVE_AGGREGATIONS.has(aggregation);

// Exact trace responses carry a full-period scalar. Use it even when it is
// zero or null: a missing scalar must not silently turn into a bucket mean.
// The two-argument fallback remains for legacy/dataset/simulation responses.
export const getSeriesScalar = (
  points = [],
  aggregation = "avg",
  aggregateValue = undefined,
) => {
  if (aggregateValue !== undefined) {
    if (aggregateValue === null) return null;
    const value = Number(aggregateValue);
    return Number.isFinite(value) ? value : null;
  }
  const values = [];
  for (const pt of points) {
    if (pt?.y == null) continue;
    const y = Number(pt.y);
    if (!Number.isFinite(y)) continue;
    values.push(y);
  }
  if (!values.length) return null;
  if (ADDITIVE_AGGREGATIONS.has(aggregation)) {
    return values.reduce((a, b) => a + b, 0);
  }
  // Folded rather than spread into Math.min/max: a spread is an argument list,
  // and a minute-granularity quarter carries ~132k values, well past the
  // engine's limit. Spreading here crashed the whole page (TH-7757).
  if (aggregation === "min") return values.reduce((a, b) => (b < a ? b : a));
  if (aggregation === "max") return values.reduce((a, b) => (b > a ? b : a));
  return values.reduce((a, b) => a + b, 0) / values.length;
};

// Max slices shown in a single pie, applied per metric rather than across the
// flat series list — a global cap could strip every slice from one metric and
// leave an empty donut.
const MAX_PIE_SLICES = 10;

// Group a flat series list into one pie per metric. Each slice is a breakdown
// value collapsed by that metric's own aggregation, so unrelated metrics are
// never combined into a single donut (TH-6530).
//
// Only slices a ring can draw become slices: a zero or negative value has no
// arc, so keeping it would inflate the legend and the slice count. The metric
// itself is always kept — silently removing one the user added looks like the
// add failed — and `hasValues` lets its panel say whether the data was all
// zero or absent entirely.
export const groupPieSeries = (series = []) => {
  const byMetric = new Map();
  for (const s of series) {
    if (!byMetric.has(s.metricIndex)) {
      byMetric.set(s.metricIndex, {
        metricIndex: s.metricIndex,
        metricName: s.metricName,
        aggregation: s.aggregation,
        unit: s.unit ?? "",
        hasValues: false,
        slices: [],
        ...(s.seriesTruncated && {
          seriesTruncated: true,
          seriesTotal: s.seriesTotal,
          seriesShown: s.seriesShown,
        }),
      });
    }
    const group = byMetric.get(s.metricIndex);
    const value = getSeriesScalar(s.data, s.aggregation, s.aggregateValue);
    if (value == null) continue;
    group.hasValues = true;
    if (value <= 0) continue;
    group.slices.push({ name: s.breakdownName, value });
  }
  return [...byMetric.values()].map((group) => {
    if (group.slices.length <= MAX_PIE_SLICES) return { ...group };

    const ranked = [...group.slices].sort((a, b) => b.value - a.value);

    // Values that do not add up cannot be folded into a remainder without
    // inventing a quantity, so the tail is dropped instead. getCenterValue
    // already refuses to print a total for these.
    if (!isAdditiveAggregation(group.aggregation)) {
      return { ...group, slices: ranked.slice(0, MAX_PIE_SLICES) };
    }

    // Otherwise carry the remainder as one slice. Dropping it would leave the
    // ring normalised over a subset and the centre reporting that subset as
    // the metric's total.
    const kept = ranked.slice(0, MAX_PIE_SLICES - 1);
    const rest = ranked.slice(MAX_PIE_SLICES - 1);
    return {
      ...group,
      slices: [
        ...kept,
        {
          name: `Other (${rest.length})`,
          value: rest.reduce((sum, slice) => sum + slice.value, 0),
        },
      ],
    };
  });
};

export const getAutoDecimals = (series = []) => {
  let minAbs = Infinity;
  for (const s of series) {
    for (const pt of s.data || []) {
      const raw = typeof pt === "number" ? pt : pt?.y;
      const value = Number(raw);
      if (!Number.isFinite(value)) continue;
      const abs = Math.abs(value);
      if (abs > 0 && abs < minAbs) minAbs = abs;
    }
  }
  if (minAbs === Infinity || minAbs >= 0.01) return DEFAULT_DECIMALS;
  if (minAbs >= 0.001) return 3;
  return 4;
};

const UNIT_LESS_AGGREGATIONS = new Set([
  "count",
  "count_distinct",
  "pass_count",
  "fail_count",
]);

const UNIT_RENDERING = {
  $: { prefixSuffix: "prefix" },
  "%": { prefixSuffix: "suffix" },
  "#": { prefixSuffix: "prefix" },
  ms: { prefixSuffix: "suffix", separator: " " },
  s: { prefixSuffix: "suffix", separator: " " },
  cents: { prefixSuffix: "suffix", separator: " " },
  tokens: { prefixSuffix: "suffix", separator: " " },
  wpm: { prefixSuffix: "suffix", separator: " " },
  "/min": { prefixSuffix: "suffix" },
};

export const getUnitRendering = (unit) => {
  if (!unit) return { unit: "", prefixSuffix: "prefix" };
  const r = UNIT_RENDERING[unit];
  return r ? { unit, ...r } : { unit, prefixSuffix: "suffix", separator: " " };
};

export const getSeriesFormatConfig = (series, baseConfig = {}) => {
  // Counts measure records, not the metric's dollars, time or tokens. An
  // empty series unit must not fall back to a saved/shared monetary axis unit.
  if (UNIT_LESS_AGGREGATIONS.has(series?.aggregation)) {
    return { ...baseConfig, ...getUnitRendering("") };
  }
  return series?.unit
    ? { ...baseConfig, ...getUnitRendering(series.unit) }
    : baseConfig;
};

export const getSuggestedUnitConfig = (metricConfigs = []) => {
  if (
    metricConfigs.some((metric) =>
      UNIT_LESS_AGGREGATIONS.has(metric?.aggregation),
    )
  ) {
    return { unit: "", prefixSuffix: "prefix" };
  }
  const allUnits = metricConfigs.map((metric) => metric?.unit ?? "");
  const uniqueUnits = [...new Set(allUnits)];
  if (uniqueUnits.length !== 1 || !uniqueUnits[0]) {
    return { unit: "", prefixSuffix: "prefix" };
  }
  const [unit] = uniqueUnits;
  const rendering = UNIT_RENDERING[unit];
  if (rendering) return { unit, ...rendering };
  return { unit: "", prefixSuffix: "prefix" };
};

export const getAggColumnLabel = (metrics, allAggregations) => {
  if (!metrics?.length) return "Average";
  const uniqueAggs = [...new Set(metrics.map((m) => m.aggregation || "avg"))];
  if (uniqueAggs.length === 1) {
    return (
      allAggregations.find((a) => a.value === uniqueAggs[0])?.label ?? "Average"
    );
  }
  return "Agg.";
};

// True if any series entry has at least one data point.
export const seriesHasDataPoints = (series = []) =>
  series.some((s) => (s?.data || []).length > 0);

// Lines encode a value as a position, so fitting the band around the data
// reads correctly. Bars encode it as a length measured from the baseline, so
// a fitted non-zero floor lies about the data — a 250 bar on a 180-255 axis
// draws as though it were 70. ApexCharts itself forces minY to 0 for bar
// series unless an explicit min overrides it, so this only has to keep the
// caller from asking it to fit. A stacked line is the same case: it renders as
// a stacked area, every layer is filled from zero, and a fitted floor clips the
// lower layers off the plot. `bar`/`stacked_bar` are listed here for
// completeness, though in this codebase they render as the horizontal table,
// not a y-axis chart.
const BASELINE_ANCHORED_CHART_TYPES = new Set([
  "column",
  "stacked_column",
  "stacked_line",
  "bar",
  "stacked_bar",
]);
export const chartTypeFitsBand = (chartType) =>
  !BASELINE_ANCHORED_CHART_TYPES.has(chartType);

// ApexCharts silently clips any series point outside yaxis min/max — if
// every point in every series falls outside the configured bounds, the
// chart renders fully blank with no indication why. Surface that as a
// message instead of an empty canvas.
/**
 * Bounds that fit the data, never null unless there is genuinely nothing to
 * scale. Prefers the zero-anchored result; where that is declined (a narrow
 * band well above zero, or one that dips below it) it fits the band instead,
 * snapping the floor onto the step grid so tick labels stay round.
 *
 * Every axis goes through this. Dual-axis is the case that *requires* it —
 * every entry on a side must carry the same explicit bounds or ApexCharts
 * scales each series on its own, which draws a small series as though it
 * filled the plot. Single-axis wants it for the narrow-band case, where the
 * alternative is ApexCharts' coarse {1,2,5,10} step ladder and the dead space
 * that comes with it.
 *
 * Null still comes back where there is no band to fit: a logarithmic side,
 * one with no finite points, or whose points are all equal — a single point
 * being the degenerate case. Those keep ApexCharts' own scaling, so the
 * invariant above is not absolute.
 */
export const getFittedYAxisBounds = (
  series = [],
  { stacked = false, logarithmic = false, tickAmount = 5 } = {},
) => {
  if (logarithmic) return null;
  const zeroAnchored = getAutoYAxisBounds(series, {
    stacked,
    logarithmic,
    tickAmount,
  });
  if (zeroAnchored) return zeroAnchored;

  const extent = getSeriesExtent(series, { stacked });
  if (!extent || extent.max - extent.min <= 0) return null;
  return getStepGridBounds(extent.min, extent.max, tickAmount);
};

/**
 * Bounds for a mark measured from zero (a bar, a stacked area): always
 * explicit, always containing zero, so a side that dips negative keeps one
 * shared scale instead of handing its series back to ApexCharts. Null only
 * where there is nothing to scale: a logarithmic side, no finite points, or
 * every point at zero.
 */
const getBaselineYAxisBounds = (
  series = [],
  { stacked = false, logarithmic = false, tickAmount = 5 } = {},
) => {
  if (logarithmic) return null;
  const extent = getSeriesExtent(series, { stacked });
  if (!extent) return null;
  const low = Math.min(0, extent.min);
  const high = Math.max(0, extent.max);
  if (high - low <= 0) return null;
  return getStepGridBounds(low, high, tickAmount);
};

// One end typed and the other auto: the auto end was sized for its own floor
// or ceiling, so pairing it with the typed one leaves an odd step (100 / 1580
// / 3060 ...). Re-derive it from the typed end and the data instead. A zero
// end is kept as it is, since it is a deliberate anchor rather than a fit.
const roundFromTypedBound = (
  { min, max },
  { typedMin, typedMax, extent, tickAmount },
) => {
  if (typedMin != null && typedMax == null && max != null && max !== 0) {
    const span = extent.max - typedMin;
    if (span > 0) {
      const top = normalize(
        typedMin + niceCeil(span / tickAmount) * tickAmount,
      );
      return { min, max: max < 0 ? Math.min(top, 0) : top };
    }
  }
  if (typedMax != null && typedMin == null && min != null && min !== 0) {
    const span = typedMax - extent.min;
    if (span > 0) {
      const floor = normalize(
        typedMax - niceCeil(span / tickAmount) * tickAmount,
      );
      return { min: min > 0 ? Math.max(floor, 0) : floor, max };
    }
  }
  return { min, max };
};

/**
 * Final {min, max} for one axis, given the series plotted against it.
 *
 * A typed Threshold Bound is used as given; a side left empty is auto-scaled.
 * With "Out of Bounds: Visible" a typed bound that would push data off the
 * chart is widened so every point stays visible; "Hidden" keeps it as a hard
 * cap and clips. Either value may come back undefined, meaning "say nothing
 * and let ApexCharts decide".
 *
 * Pass only the series belonging to this axis. On a dual-axis chart every
 * entry for a side must be given the same result, or ApexCharts scales each
 * series independently and a small series is stretched to fill the plot.
 */
export const resolveAxisBounds = (
  series = [],
  cfg = {},
  { stacked = false, tickAmount = 5, fit = false } = {},
) => {
  // A non-fitting axis (bars, stacked areas) still needs explicit bounds
  // wherever the dual-axis invariant requires them — it just may not leave
  // zero the way the fitted path does for a narrow band.
  const logarithmic = cfg.scale === "logarithmic";
  const auto = (fit ? getFittedYAxisBounds : getBaselineYAxisBounds)(series, {
    stacked,
    logarithmic,
    tickAmount,
  });
  const extent = getSeriesExtent(series, { stacked });
  const widen = cfg.outOfBounds !== "hidden" && extent;
  const typedMin = parseBound(cfg.min);
  const typedMax = parseBound(cfg.max);
  const userMin =
    widen && typedMin != null && typedMin > extent.min ? null : typedMin;
  const userMax =
    widen && typedMax != null && typedMax < extent.max ? null : typedMax;
  const bounds = { min: userMin ?? auto?.min, max: userMax ?? auto?.max };
  if (!auto || !extent) return bounds;
  return roundFromTypedBound(bounds, {
    typedMin: userMin,
    typedMax: userMax,
    extent,
    tickAmount,
  });
};

// A series_axis key made only of digits is an index into the unfiltered
// series list. A stable series key always contains "|" (see makeSeriesKey),
// so the two never read as each other.
const INDEX_AXIS_KEY = /^\d+$/;

/**
 * The key a series' axis side is saved under in `axisConfig.seriesAxis`: the
 * series' own stable key from `makeSeriesKey` (metric id + aggregation + raw
 * breakdown name). It names the same series whatever position the response
 * gives it, so a saved side follows its series when metrics are reordered or
 * a breakdown value appears or disappears. Null for a series with no key.
 */
export const getSeriesAxisKey = (series) =>
  typeof series?.key === "string" && series.key !== "" ? series.key : null;

/**
 * Whether a `seriesAxis` map is read by stable series key. A map holding only
 * numeric keys is read by unfiltered index instead.
 */
export const isKeyedSeriesAxis = (seriesAxis) =>
  Object.keys(seriesAxis || {}).some((key) => !INDEX_AXIS_KEY.test(key));

/**
 * The side, "left" or "right", saved for one series. `index` is the series'
 * position in the unfiltered series list.
 *
 * A keyed map is read by the series' stable key only: a series it does not
 * name is on the left, and a numeric entry in it never applies. A map with
 * only numeric keys is read by `index`.
 */
export const getSavedSeriesAxisSide = (seriesAxis, series, index) => {
  const saved = seriesAxis || {};
  if (isKeyedSeriesAxis(saved)) {
    const key = getSeriesAxisKey(series);
    return key !== null && saved[key] === "right" ? "right" : "left";
  }
  return saved[index] === "right" ? "right" : "left";
};

/**
 * A new `seriesAxis` map with `side` saved for `series` under its stable key.
 *
 * When the map holds only numeric keys, each entry is carried over to the
 * stable key of the series at that index in `allSeries` (the unfiltered list),
 * and dropped where no series sits at that index. Numeric entries in a keyed
 * map are not in effect and are dropped. Stable keys for series missing from
 * `allSeries` are kept, so a breakdown value that comes back keeps its side.
 * The result holds stable keys only.
 */
export const setSavedSeriesAxisSide = (seriesAxis, allSeries, series, side) => {
  const saved = seriesAxis || {};
  const key = getSeriesAxisKey(series);
  if (key === null) return saved;
  const byIndex = !isKeyedSeriesAxis(saved);
  const next = {};
  for (const [savedKey, savedSide] of Object.entries(saved)) {
    if (!INDEX_AXIS_KEY.test(savedKey)) {
      next[savedKey] = savedSide;
    } else if (byIndex) {
      const carried = getSeriesAxisKey(allSeries?.[Number(savedKey)]);
      if (carried !== null) next[carried] = savedSide;
    }
  }
  next[key] = side;
  return next;
};

/**
 * The y-axis plan for one widget: whether a right axis is actually drawn, which
 * side each drawn series belongs to, and the bounds for each side.
 *
 * The saved widget (WidgetChart) and the editor preview (WidgetEditorView) both
 * build their `yaxis` from this, so the two cannot disagree about scaling. They
 * used to derive it separately, and a fix applied to one could silently miss
 * the other.
 *
 * `chartSeries` is the visible series and `chartSeriesIndices` their indices
 * in the unfiltered list. Each series' side comes from
 * `getSavedSeriesAxisSide`: by its stable key, or, for a map with only
 * numeric keys, by its unfiltered index from `chartSeriesIndices`.
 */
export const resolveWidgetAxisPlan = (
  chartSeries = [],
  chartSeriesIndices = [],
  axisConfig = {},
  { stacked = false, chartType = "line" } = {},
) => {
  const leftCfg = axisConfig?.leftY || {};
  const rightCfg = axisConfig?.rightY || {};
  const seriesAxis = axisConfig?.seriesAxis || {};
  const savedSide = (i) =>
    getSavedSeriesAxisSide(seriesAxis, chartSeries[i], chartSeriesIndices[i]);

  // Read off the *visible* series. Hiding the only right-assigned series must
  // drop the chart back to single-axis, or the left axis keeps being scaled by
  // dual-axis rules for an axis that is no longer on screen.
  const hasRightAxis =
    !!rightCfg.visible &&
    chartSeriesIndices.some((_, i) => savedSide(i) === "right");

  const sideOf = (i) =>
    hasRightAxis && savedSide(i) === "right" ? "right" : "left";

  // fit on both paths for a line-shaped chart type. Zero-anchoring still wins
  // wherever the data runs to the floor; fitting only adds the case it
  // declines — a band well above zero, which otherwise falls to ApexCharts'
  // coarse {1,2,5,10} step ladder. A bar-shaped chartType (column,
  // stacked_column, bar, stacked_bar) never fits: its baseline is the value
  // itself, so it stays anchored at zero even for a narrow band — see
  // chartTypeFitsBand.
  const opts = { stacked, fit: chartTypeFitsBand(chartType) };
  const on = (side) => chartSeries.filter((__, i) => sideOf(i) === side);

  return {
    hasRightAxis,
    sideOf,
    bounds: hasRightAxis
      ? {
          left: resolveAxisBounds(on("left"), leftCfg, opts),
          right: resolveAxisBounds(on("right"), rightCfg, opts),
        }
      : { left: resolveAxisBounds(chartSeries, leftCfg, opts) },
  };
};

// The three warning strings, unchanged in wording from before this rewrite —
// an e2e spec greps them, so the text stays byte-identical.
const rangeMessage = (min, max) => {
  if (min != null && max != null) {
    return `Data is outside your configured Y-axis range (${min}–${max}). Adjust bounds to see your data.`;
  }
  if (min != null) {
    return `Data is outside your configured Y-axis minimum (${min}). Adjust bounds to see your data.`;
  }
  return `Data is outside your configured Y-axis maximum (${max}). Adjust bounds to see your data.`;
};

/**
 * ApexCharts clips a series point outside the axis's *resolved* min/max, not
 * its typed one — "Out of Bounds: Visible" widens a typed bound away
 * whenever it would clip data (see resolveAxisBounds), so a typed bound is
 * not proof anything is actually cut off. The old version judged straight
 * from the typed value, so it used to fire "Adjust bounds to see your data"
 * over a chart that was drawing every point fine, because the axis had
 * already been widened underneath it before it ever reached the chart.
 *
 * So this reads the same resolved plan the chart itself is scaled against
 * (`resolveWidgetAxisPlan`) and asks, per side, whether that side's resolved
 * bounds actually clip every point assigned to it. A side widened by
 * "Visible" resolves to bounds that contain the data, so it can never fire;
 * a side left "Hidden" keeps its typed bound as a hard cap, so a fully
 * clipped side — left or right — is reported instead of silently vanishing.
 */
export const getYAxisRangeWarning = (
  chartSeries = [],
  chartSeriesIndices = [],
  axisConfig = {},
  { stacked = false, chartType = "line" } = {},
) => {
  const { sideOf, bounds } = resolveWidgetAxisPlan(
    chartSeries,
    chartSeriesIndices,
    axisConfig,
    { stacked, chartType },
  );

  for (const side of ["left", "right"]) {
    if (!bounds[side]) continue;

    const cfg = axisConfig?.[side === "right" ? "rightY" : "leftY"] || {};
    const typedMin = parseBound(cfg.min);
    const typedMax = parseBound(cfg.max);
    if (typedMin == null && typedMax == null) continue;

    const { min, max } = bounds[side];
    if (min === undefined && max === undefined) continue;

    let sawPoint = false;
    let anyVisible = false;
    chartSeries.forEach((s, i) => {
      if (sideOf(i) !== side) return;
      for (const pt of s.data || []) {
        if (pt?.y == null) continue;
        const y = Number(pt.y);
        if (!Number.isFinite(y)) continue;
        sawPoint = true;
        if ((min == null || y >= min) && (max == null || y <= max)) {
          anyVisible = true;
        }
      }
    });

    if (sawPoint && !anyVisible) return rangeMessage(typedMin, typedMax);
  }

  return null;
};

// A bound counts as user-set only when it parses to a finite number. The
// Threshold Bounds inputs are untyped text, so "abc" must read as unset rather
// than reaching ApexCharts as NaN.
export const parseBound = (value) => {
  if (value === undefined || value === null || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
};

// Mantissas for the axis step. Finer than the {1,2,5,10} table ApexCharts uses
// internally (settings/Globals.js niceScaleAllowedMagMsd), which is what leaves
// the dead space this helper exists to remove: a 7,043 peak needs a step of
// 1,408.6, which that table rounds to 2,000 and so an axis max of 10,000.
const STEP_MANTISSAS = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10];

// Round to 12 significant digits before the ladder lookup. Without it,
// 0.3 / 10 ** Math.floor(Math.log10(0.3)) is 2.9999999999999996 and picks the
// rung above the right one — which sub-1 metrics (rates, cost per call) hit
// constantly.
const normalize = (n) => Number(n.toPrecision(12));

const niceCeil = (value) => {
  const magnitude = 10 ** Math.floor(Math.log10(value));
  const mantissa = normalize(value / magnitude);
  const rung = STEP_MANTISSAS.find((m) => m >= mantissa) ?? 10;
  return normalize(rung * magnitude);
};

// The tightest `tickAmount`-step grid with a round step that contains
// [low, high]. Flooring the min onto the grid consumes up to a full step, and
// the max is measured from that lowered floor, so a step sized off the raw
// span alone can land below `high`, which ApexCharts then clips. Grow the step
// until the floored grid still reaches it.
const getStepGridBounds = (low, high, tickAmount) => {
  let step = niceCeil((high - low) / tickAmount);
  let min = Math.floor(low / step) * step;
  while (min + step * tickAmount < high) {
    step = niceCeil(step + (high - (min + step * tickAmount)) / tickAmount);
    min = Math.floor(low / step) * step;
  }
  return { min: normalize(min), max: normalize(min + step * tickAmount) };
};

/**
 * Lowest and highest value the chart actually plots, or null if there is
 * nothing finite to measure. Stacked charts are read off the summed height.
 *
 * One finite point is enough to return an extent — callers that need a real
 * span (a min/max pair that differ) check for that themselves. The raw value
 * must be checked for null/undefined before it reaches `Number()`, because
 * `Number(null) === 0` would otherwise fold a gap bucket into the data as a
 * real zero instead of skipping it.
 */
export const getSeriesExtent = (series = [], { stacked = false } = {}) => {
  // `Number(null)` is 0, so reading a point's value arithmetically would let an
  // empty bucket register as a real zero: it anchors the floor at 0 using data
  // the chart never draws, and on a 90-day minute range it pads the sample from
  // hundreds of observations to six figures.
  const valueOf = (point) => {
    const raw = typeof point === "number" ? point : point?.y;
    if (raw == null) return null;
    const value = Number(raw);
    return Number.isFinite(value) ? value : null;
  };

  // Folded in one pass rather than collected and spread into `Math.min`:
  // spreading is an argument list, and a minute-granularity quarter carries
  // ~132k points, well past the engine's limit (TH-7757).
  let min = Infinity;
  let max = -Infinity;
  let observed = 0;
  const fold = (value) => {
    if (value < min) min = value;
    if (value > max) max = value;
    observed += 1;
  };

  if (stacked) {
    // The backend pads every bucket (null for gaps) so series are aligned and
    // equal-length — the same positional sum ApexCharts itself does.
    const byIndex = [];
    for (const item of series) {
      (item?.data || []).forEach((point, index) => {
        const value = valueOf(point);
        if (value === null) return;
        byIndex[index] = (byIndex[index] || 0) + value;
      });
    }
    // Sparse array: forEach visits only the buckets some series reported.
    byIndex.forEach((total) => fold(total));
  } else {
    for (const item of series) {
      for (const point of item?.data || []) {
        const value = valueOf(point);
        if (value !== null) fold(value);
      }
    }
  }

  return observed < 1 ? null : { min, max };
};

/**
 * Zero-anchored axis bounds sized to the data, or null to leave ApexCharts alone.
 *
 * Derives the step first and multiplies up (max = step * tickAmount) so tick
 * labels stay round, rather than rounding the max onto a coarse ladder.
 *
 * Returns null whenever zero-anchoring would be wrong or unsafe, most
 * importantly for a narrow band sitting well above zero (40M-60M), where
 * forcing 0 would waste *more* space than it saves. Null is a deferral, not a
 * verdict: callers pass it to getFittedYAxisBounds, which fits the band where
 * it actually sits.
 */
export const getAutoYAxisBounds = (
  series = [],
  { stacked = false, logarithmic = false, tickAmount = 5 } = {},
) => {
  if (logarithmic) return null;

  const extent = getSeriesExtent(series, { stacked });
  if (!extent) return null;

  const { max: peak, min: floor } = extent;
  if (floor < 0) return null;
  if (peak <= 0) return null;

  // Only act where the data already runs most of the way to zero. Above that
  // the series is a narrow high band and zero-anchoring is a regression —
  // getFittedYAxisBounds fits that band instead.
  if (floor > 0.3 * peak) return null;

  const step = niceCeil(peak / tickAmount);
  const max = normalize(step * tickAmount);

  // max === peak is left alone deliberately: it is a perfect fit. Nudging it to
  // clear the topmost marker would mean either an off-ladder max (0/48/96/...
  // instead of 0/40/80/...) or a whole extra rung, which on a 5,000 peak means
  // a 7,500 axis — reintroducing the dead space this exists to remove.
  return { min: 0, max };
};

export const formatValueWithConfig = (
  val,
  cfg,
  { fallbackDecimals = DEFAULT_DECIMALS, includeUnit = true } = {},
) => {
  if (val == null) return "-";
  if (["$", "usd", "USD"].includes(cfg?.unit)) {
    const unit = includeUnit ? cfg.unit : "";
    const text = formatExactMoney(val, { prefix: "", missing: "-" });
    return cfg?.prefixSuffix === "suffix" ? `${text}${unit}` : `${unit}${text}`;
  }
  const num = Number(val);
  if (!Number.isFinite(num)) return "-";
  const dec = Math.max(0, Math.min(6, cfg?.decimals ?? fallbackDecimals));
  const unit = includeUnit ? cfg?.unit || "" : "";
  const prefixSuffix = cfg?.prefixSuffix || "prefix";
  let str;
  if (Boolean(cfg?.abbreviation ?? true) && Math.abs(num) >= 1000000) {
    str = `${(num / 1000000).toFixed(dec)}M`;
  } else if (Boolean(cfg?.abbreviation ?? true) && Math.abs(num) >= 1000) {
    str = `${(num / 1000).toFixed(dec)}K`;
  } else {
    str = num.toFixed(dec);
  }
  if (!unit) return str;
  const rendering = UNIT_RENDERING[unit] || {};
  const separator = rendering.separator ?? "";
  return prefixSuffix === "suffix"
    ? `${str}${separator}${unit}`
    : `${unit}${separator}${str}`;
};

// Stable identity for a chart series: metric id + aggregation + raw bucket
// name. Survives metric renames and series reordering, unlike the display label.
//
// One property can be added twice with different per-metric filters (Cost/Sum
// for project A and for project B), and those copies would share every key.
// `duplicateRank` is how many later copies share the id and aggregation. The
// last copy (rank 0) keeps the bare key, so a selection saved before ranks
// existed (last duplicate wins) still names it exactly. Earlier copies mark the
// aggregation segment ("cost|sum#1|total"): aggregations are a fixed set of
// names without "#", so a marked key never equals a bare one. The rank depends
// only on the order of the copies, not on which buckets each copy returns, so a
// saved key keeps naming the same copy as buckets come and go. A bare key that
// an earlier copy owned before ranks existed is mapped back to it by
// resolveVisibleSeries.
export const makeSeriesKey = (metric, bucketName, duplicateRank = 0) => {
  const rank = duplicateRank > 0 ? `#${duplicateRank}` : "";
  return `${metric?.id ?? ""}|${metric?.aggregation ?? ""}${rank}|${bucketName ?? ""}`;
};

/**
 * Original indices of the currently visible series, in ascending order — the
 * same order `series.filter((_, i) => visibleSeries.has(i))` produces.
 *
 * An `axis_config.series_axis` map with only numeric keys is keyed by the
 * index in the UNFILTERED series list, so reading it from the filtered chart
 * series must map back through this. Reading it with the filtered index
 * reassigns axes as soon as a series is hidden, and spreading the Set
 * (`[...visibleSeries][i]`) does the same: it iterates in insertion order,
 * which for a top-N selection is rank order, not index order.
 */
export const getVisibleIndices = (series = [], visibleSeries = null) => {
  const all = series.map((_, i) => i);
  return visibleSeries === null ? all : all.filter((i) => visibleSeries.has(i));
};

/**
 * The default visible set when a chart has more series than it shows. The API
 * owns the ranking (it sends each metric's series largest first, a group-by's
 * Other last; see rank_series in the dashboard query builder), so this
 * keeps response order and ranks nothing itself: it takes each metric's next
 * series in turn until `limit`, so one metric's breakdown cannot crowd out the
 * others. Returns the original indices in that order.
 */
export const getTopSeriesIndices = (series = [], limit = 10) => {
  const nextPosition = new Map();
  return new Set(
    series
      .map((s, i) => {
        const metric = s?.metricIndex ?? 0;
        const position = nextPosition.get(metric) ?? 0;
        nextPosition.set(metric, position + 1);
        return { i, metric, position };
      })
      .sort((a, b) => a.position - b.position || a.metric - b.metric)
      .slice(0, limit)
      .map((r) => r.i),
  );
};

// Resolve a saved key list to the current series' indices. null => all visible.
//
// A key saved before repeated metrics were ranked (see makeSeriesKey) is a bare
// id|aggregation|bucket, and the last series carrying it won. If the last copy
// returns that bucket, its own key is that bare key. If only an earlier copy
// does (copies are filtered and capped on their own, so their buckets differ),
// nothing matches exactly and the key resolves through `legacyKey`, last series
// winning as before, so the saved selection keeps showing what it showed.
export const resolveVisibleSeries = (savedKeys, series) => {
  if (savedKeys === null) return null;
  const keyToIndex = new Map(series.map((s, i) => [s.key, i]));
  const legacyKeyToIndex = new Map(
    series.map((s, i) => [s.legacyKey ?? s.key, i]),
  );
  return new Set(
    savedKeys
      .map((k) => keyToIndex.get(k) ?? legacyKeyToIndex.get(k))
      .filter((i) => i !== undefined),
  );
};

// Decide the visibleSeries state from a saved `visible_series` value, or return
// `undefined` to tell the caller to apply its own default (top-10 / show-all):
//   null            → show all (explicit "Select all")
//   [] (hide all)   → empty Set (explicit)
//   [keys] w/ match → Set of the matched indices (incl. a partial match)
//   [keys] no match → undefined (selection is stale → caller's default)
//   undefined       → undefined (nothing saved → caller's default)
export const resolveSavedSelection = (savedKeys, series) => {
  if (savedKeys === undefined) return undefined;
  const resolved = resolveVisibleSeries(savedKeys, series);
  if (resolved === null || resolved.size > 0) return resolved;
  if (savedKeys.length === 0) return resolved; // intentional hide-all
  return undefined; // stale → caller applies its default
};

function getHorizontalBarMax(rows) {
  // Opposite signs still occupy separate space in a stack.
  const max = rows.reduce(
    (largest, row) =>
      Math.max(largest, row.segmentAbsSum ?? Math.abs(row.numericTotal)),
    0,
  );
  // Only empty or all-zero rows need a fallback divisor.
  return max || 1;
}

/**
 * Build horizontal bar rows shared by WidgetChart and WidgetEditorView.
 *
 * - Bar (`stacked: false`): one row per series (metric × breakdown) with a
 *   single full-row bar.
 * - Stacked Bar (`stacked: true`): groups breakdown series by metric into one
 *   segmented row per metric. When multiple series each belong to distinct
 *   metrics with no breakdowns, stacks them into a single "Total" part-to-whole
 *   row so Stacked Bar always renders distinctly from Bar.
 */
export function buildHorizontalBarRows(chartSeries = [], { stacked = false } = {}) {
  const entries = (Array.isArray(chartSeries) ? chartSeries : []).map((s, index) => {
    const value = getSeriesScalar(s?.data, s?.aggregation, s?.aggregateValue);
    const numericValue = value == null ? 0 : value;
    const name = s?.name || "";
    const metricName = s?.metricName || name;
    return {
      index,
      key: s?.key || name || `series-${index}`,
      name,
      metricName,
      value,
      numericValue,
    };
  });

  if (!stacked) {
    const rows = entries.map((entry) => ({
      key: entry.key,
      label: entry.name,
      total: entry.value,
      numericTotal: entry.numericValue,
      segments: [
        {
          key: entry.key,
          name: entry.name,
          colorKey: entry.name,
          value: entry.value,
          numericValue: entry.numericValue,
        },
      ],
    }));
    return { rows, maxVal: getHorizontalBarMax(rows) };
  }

  const byMetric = new Map();
  for (const entry of entries) {
    const groupKey = entry.metricName || "Total";
    if (!byMetric.has(groupKey)) byMetric.set(groupKey, []);
    byMetric.get(groupKey).push(entry);
  }

  const groups =
    byMetric.size === entries.length && entries.length > 1
      ? [["Total", entries]]
      : Array.from(byMetric.entries());

  const rows = groups.map(([label, groupEntries]) => {
    const hasValue = groupEntries.some((entry) => entry.value != null);
    const numericTotal = groupEntries.reduce(
      (sum, entry) => sum + entry.numericValue,
      0,
    );
    const segmentAbsSum = groupEntries.reduce(
      (sum, entry) => sum + Math.abs(entry.numericValue),
      0,
    );
    return {
      key: `stacked-${label}`,
      label,
      total: hasValue ? numericTotal : null,
      numericTotal,
      segmentAbsSum,
      segments: groupEntries.map((entry) => ({
        key: entry.key,
        name: entry.name,
        colorKey: entry.name,
        value: entry.value,
        numericValue: entry.numericValue,
      })),
    };
  });

  return { rows, maxVal: getHorizontalBarMax(rows) };
}

const UTC_MONTH_NAMES = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

function padTwo(n) {
  return String(n).padStart(2, "0");
}

const BUCKET_DATE_FORMATS = {
  tooltip: {
    minute: "MMM d, yyyy HH:mm",
    hour: "MMM d, yyyy HH:mm",
    month: "MMM yyyy",
    default: "MMM dd, yyyy",
  },
  export: {
    minute: "yyyy-MM-dd HH:mm",
    hour: "yyyy-MM-dd HH:mm",
    month: "yyyy-MM",
    default: "yyyy-MM-dd",
  },
  compact: {
    minute: "HH:mm",
    hour: "MMM d, HH:mm",
    week: "'W'w MMM d",
    month: "MMM yyyy",
    default: "MMM d",
  },
};

const MS_PER_DAY = 86400000;
const SUB_DAY_GRANULARITIES = new Set(["second", "minute", "hour"]);
const SUB_DAY_STEP_RE =
  /^\d+\s*(?:s(?:ecs?|econds?)?|m(?:ins?|inutes?)?|h(?:rs?|ours?)?)$/;
const COARSE_GRANULARITIES = new Set([
  "day",
  "week",
  "month",
  "quarter",
  "year",
]);

function inferSubDayFromSeries(series) {
  if (!Array.isArray(series) || series.length === 0) return false;
  let minStep = Infinity;
  for (const item of series) {
    const points = Array.isArray(item?.data) ? item.data : [];
    let prev = null;
    for (const pt of points) {
      const raw = pt?.x ?? pt?.timestamp;
      const ms = typeof raw === "number" ? raw : Date.parse(String(raw ?? ""));
      if (!Number.isFinite(ms)) continue;
      if (prev !== null) {
        const diff = Math.abs(ms - prev);
        if (diff > 0 && diff < minStep) minStep = diff;
      }
      prev = ms;
    }
  }
  return minStep < MS_PER_DAY;
}

/**
 * Return true for sub-day bucket granularities (minute, hour, etc.) that
 * represent wall-clock instants and should display in the browser's local
 * timezone, and false for UTC day-or-coarser buckets (day, week, month).
 */
export function isSubDayGranularity(granularity, series = null) {
  const g = String(granularity ?? "").trim().toLowerCase();
  if (SUB_DAY_GRANULARITIES.has(g) || SUB_DAY_STEP_RE.test(g)) return true;
  if (COARSE_GRANULARITIES.has(g)) return false;
  if (!g || g === "auto") return inferSubDayFromSeries(series);
  return false;
}

export function getBucketDateFormat(
  granularity,
  { variant = "tooltip", series = null } = {},
) {
  const formats = BUCKET_DATE_FORMATS[variant] ?? BUCKET_DATE_FORMATS.tooltip;
  const g = String(granularity || "").trim().toLowerCase();
  if (formats[g]) return formats[g];
  if (isSubDayGranularity(g, series)) return formats.hour;
  return formats.default;
}

function formatBucketCalendarTimestamp(value, pattern, { utc = true } = {}) {
  if (value == null || value === "") return "";
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return "";

  const year = utc ? date.getUTCFullYear() : date.getFullYear();
  const monthIdx = utc ? date.getUTCMonth() : date.getMonth();
  const monthName = UTC_MONTH_NAMES[monthIdx];
  const day = utc ? date.getUTCDate() : date.getDate();
  const hours = padTwo(utc ? date.getUTCHours() : date.getHours());
  const minutes = padTwo(utc ? date.getUTCMinutes() : date.getMinutes());

  switch (pattern) {
    case "HH:mm":
      return `${hours}:${minutes}`;
    case "MMM d, HH:mm":
      return `${monthName} ${day}, ${hours}:${minutes}`;
    case "MMM d, yyyy HH:mm":
      return `${monthName} ${day}, ${year} ${hours}:${minutes}`;
    case "MMM yyyy":
      return `${monthName} ${year}`;
    case "MMM d":
      return `${monthName} ${day}`;
    case "MMM dd, yyyy":
      return `${monthName} ${padTwo(day)}, ${year}`;
    case "yyyy-MM":
      return `${year}-${padTwo(monthIdx + 1)}`;
    case "yyyy-MM-dd":
      return `${year}-${padTwo(monthIdx + 1)}-${padTwo(day)}`;
    case "yyyy-MM-dd HH:mm":
      return `${year}-${padTwo(monthIdx + 1)}-${padTwo(day)} ${hours}:${minutes}`;
    case "'W'w MMM d": {
      const jan1 = utc ? Date.UTC(year, 0, 1) : new Date(year, 0, 1).getTime();
      const jan1Day = utc
        ? new Date(jan1).getUTCDay()
        : new Date(jan1).getDay();
      const currentDay = utc
        ? Date.UTC(year, monthIdx, day)
        : new Date(year, monthIdx, day).getTime();
      const dayOfYear = Math.round((currentDay - jan1) / MS_PER_DAY);
      const week = Math.floor((dayOfYear + jan1Day) / 7) + 1;
      return `W${week} ${monthName} ${day}`;
    }
    default:
      return `${monthName} ${day}`;
  }
}

/**
 * Format a UTC time-bucket timestamp (epoch ms, ISO string, or Date) using UTC
 * calendar components so day-or-coarser chart tooltips, tables, and exports
 * match the backend's UTC bucket boundaries in every browser timezone.
 */
export function formatUtcBucketTimestamp(value, pattern) {
  return formatBucketCalendarTimestamp(value, pattern, { utc: true });
}

/**
 * Format a sub-day time-bucket timestamp in the browser's local timezone.
 */
export function formatLocalBucketTimestamp(value, pattern) {
  return formatBucketCalendarTimestamp(value, pattern, { utc: false });
}

/**
 * Format a time-bucket timestamp using local time for sub-day buckets
 * (minute/hour) and UTC for day-or-coarser buckets (day/week/month).
 */
export function formatBucketTimestamp(
  value,
  pattern,
  granularity,
  series = null,
) {
  return isSubDayGranularity(granularity, series)
    ? formatLocalBucketTimestamp(value, pattern)
    : formatUtcBucketTimestamp(value, pattern);
}

export function getTableDateFormat(granularity) {
  const gran = (granularity || "day").toLowerCase();
  if (gran === "minute") return "HH:mm";
  if (gran === "hour") return "MMM d, HH:mm";
  if (gran === "month") return "MMM yyyy";
  if (gran === "week") return "'W'w MMM d";
  return "MMM d";
}

const PATCHED_APEX_CTX = Symbol("patchedApexMidnightTickCtx");
const PATCHED_APEX_TIMESCALE = Symbol("patchedApexMidnightTickScale");

/**
 * Repair ApexCharts 3.49.1 TimeScale.generateHourScale when minX falls in
 * 23:00:01..23:59:59 of the axis timezone: firstTickValue remains 24 after
 * rolling hour 24 to 00:00 of the next day (rendering "Jan 24" / "Dec 24"),
 * and Dec 31 -> Jan 1 keeps the previous year on that first tick.
 */
export function fixApexMidnightHourTick(
  timeScaleArray,
  params,
  startIndex = 0,
) {
  const first = Array.isArray(timeScaleArray)
    ? timeScaleArray[startIndex]
    : null;
  if (!first || first.unit !== "day" || first.hour !== 0) return;
  if (first.value !== 24) return;
  if (!Number.isInteger(first.day) || first.day < 1 || first.day > 31) return;
  const firstVal = params?.firstVal;
  if (!firstVal || firstVal.minHour !== 23) return;
  if (!Number.isFinite(firstVal.minMinute)) return;
  const minSecond = Number.isFinite(firstVal.minSecond)
    ? firstVal.minSecond
    : 0;
  const remainingMins = 60 - (firstVal.minMinute + minSecond / 60);
  if (remainingMins === 60) return;

  first.value = first.day;
  if (
    params.currentMonth === 11 &&
    first.month === 0 &&
    Number.isInteger(params.currentYear) &&
    first.year === params.currentYear
  ) {
    first.year = params.currentYear + 1;
  }
}

function wrapTimeScaleGenerateHourScale(timeScale) {
  if (
    !timeScale ||
    typeof timeScale.generateHourScale !== "function" ||
    timeScale[PATCHED_APEX_TIMESCALE]
  ) {
    return;
  }
  const originalGenerateHourScale = timeScale.generateHourScale;
  timeScale[PATCHED_APEX_TIMESCALE] = true;
  timeScale.generateHourScale = function patchedGenerateHourScale(params) {
    const startIndex = Array.isArray(this.timeScaleArray)
      ? this.timeScaleArray.length
      : 0;
    const result = originalGenerateHourScale.call(this, params);
    fixApexMidnightHourTick(this.timeScaleArray, params, startIndex);
    return result;
  };
}

/**
 * Intercept per-chart TimeScale creation on an ApexCharts instance so every
 * render, update, resize, and zoom repairs the midnight hour-rollover tick
 * before labels, widths, and duplicate suppression are computed.
 */
export function patchApexTimeScaleMidnightTick(chartContext) {
  if (!chartContext || typeof chartContext !== "object") return;
  if (chartContext[PATCHED_APEX_CTX]) return;

  const existing = Object.getOwnPropertyDescriptor(chartContext, "timeScale");
  if (existing && existing.configurable === false) {
    wrapTimeScaleGenerateHourScale(chartContext.timeScale);
    return;
  }

  let currentTimeScale = chartContext.timeScale;
  const existingGet = existing?.get;
  const existingSet = existing?.set;

  Object.defineProperty(chartContext, "timeScale", {
    configurable: true,
    enumerable: existing ? existing.enumerable : true,
    get() {
      return existingGet ? existingGet.call(this) : currentTimeScale;
    },
    set(nextTimeScale) {
      wrapTimeScaleGenerateHourScale(nextTimeScale);
      if (existingSet) {
        existingSet.call(this, nextTimeScale);
      } else {
        currentTimeScale = nextTimeScale;
      }
    },
  });
  chartContext[PATCHED_APEX_CTX] = true;
  wrapTimeScaleGenerateHourScale(currentTimeScale);
}
