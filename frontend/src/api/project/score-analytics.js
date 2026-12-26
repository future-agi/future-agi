// The annotation scores of an Observe project: all of them at once, and one
// with its spread, trend, people and agreement. Paths:
// endpoints.project.scoreOverview and scoreAnalytics. The responses are
// `{status, result}`; the hooks hand back `result`.
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

export const scoreAnalyticsKeys = {
  all: ["score-analytics"],
  report: (projectId, params) => ["score-analytics", projectId, params],
  overview: (projectId, params) => [
    "score-analytics",
    projectId,
    "overview",
    params,
  ],
};

/** GET /tracer/score-analytics/ → labels, distribution, trend, agreement and
 * the details of the score in `label_id`. */
export function useScoreAnalytics(projectId, params, options = {}) {
  return useQuery({
    queryKey: scoreAnalyticsKeys.report(projectId, params),
    queryFn: () =>
      axios.get(endpoints.project.scoreAnalytics(), {
        params: { project_id: projectId, ...params },
      }),
    select: (res) => res?.data?.result ?? null,
    placeholderData: keepPreviousData,
    // The page says what went wrong in its own place.
    meta: { errorHandled: true },
    ...options,
    enabled: Boolean(projectId) && options.enabled !== false,
  });
}

/** GET /tracer/score-analytics/overview/ → a row for every score. */
export function useScoreOverview(projectId, params, options = {}) {
  return useQuery({
    queryKey: scoreAnalyticsKeys.overview(projectId, params),
    queryFn: () =>
      axios.get(endpoints.project.scoreOverview(), {
        params: { project_id: projectId, ...params },
      }),
    select: (res) => res?.data?.result ?? null,
    placeholderData: keepPreviousData,
    meta: { errorHandled: true },
    ...options,
    enabled: Boolean(projectId) && options.enabled !== false,
  });
}
