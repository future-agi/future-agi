import { normalizeDialect } from "./queryDialect";

export const INITIAL_ATQL =
  "SELECT trace_id, count() AS span_count\nFROM spans\nWHERE TRAJECTORY 'LLM -> TOOL(ERROR)'\nGROUP BY trace_id\nORDER BY span_count DESC\nLIMIT 50";

// Starter queries for ATQL mode, in the catalog API's example shape. They use
// only the catalog's own dataset columns, and only syntax TrajectDB accepts.
export const ATQL_TEMPLATES = [
  {
    id: "atql-tool-retry-loops",
    title: "Tool retry loops",
    description:
      "Traces where a tool call fails and tools then run at least twice more.",
    sql: `SELECT trace_id,
  count() AS span_count,
  countIf(status = 'ERROR') AS errors
FROM spans
WHERE TRAJECTORY 'TOOL(ERROR) >> TOOL{>=2}'
GROUP BY trace_id
ORDER BY errors DESC, trace_id
LIMIT 50`,
    datasets: ["spans"],
  },
  {
    id: "atql-text-search",
    title: "Full-text error search",
    description: "Newest spans that mention any of these words.",
    sql: `SELECT trace_id, name, status, latency_ms, start_time
FROM spans
WHERE MATCHES 'timeout rate_limit'
ORDER BY start_time DESC
LIMIT 50`,
    datasets: ["spans"],
  },
  {
    id: "atql-similar-spans",
    title: "Similar failures",
    description: "Spans closest in meaning to a failure you describe.",
    sql: `SELECT trace_id, name, model, status, latency_ms
FROM spans
WHERE SIMILAR_TO 'agent repeats the same tool call' TOP 25`,
    datasets: ["spans"],
  },
  {
    id: "atql-attribute-search",
    title: "Errors by attribute value",
    description:
      "Failed spans per model where any attribute contains this text.",
    sql: `SELECT model, count() AS failed_spans
FROM spans
WHERE ANY_ATTR_CONTAINS('429') AND status = 'ERROR'
GROUP BY model
ORDER BY failed_spans DESC, model`,
    datasets: ["spans"],
  },
  {
    id: "atql-show-tree",
    title: "Trace span tree",
    description: "Every span of one trace as a tree. Replace <trace_id>.",
    sql: "SHOW TREE '<trace_id>'",
    datasets: ["spans"],
  },
  {
    id: "atql-diff-trajectories",
    title: "Compare two traces",
    description:
      "Where two agent runs diverge. Replace <trace_a> and <trace_b>.",
    sql: "DIFF TRAJECTORIES '<trace_a>' VS '<trace_b>'",
    datasets: ["spans"],
  },
  {
    id: "atql-cluster-failures",
    title: "Cluster recent failures",
    description: "Failed spans grouped into up to five likely root causes.",
    sql: "CLUSTER FAILURES K = 5",
    datasets: ["spans"],
  },
  {
    id: "atql-analyze-voice",
    title: "Voice session analysis",
    description:
      "Turn latency and interruptions of one voice session. Replace <session_id>.",
    sql: "ANALYZE VOICE '<session_id>'",
    datasets: ["sessions"],
  },
].map((template) => ({ ...template, dialect: "atql" }));

// The catalog API owns the examples it sends. These templates stand in only
// while it sends none for ATQL.
export function examplesFor(dialect, examples = []) {
  const own = examples.filter(
    (example) => normalizeDialect(example.dialect) === dialect,
  );
  return dialect === "atql" && !own.length ? ATQL_TEMPLATES : own;
}
