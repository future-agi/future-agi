import { keepPreviousData, useQuery } from "@tanstack/react-query";

import axiosInstance, { endpoints } from "src/utils/axios";

import { rangeOf } from "../queryState";
import { readRun, readRunSummary } from "../runModel";

export const RUNS_PAGE_SIZE = 50;
// The most requests the logs API gives in one page.
export const CALLS_PAGE_SIZE = 200;

const DAY_MS = 24 * 60 * 60 * 1000;
const STALE_MS = 30000;

/** One page of the runs that called in the period. */
export function useRuns({ range, search, page, ordering }) {
  return useQuery({
    queryKey: ["gateway-runs", "list", { range, search, page, ordering }],
    queryFn: async () => {
      const since = Date.now() - rangeOf(range).days * DAY_MS;
      const { data } = await axiosInstance.get(endpoints.gateway.agentRuns, {
        params: {
          started_after: new Date(since).toISOString(),
          ordering,
          page,
          limit: RUNS_PAGE_SIZE,
          ...(search && { search }),
        },
      });
      return { runs: data.results.map(readRun), count: data.count };
    },
    staleTime: STALE_MS,
    placeholderData: keepPreviousData,
  });
}

/** One run over all of its requests; null when no request carries its id. */
export function useRunSummary(runId) {
  return useQuery({
    queryKey: ["gateway-runs", "summary", runId],
    queryFn: async () => {
      try {
        const { data } = await axiosInstance.get(
          endpoints.gateway.agentRunSummary,
          { params: { run_id: runId } },
        );
        return readRunSummary(data.result);
      } catch (err) {
        if (err?.statusCode === 404) return null;
        throw err;
      }
    },
    enabled: Boolean(runId),
    staleTime: STALE_MS,
  });
}

/** One page of a run's requests, oldest first. */
export function useRunCalls(runId, page, enabled = true) {
  return useQuery({
    queryKey: ["gateway-runs", "calls", runId, page],
    queryFn: async () => {
      const { data } = await axiosInstance.get(endpoints.gateway.requestLogs, {
        params: {
          run_id: runId,
          page,
          limit: CALLS_PAGE_SIZE,
          ordering: "started_at",
        },
      });
      return { calls: data.results, count: data.count };
    },
    enabled: Boolean(runId) && enabled,
    staleTime: STALE_MS,
    placeholderData: keepPreviousData,
  });
}
