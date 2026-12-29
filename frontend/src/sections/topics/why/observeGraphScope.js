import { isNativeColumnType } from "src/api/contracts/filter-contract";

const DAY = 86400000;
const EVAL_TYPES = new Set(["PASS_FAIL", "SCORE", "BOOLEAN", "BOOL"]);
const CONFIG_ID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i;

// Share only graph/Why measures with identical semantics. In particular,
// Observe latency is a mean while Why offers percentiles. Trace traffic
// counts roots and must not be read as a span count. Eval filters have no
// equivalent in the Why series reader.
function measureFor(metric, trafficLabel) {
  if (metric?.apiType === "EVAL") {
    if (
      !CONFIG_ID.test(metric.id) ||
      !EVAL_TYPES.has(String(metric.outputType).toUpperCase())
    )
      return null;
    return { type: "eval_metric", id: metric.id };
  }
  if (metric?.apiType !== "SYSTEM_METRIC" || trafficLabel !== "spans")
    return null;
  if (metric.id === "traffic")
    return { type: "system_metric", id: "span_count" };
  if (metric.id === "error_rate")
    return { type: "system_metric", id: "error_rate" };
  return null;
}

// An unsupported predicate invalidates the entire handoff. Never broaden a
// selected cohort to a whole-project diagnosis, even if one filter is usable.
// `topic` is the topic the graph is of, which the analysis is not told.
export function observeGraphScope({
  projectId,
  metric,
  trafficLabel,
  filters,
  interval,
  topic,
}) {
  if (
    topic ||
    !projectId ||
    !["traces", "spans"].includes(trafficLabel) ||
    !Array.isArray(filters)
  )
    return null;
  const measure = measureFor(metric, trafficLabel);
  if (!measure) return null;
  const conditions = [];
  let window = null;
  for (const row of filters) {
    const key = row?.column_id;
    const config = row?.filter_config;
    if (!config || typeof key !== "string" || !key.trim()) return null;
    const native = isNativeColumnType(config.col_type || row.col_type);
    const value = config.filter_value;
    if (native && key === "created_at") {
      if (
        window ||
        config.filter_op !== "between" ||
        !Array.isArray(value) ||
        value.length !== 2 ||
        !value.every(
          (s) => typeof s === "string" && Number.isFinite(Date.parse(s)),
        )
      )
        return null;
      window = value.map((s) => Date.parse(s));
      continue;
    }
    if (
      measure.type !== "system_metric" ||
      conditions.length >= 3 ||
      config.filter_type !== "text" ||
      config.filter_op !== "equals" ||
      typeof value !== "string" ||
      !value.trim() ||
      value.length > 1000
    )
      return null;
    if (native && key === "service_name")
      conditions.push({ key, op: "eq", value });
    else if ((config.col_type || row.col_type) === "SPAN_ATTRIBUTE")
      conditions.push({ key: `attr:${key}`, op: "eq", value });
    else return null;
  }
  if (!window) return null;
  const [start, end] = window;
  if (start < Date.UTC(2000, 0) || end <= start || end - start > 42 * DAY)
    return null;
  return {
    project_id: projectId,
    metric: measure,
    start: new Date(start).toISOString(),
    end: new Date(end).toISOString(),
    bucket:
      String(interval).toLowerCase() === "day" && end - start >= 3 * DAY
        ? "day"
        : "hour",
    ...(conditions.length ? { scope: { filters: conditions } } : {}),
  };
}
