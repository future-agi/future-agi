// How the compare Summary shows a metric's numbers: one definition per
// evaluation and one formatter for values and differences, so a pass rate
// reads `90.0%`, a score `0.86`, and a difference carries its sign, unit and
// direction in every table.
import {
  formatDelta,
  formatValue,
} from "src/sections/common/Metrics/metricFormat";
import { MINUS } from "src/sections/common/format/fmt";

// The price rule lives in ./summaryPrice; it is re-exported here so the
// Summary reads every number format from one module.
export { fmtPrice } from "./summaryPrice";

const isNum = (value) => typeof value === "number" && Number.isFinite(value);

/**
 * The metric def the shared formatters read, from a Summary metric. An
 * evaluation with a pass threshold, or one the runs list declares pass/fail,
 * reports a pass rate (0-1, shown as a percentage, as the leaderboard shows
 * it); any other evaluation is a score. `higher_is_better` is the analysis
 * read's own direction (null when the runs disagree).
 */
export function summaryMetricDef(metric) {
  const unit = metricUnit(metric);
  return {
    key: metric?.key,
    name: metric?.name,
    kind: "eval",
    output_type:
      unit === "ms"
        ? "ms"
        : metric?.pass_threshold == null && metric?.output_type !== "pass_fail"
          ? "score"
          : "pass_fail",
    higher_is_better: metric?.higher_is_better ?? null,
  };
}

/**
 * The runs list's declared output type for an analysis metric. The analysis
 * keys a metric by the run's own metric id; the runs list (`metric_defs`)
 * keys it by its comparison key and names the run ids in `local_metric_ids`.
 * Returns the metric unchanged when no definition declares one type.
 */
export function withDeclaredType(metric, metricDefs) {
  if (!metric || metric.output_type || !Array.isArray(metricDefs))
    return metric;
  const def = metricDefs.find(
    (d) =>
      d?.key === metric.key ||
      Object.values(d?.local_metric_ids ?? {}).includes(metric.key),
  );
  return def?.output_type
    ? { ...metric, output_type: def.output_type }
    : metric;
}

/** A mean for the metric: `90.0%` for a pass rate, `0.86` for a score. */
export function summaryValue(metric, value) {
  return formatValue(summaryMetricDef(metric), value, { agg: "avg" });
}

/** A difference with its sign and unit: `−50.0 pts`, `+0.04`. */
export function summaryDelta(metric, delta) {
  return formatDelta(summaryMetricDef(metric), delta);
}

const DECLARED_UNITS = new Map([
  ["ms", "ms"],
  ["millisecond", "ms"],
  ["milliseconds", "ms"],
  ["s", "s"],
  ["sec", "s"],
  ["second", "s"],
  ["seconds", "s"],
]);
// A name that ends in or contains a bare `ms` word: `latency_ms`, `Latency (ms)`.
const MS_IN_NAME = /(?:^|[\s_(-])ms(?:$|[\s_)-])/i;

/**
 * The unit a metric's numbers are in: the read's declared `unit` when it has
 * one, else a unit the evaluation names itself with (`latency_ms`). `null`
 * for a pure score or a pass rate.
 */
export function metricUnit(metric) {
  const declared = String(metric?.unit ?? "")
    .trim()
    .toLowerCase();
  if (declared) return DECLARED_UNITS.get(declared) ?? null;
  return MS_IN_NAME.test(String(metric?.name ?? "")) ? "ms" : null;
}

const group = (value, digits) =>
  Math.abs(value).toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });

// One precision per evaluation, from its largest value: 2-3 significant
// digits, the same decimals in every mean and difference of the card.
function decimalsFor(metric, unit) {
  if (unit === "ms") return 0;
  const largest = Math.max(
    0,
    ...(metric?.per_run ?? []).map((item) =>
      isNum(item?.value) ? Math.abs(item.value) : 0,
    ),
  );
  if (largest >= 100) return 0;
  if (unit === "s") return 1;
  return largest >= 10 ? 1 : 2;
}

/**
 * The text of every mean and difference in one evaluation card. A pass rate
 * keeps `90.0%` and `−5.0 pts`; any other number carries its unit when it has
 * one, one precision for the card, and a difference reads `value (percent)`
 * of the baseline: `−253 ms (−21%)`.
 */
export function summaryFormatter(metric) {
  const unit = metricUnit(metric);
  const def = summaryMetricDef(metric);
  const digits = decimalsFor(metric, unit);
  const rate = def.output_type === "pass_fail";
  const plain = (value) =>
    `${value < 0 ? MINUS : ""}${group(value, digits)}${unit ? ` ${unit}` : ""}`;
  return {
    def,
    value(value) {
      if (rate || !isNum(value)) return formatValue(def, value, { agg: "avg" });
      return plain(value);
    },
    delta(delta, base) {
      if (rate || !isNum(delta)) return formatDelta(def, delta);
      const body = `${delta > 0 ? "+" : delta < 0 ? MINUS : ""}${group(delta, digits)}${unit ? ` ${unit}` : ""}`;
      if (!isNum(base) || base === 0) return body;
      const percent = Math.round((delta / Math.abs(base)) * 100);
      const sign = percent > 0 ? "+" : percent < 0 ? MINUS : "";
      return `${body} (${sign}${Math.abs(percent)}%)`;
    },
  };
}
