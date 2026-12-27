// Pure mapping from the score analytics response to the configs the shared
// chart widgets (src/components/imagine/widgets) take.
import { toDate } from "../timeWindowPresets";

const trimNumber = (value) =>
  Number.isInteger(value) ? String(value) : String(Number(value.toFixed(2)));

export const bucketLabel = ({ lower, upper }) =>
  lower === upper
    ? trimNumber(lower)
    : `${trimNumber(lower)}–${trimNumber(upper)}`;

export function distributionChart(distribution) {
  if (distribution?.kind === "numeric") {
    const buckets = distribution.buckets ?? [];
    return {
      categories: buckets.map(bucketLabel),
      series: [{ name: "Scores", data: buckets.map((b) => b.count) }],
    };
  }
  const categories = distribution?.categories ?? [];
  return {
    categories: categories.map((c) => c.value),
    series: [{ name: "Scores", data: categories.map((c) => c.count) }],
  };
}

const percent = (ratio) => Math.round(ratio * 1000) / 10;

export function trendChart(trend, kind) {
  const points = trend ?? [];
  const categories = points.map((p) => p.date);
  if (kind === "numeric") {
    return {
      categories,
      series: [{ name: "Daily mean", data: points.map((p) => p.mean) }],
    };
  }
  if (kind === "categorical") {
    const values = points[0]?.ratios?.map((r) => r.value) ?? [];
    return {
      categories,
      series: values.map((value) => ({
        name: value,
        data: points.map((p) =>
          percent(p.ratios.find((r) => r.value === value)?.ratio ?? 0),
        ),
      })),
    };
  }
  return {
    categories,
    series: [{ name: "Scores", data: points.map((p) => p.n) }],
  };
}

export const scatterSeries = (points) => [
  { name: "Traces", data: (points ?? []).map((p) => [p.x, p.y]) },
];

// Cells as a percent of the compared traces: the widget's colour bands are
// 0–100, so raw counts above 100 would all share one colour.
export const confusionHeatmap = ({ labels, matrix, n }) => {
  const total = n || matrix.flat().reduce((sum, count) => sum + count, 0);
  return {
    categories: labels,
    series: labels.map((label, i) => ({
      name: label,
      data: matrix[i].map((count) =>
        total ? Math.round((count / total) * 1000) / 10 : 0,
      ),
    })),
  };
};

export const formatStat = (value) =>
  value == null || Number.isNaN(value) ? "—" : value.toFixed(2);

export const formatPercent = (ratio) =>
  ratio == null ? "—" : `${Math.round(ratio * 100)}%`;

const pad2 = (value) => String(value).padStart(2, "0");
const pad3 = (value) => String(value).padStart(3, "0");

/** Format a local Date as an ISO-8601 timestamp preserving its local offset. */
const toLocalIso = (date) => {
  const offsetMinutes = -date.getTimezoneOffset();
  const sign = offsetMinutes >= 0 ? "+" : "-";
  const absOffset = Math.abs(offsetMinutes);
  const offsetHours = pad2(Math.floor(absOffset / 60));
  const offsetMins = pad2(absOffset % 60);
  return (
    `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}` +
    `T${pad2(date.getHours())}:${pad2(date.getMinutes())}:${pad2(date.getSeconds())}` +
    `.${pad3(date.getMilliseconds())}${sign}${offsetHours}:${offsetMins}`
  );
};

/** The picker's local "yyyy-MM-dd HH:mm:ss" window as offset-aware ISO instants. */
export function toApiWindow(dateFilter) {
  const start = toDate(dateFilter?.[0]);
  const end = toDate(dateFilter?.[1]);
  if (!start || !end) return {};
  return { start_date: toLocalIso(start), end_date: toLocalIso(end) };
}
