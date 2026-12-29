// The annotation scores of an Observe project: all of them at once, and one
// with its spread, trend, people and agreement. Paths:
// endpoints.project.scoreOverview and scoreAnalytics. The responses are
// `{status, result}`; the hooks hand back `result`.
import {
  keepPreviousData,
  useInfiniteQuery,
  useQuery,
} from "@tanstack/react-query";
import axios, { endpoints, readQuery } from "src/utils/axios";

export const scoreAnalyticsKeys = {
  all: ["score-analytics"],
  report: (projectId, params) => ["score-analytics", projectId, params],
  where: (projectId, params) => ["score-analytics", projectId, "where", params],
  written: (projectId, params) => [
    "score-analytics",
    projectId,
    "written",
    params,
  ],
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

/** The id of the project's newest trace of the last year, or null: the one to
 * open for somebody who wants to annotate a trace. */
export async function fetchNewestTraceId(projectId, now = Date.now()) {
  const year = 365 * 24 * 3600 * 1000;
  const response = await readQuery(
    endpoints.project.getTracesForObserveProject(),
    {
      params: {
        project_id: projectId,
        page_number: 0,
        page_size: 1,
        cursor_mode: true,
        filters: JSON.stringify([
          {
            column_id: "created_at",
            filter_config: {
              filter_type: "datetime",
              filter_op: "between",
              filter_value: [now - year, now].map((at) =>
                new Date(at).toISOString(),
              ),
            },
          },
        ]),
      },
    },
  );
  return response?.data?.result?.table?.[0]?.trace_id ?? null;
}

/** The same, for the example on a page without scores. */
export const useNewestTraceId = (projectId) =>
  useQuery({
    queryKey: ["score-example-trace", projectId],
    queryFn: () => fetchNewestTraceId(projectId),
    enabled: Boolean(projectId),
    // Without it the example says what goes there.
    meta: { errorHandled: true },
  }).data;

/** GET /tracer/score-analytics/where/ → the result of a score by the
 * attributes of the scored traces. Read beside the report, which does not wait
 * for it. */
export function useScoreWhere(projectId, params, options = {}) {
  return useQuery({
    queryKey: scoreAnalyticsKeys.where(projectId, params),
    queryFn: () =>
      axios.get(endpoints.project.scoreWhere(), {
        params: { project_id: projectId, ...params },
      }),
    select: (res) => res?.data?.result ?? null,
    placeholderData: keepPreviousData,
    meta: { errorHandled: true },
    ...options,
    enabled: Boolean(projectId) && options.enabled !== false,
  });
}

/** GET /tracer/score-analytics/written/ → one page of the written answers or
 * comments of a score, from `offset` on: { total, written }. */
export const fetchScoreWritten = (projectId, params, offset) =>
  axios
    .get(endpoints.project.scoreWritten(), {
      params: { project_id: projectId, ...params, offset },
    })
    .then((res) => res?.data?.result ?? { total: 0, written: [] });

/** All of them, a page at a time: `data.pages`. */
export function useScoreWritten(projectId, params, options = {}) {
  return useInfiniteQuery({
    queryKey: scoreAnalyticsKeys.written(projectId, params),
    queryFn: ({ pageParam }) => fetchScoreWritten(projectId, params, pageParam),
    initialPageParam: 0,
    getNextPageParam: (page, pages) => {
      const read = pages.reduce((sum, one) => sum + one.written.length, 0);
      return page.written.length && read < page.total ? read : undefined;
    },
    placeholderData: keepPreviousData,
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
