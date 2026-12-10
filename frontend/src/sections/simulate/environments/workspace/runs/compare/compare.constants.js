import { TRACE_COLUMNS } from "../detail/trace/traceTable.constants";

// The figure columns the compare table offers: the picked run's numbers.
export const FIGURE_KEYS = new Set([
  "csat",
  "turns",
  "latency",
  "stopLatency",
  "aiInterruptions",
  "tokens",
  "subGoalEvals",
]);
export const FIGURE_COLUMNS = TRACE_COLUMNS.filter((c) =>
  FIGURE_KEYS.has(c.key),
);
// On first load, the design's set: CSAT, Turns, Latency, Tokens and the evals.
export const defaultFigureColumns = () =>
  new Set(["csat", "turns", "latency", "tokens"]);

export const MIN_COMPARE_RUNS = 2;

// The runs in the URL, in order, unique and capped.
export const parseRunIds = (value, max) =>
  [
    ...new Set(
      (value || "")
        .split(",")
        .map((id) => id.trim())
        .filter(Boolean),
    ),
  ].slice(0, max);
