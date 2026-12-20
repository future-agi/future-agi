/**
 * Pinned mock of FA's run summary API (slice D1, frozen shape):
 *
 *   GET /tracer/project/<project_id>/run-summary/?window=24h|7d|30d
 *     -> {project_id, window, window_start, window_end, runs, errors,
 *         error_rate (0..1|null), latency_ms: {p50, p95}|null,
 *         cost: {estimated_usd, source: "traces"}|null, last_run_at|null}
 *     400 {code: "invalid_window"}; 404 when the project is out of scope.
 *   GET /tracer/project/run-summary/?project_ids=a,b,c&window=24h (max 50)
 *     -> {window, items: [same shape]} (out-of-scope ids omitted).
 *
 * The Deployments list and the Runs tab tests, and the screenshot mock, build
 * on these answers only.
 */

// Ids sort A before B, as the batch request orders them.
export const PROJECT_A = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d";
export const PROJECT_B = "7f3c2a10-5b9e-4d61-9a2f-0c1d2e3f4a5b";
export const PROJECT_EMPTY = "c0ffee00-1111-4222-8333-444455556666";

export const NOW = "2026-11-30T04:00:00.000Z";

const WINDOW_HOURS = { "24h": 24, "7d": 24 * 7, "30d": 24 * 30 };

const windowStart = (window) =>
  new Date(
    Date.parse(NOW) - (WINDOW_HOURS[window] ?? 24) * 3_600_000,
  ).toISOString();

/** One project's summary for a window; overrides replace whole fields. */
export function runSummary(
  projectId = PROJECT_A,
  window = "24h",
  overrides = {},
) {
  const scale = { "24h": 1, "7d": 6, "30d": 25 }[window] ?? 1;
  return {
    project_id: projectId,
    window,
    window_start: windowStart(window),
    window_end: NOW,
    runs: 128 * scale,
    errors: 4 * scale,
    error_rate: 0.03125,
    latency_ms: { p50: 840, p95: 2310 },
    cost: { estimated_usd: 1.23 * scale, source: "traces" },
    last_run_at: "2026-11-30T03:52:00.000Z",
    ...overrides,
  };
}

/** A window with no runs: counts are 0 and every derived figure is null. */
export function emptyRunSummary(projectId = PROJECT_EMPTY, window = "24h") {
  return runSummary(projectId, window, {
    runs: 0,
    errors: 0,
    error_rate: null,
    latency_ms: null,
    cost: null,
    last_run_at: null,
  });
}

/** The batch reply; out-of-scope ids are simply absent from `items`. */
export function runSummaries(items, window = "24h") {
  return { window, items };
}

/** FA's tracer refusals, as the axios interceptor hands them to callers. */
export const invalidWindowError = () => ({
  code: "invalid_window",
  message: "window must be one of 24h, 7d, 30d",
  statusCode: 400,
});

export const outOfScopeError = () => ({
  detail: "Not found.",
  statusCode: 404,
});

export const serverError = () => ({
  message: "Something went wrong",
  statusCode: 500,
});

export const networkError = () => ({
  message: "Network Error",
  transportCode: "ERR_NETWORK",
});

/**
 * A deployment's `observe` as EE reports it ({projectId|null, link:
 * off|linked|failing|pending, linkError, alertsDeferred}; null = no relay).
 */
export const observeLinked = (projectId = PROJECT_A) => ({
  projectId,
  link: "linked",
  linkError: null,
  alertsDeferred: false,
});

export const observePending = () => ({
  projectId: null,
  link: "pending",
  linkError: null,
  alertsDeferred: false,
});

export const observeFailing = (linkError = null, projectId = null) => ({
  projectId,
  link: "failing",
  linkError,
  alertsDeferred: false,
});

export const observeOff = () => ({
  projectId: null,
  link: "off",
  linkError: null,
  alertsDeferred: false,
});
