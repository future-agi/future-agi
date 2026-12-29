// How the results grid reads a metric def for display (PRODUCT-SPEC §3.10.7).

// A number named in milliseconds (`latency_ms`) that the read types as a
// score is a time: it reads in ms / s as the leaderboard shows it (`1.19 s`),
// without the pass / fail colour of a 0-1 score.
const MS_NAME = /^[a-z0-9]+(?:[_\-.][a-z0-9]+)*[_\-.]ms$/i;

/** The def the grid formats a metric's values with. Pure. */
export function gridMetricDef(def) {
  if (!def || def.output_type !== "score") return def;
  const name = typeof def.name === "string" ? def.name.trim() : "";
  return MS_NAME.test(name) || def.unit === "ms"
    ? { ...def, output_type: "ms", time_format: "latency" }
    : def;
}
