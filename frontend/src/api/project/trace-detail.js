import { useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import {
  isSpanLimitTraceError,
  refusePartialTrace,
  shouldRetryTraceDetail,
} from "./trace-detail-error";

/**
 * Fetch full trace detail — trace + span tree + evals + annotations + summary + graph.
 * Uses the enhanced GET /tracer/trace/{id}/ endpoint (Phase 8).
 *
 * The same trace id can exist in several projects (replays, re-imports), so
 * pass the project the trace was opened from whenever the caller knows it;
 * without it the backend serves the newest copy in the caller's scope.
 *
 * @param {string | null | undefined} traceId - nothing is fetched without one
 * A trace over the span limit comes with only its first spans. That is an error
 * here unless the caller passes `acceptPartial`: it then says so on the page
 * (PartialTraceNotice) or reads only the trace's own fields.
 *
 * @param {{ projectId?: string | null, testExecutionId?: string | null, clusterId?: string | null, acceptPartial?: boolean }} [options]
 */
export const useGetTraceDetail = (
  traceId,
  { projectId, testExecutionId, clusterId, acceptPartial = false } = {},
) => {
  const queryClient = useQueryClient();
  const defaultRetry = queryClient.getDefaultOptions()?.queries?.retry;
  const params = {
    ...(projectId ? { project_id: projectId } : {}),
    ...(testExecutionId ? { test_execution_id: testExecutionId } : {}),
    ...(clusterId ? { cluster_id: clusterId } : {}),
  };
  const query = useQuery({
    // Keep the trace-ID prefix used by narrow mutation invalidations.
    queryKey: [
      "trace-detail",
      traceId,
      projectId,
      testExecutionId,
      clusterId,
      "capture-coverage-v1",
    ].filter(Boolean),
    queryFn: () =>
      axios.get(endpoints.project.getTrace(traceId), {
        params: Object.keys(params).length ? params : undefined,
      }),
    select: (d) => d.data?.result,
    placeholderData: (prev, prevQuery) =>
      prevQuery?.queryKey?.[1] === traceId ? prev : undefined,
    enabled: !!traceId,
    staleTime: 30_000,
    retry: (failureCount, error) => {
      if (isSpanLimitTraceError(error)) return false;
      if (defaultRetry === false) return false;
      if (typeof defaultRetry === "function") {
        return defaultRetry(failureCount, error);
      }
      if (typeof defaultRetry === "number") {
        return failureCount < defaultRetry;
      }
      return shouldRetryTraceDetail(failureCount, error);
    },
  });
  return acceptPartial ? query : refusePartialTrace(query);
};
