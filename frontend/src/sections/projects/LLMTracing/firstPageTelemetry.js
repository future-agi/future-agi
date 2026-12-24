export const OBSERVE_TRACE_LIST_FIRST_PAGE_EVENT =
  "observe_trace_list_first_page";

const VALID_OUTCOMES = new Set([
  "rows",
  "empty",
  "continuation_limit",
  "error",
]);
const VALID_GRIDS = new Set(["trace", "span"]);

const toNonNegativeInt = (value, fallback = 0) => {
  const num = Number(value);
  if (!Number.isFinite(num) || num < 0) return fallback;
  return Math.round(num);
};

/**
 * Build a scrubbed, count-and-enum-only telemetry payload for page-0 settle.
 * Never includes project/trace/user IDs, filter values, or URLs.
 */
export const buildFirstPageTelemetryPayload = ({
  elapsedMs,
  firstRowsMs = null,
  transportCalls = 0,
  datasourceRestarts = 0,
  waitedForProjectDetail = false,
  outcome = "error",
  rowCount = 0,
  pageSize = 25,
  grid = "trace",
} = {}) => {
  const safeOutcome = VALID_OUTCOMES.has(outcome) ? outcome : "error";
  const safeGrid = VALID_GRIDS.has(grid) ? grid : "trace";
  const safeElapsedMs = toNonNegativeInt(elapsedMs, 0);
  const safeFirstRowsMs =
    firstRowsMs === null || firstRowsMs === undefined
      ? null
      : toNonNegativeInt(firstRowsMs, safeElapsedMs);

  return {
    elapsed_ms: safeElapsedMs,
    first_rows_ms: safeFirstRowsMs,
    transport_calls: toNonNegativeInt(transportCalls, 0),
    datasource_restarts: toNonNegativeInt(datasourceRestarts, 0),
    waited_for_project_detail: Boolean(waitedForProjectDetail),
    outcome: safeOutcome,
    row_count: toNonNegativeInt(rowCount, 0),
    page_size: Math.max(1, toNonNegativeInt(pageSize, 25)),
    grid: safeGrid,
  };
};

/**
 * Create a per-grid reporter that emits observe_trace_list_first_page
 * at most once per datasource generation.
 */
export const createFirstPageTelemetryReporter = (emit) => {
  const settledGenerations = new Set();
  return (generation, details) => {
    if (generation === null || generation === undefined) return false;
    if (settledGenerations.has(generation)) return false;
    settledGenerations.add(generation);
    const payload = buildFirstPageTelemetryPayload(details);
    if (typeof emit === "function") {
      emit(OBSERVE_TRACE_LIST_FIRST_PAGE_EVENT, payload);
    }
    return true;
  };
};
