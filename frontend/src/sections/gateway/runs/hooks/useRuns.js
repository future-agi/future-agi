import { keepPreviousData, useQuery } from "@tanstack/react-query";

import axiosInstance, { endpoints } from "src/utils/axios";

import { rangeOf } from "../queryState";
import { readRun, readRunSummary } from "../runModel";

export const RUNS_PAGE_SIZE = 50;
// The most requests the logs API gives in one page.
export const CALLS_PAGE_SIZE = 200;

const STALE_MS = 30000;
// Before the first request anyone stored: the period "All".
const FROM_THE_START = "2000-01-01T00:00:00Z";

/**
 * One page of the runs that called in the period. Runs go on working while
 * someone pages, so every page after the first is read as the list was at
 * asOf, the time the server gave with the first one. The server counts the
 * period too: this computer's clock may be wrong.
 */
export function useRuns({ range, search, page, ordering, asOf }) {
  const list = [range, search, ordering].join("\n");
  return useQuery({
    queryKey: ["gateway-runs", "list", list, { page, asOf }],
    queryFn: async () => {
      const { days } = rangeOf(range);
      const { data } = await axiosInstance.get(endpoints.gateway.agentRuns, {
        params: {
          ...(days ? { days } : { started_after: FROM_THE_START }),
          ordering,
          page,
          limit: RUNS_PAGE_SIZE,
          ...(search && { search }),
          ...(asOf && { as_of: asOf }),
        },
      });
      return {
        runs: data.results.map(readRun),
        count: data.count,
        asOf: data.as_of,
      };
    },
    staleTime: STALE_MS,
    meta: { errorHandled: true },
    // Another page of this list has the same count. Another list does not.
    placeholderData: (previous, query) =>
      query?.queryKey[2] === list ? previous : undefined,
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
    meta: { errorHandled: true },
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
    meta: { errorHandled: true },
    placeholderData: keepPreviousData,
  });
}
