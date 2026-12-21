// Score analytics of an Observe project: per-score distribution and daily
// trend, and the agreement of two scores on the traces that have both.
// Path: endpoints.project.scoreAnalytics. The response is `{status, result}`;
// the hook hands back `result`.
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

export const scoreAnalyticsKeys = {
  all: ["score-analytics"],
  report: (projectId, params) => ["score-analytics", projectId, params],
};

/** GET /tracer/score-analytics/ → labels, distribution, trend, agreement. */
export function useScoreAnalytics(projectId, params, options = {}) {
  return useQuery({
    queryKey: scoreAnalyticsKeys.report(projectId, params),
    queryFn: () =>
      axios.get(endpoints.project.scoreAnalytics(), {
        params: { project_id: projectId, ...params },
      }),
    select: (res) => res?.data?.result ?? null,
    enabled: Boolean(projectId),
    placeholderData: keepPreviousData,
    ...options,
  });
}
