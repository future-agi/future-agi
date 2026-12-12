import { useQuery } from "@tanstack/react-query";

import { isContractedApiPath } from "src/api/contracts/api-surface";
import axios, { endpoints } from "src/utils/axios";

/**
 * Run metrics for a deployment's Observe project, from FA's tracer run summary
 * API (not the Omega gateway: the traces live in Future AGI). One project:
 *   GET /tracer/project/<project_id>/run-summary/?window=24h|7d|30d
 * Many (the Deployments list, at most 50 ids per call, out-of-scope ids
 * omitted):
 *   GET /tracer/project/run-summary/?project_ids=a,b,c&window=24h
 * A summary is {project_id, window, window_start, window_end, runs, errors,
 * error_rate, latency_ms: {p50, p95}, cost: {estimated_usd, source}, last_run_at};
 * a window with no runs answers 0 counts and null error_rate, latency_ms, cost
 * and last_run_at (the generated TracerRunSummaryApi types them nullable).
 * Both routes are contracted (src/generated/api-contracts): the URLs come from
 * endpoints.project.* (apiPath) and the query parameters are the generated
 * TracerProjectRunSummaryReadParams / TracerProjectRunSummaryBatchParams.
 */

/**
 * @typedef {import("src/generated/api-contracts/api.schemas").TracerProjectRunSummaryReadParams} RunSummaryParams
 * @typedef {import("src/generated/api-contracts/api.schemas").TracerProjectRunSummaryBatchParams} RunSummariesParams
 * @typedef {import("src/generated/api-contracts/api.schemas").TracerRunSummaryApi} RunSummary
 */

export const RUN_WINDOWS = ["24h", "7d", "30d"];
export const RUN_SUMMARY_BATCH_MAX = 50;
export const RUN_METRICS_ERROR = "Couldn't load run metrics";

const STALE_MS = 30_000;

/** A run summary failure the pages can tell apart by `kind`. */
export class RunSummaryError extends Error {
  constructor(kind, message, statusCode) {
    super(message);
    this.name = "RunSummaryError";
    this.kind = kind;
    this.statusCode = statusCode;
  }
}

const MESSAGES = {
  invalid_window: "Run metrics cover the last 24 hours, 7 days or 30 days.",
  out_of_scope: "This Observe project isn't in this workspace.",
  unavailable: RUN_METRICS_ERROR,
};

/**
 * What went wrong, from the axios interceptor's rejection ({...body,
 * statusCode, transportCode}): a refused window (400 invalid_window), a project
 * outside this workspace (404), or metrics that could not load.
 */
export function runSummaryError(error) {
  if (error instanceof RunSummaryError) return error;
  const statusCode = error?.statusCode;
  const code = error?.code ?? error?.result?.code ?? error?.error?.code;
  let kind = "unavailable";
  if (code === "invalid_window") kind = "invalid_window";
  else if (statusCode === 404) kind = "out_of_scope";
  return new RunSummaryError(kind, MESSAGES[kind], statusCode);
}

function checkWindow(window) {
  if (!RUN_WINDOWS.includes(window)) {
    throw new RunSummaryError("invalid_window", MESSAGES.invalid_window);
  }
  return window;
}

export const RUN_SUMMARY_ROUTE = "/tracer/project/{project_id}/run-summary/";
export const RUN_SUMMARIES_ROUTE = "/tracer/project/run-summary/";

/** True only when the live backend contract serves the tracer run-summary endpoints. */
export const isRunSummarySupported = () =>
  typeof endpoints.project?.runSummary === "function" &&
  typeof endpoints.project?.runSummaries === "function" &&
  isContractedApiPath(RUN_SUMMARY_ROUTE) &&
  isContractedApiPath(RUN_SUMMARIES_ROUTE);

const runSummaryUrl = (projectId) => {
  if (typeof endpoints.project?.runSummary !== "function") {
    throw new RunSummaryError("unavailable", MESSAGES.unavailable);
  }
  return endpoints.project.runSummary(projectId);
};

const runSummariesUrl = () => {
  if (typeof endpoints.project?.runSummaries !== "function") {
    throw new RunSummaryError("unavailable", MESSAGES.unavailable);
  }
  return endpoints.project.runSummaries();
};

/**
 * The request for one project's summary.
 * @returns {{url: string, params: RunSummaryParams}}
 */
export function runSummaryRequest(projectId, window = "24h") {
  return {
    url: runSummaryUrl(projectId),
    params: { window: checkWindow(window) },
  };
}

const linkedIds = (projectIds) =>
  [...new Set((projectIds || []).filter(Boolean).map(String))].sort();

/**
 * The batch requests for many projects: sorted, de-duplicated, 50 a call.
 * @returns {Array<{url: string, params: RunSummariesParams}>}
 */
export function runSummariesRequests(projectIds, window = "24h") {
  const checked = checkWindow(window);
  const ids = linkedIds(projectIds);
  const requests = [];
  for (let i = 0; i < ids.length; i += RUN_SUMMARY_BATCH_MAX) {
    requests.push({
      url: runSummariesUrl(),
      params: {
        project_ids: ids.slice(i, i + RUN_SUMMARY_BATCH_MAX).join(","),
        window: checked,
      },
    });
  }
  return requests;
}

// FA's tracer views answer {status, result}; a bare body is read as is.
/** @returns {RunSummary | {window: string, items: RunSummary[]}} */
const unwrap = (response) => response?.data?.result ?? response?.data;

async function get({ url, params }) {
  try {
    return unwrap(await axios.get(url, { params }));
  } catch (error) {
    throw runSummaryError(error);
  }
}

export const runSummaryKey = (projectId, window) => [
  "deployments-run-summary",
  projectId,
  window,
];

export const runSummariesKey = (projectIds, window) => [
  "deployments-run-summaries",
  window,
  linkedIds(projectIds).join(","),
];

/** One project's summary for a window (Runs tab). Idle without a project. */
export function useRunSummary(projectId, window = "24h") {
  return useQuery({
    queryKey: runSummaryKey(projectId, window),
    // A refused window throws a RunSummaryError before any request.
    queryFn: () => get(runSummaryRequest(projectId, window)),
    enabled: Boolean(projectId) && isRunSummarySupported(),
    staleTime: STALE_MS,
  });
}

/**
 * Every linked project's summary in one call (the Deployments list); data is
 * {window, items, byProject: {[project_id]: summary}}. Ids the API omits (out
 * of scope) are absent from byProject. Idle when no project is linked.
 */
export function useRunSummaries(projectIds, window = "24h") {
  const ids = linkedIds(projectIds);
  return useQuery({
    queryKey: runSummariesKey(ids, window),
    queryFn: async () => {
      const replies = await Promise.all(
        runSummariesRequests(ids, window).map(get),
      );
      const items = replies.flatMap((reply) =>
        Array.isArray(reply?.items) ? reply.items : [],
      );
      const byProject = {};
      for (const item of items) {
        if (item?.project_id) byProject[item.project_id] = item;
      }
      return { window, items, byProject };
    },
    enabled: ids.length > 0 && isRunSummarySupported(),
    staleTime: STALE_MS,
  });
}
