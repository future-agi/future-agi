import { useQuery } from "@tanstack/react-query";

import axiosInstance, { endpoints } from "src/utils/axios";

// The Runs pages' reads. The list is grouped by the API over a time range, a
// page of runs at a time; a run's page reads up to RUN_REQUESTS_LIMIT of its
// requests through the logs' run_id filter, and says when it has more.

export const RUN_REQUESTS_LIMIT = 500;
export const RUNS_PAGE_SIZE = 50;

// The API reads run_id as a comma-separated list. The gateway takes no comma
// in a run id, so an id with one names no run, never several runs as one.
const isRunId = (runId) => Boolean(runId) && !String(runId).includes(",");

const read = (data) => ({
  results: data?.result?.results ?? data?.results ?? [],
  count: data?.result?.count ?? data?.count ?? 0,
});

/** The runs with a request between `start` and `end`, last active first. */
export function useRuns({ start, end, search = "", page = 1 }) {
  return useQuery({
    queryKey: ["gateway-runs", "list", start, end, search, page],
    queryFn: async () => {
      const res = await axiosInstance.get(endpoints.gateway.requestLogRuns(), {
        params: {
          start,
          end,
          ...(search && { q: search }),
          page,
          limit: RUNS_PAGE_SIZE,
        },
      });
      return {
        ...read(res.data),
        unrecorded: res.data?.unrecorded_request_count ?? 0,
      };
    },
    staleTime: 30000,
    // The page reports a failed read itself, so the app shows no toast too.
    meta: { errorHandled: true },
  });
}

/** One run's requests, oldest first. */
export function useRunRequests(runId) {
  return useQuery({
    queryKey: ["gateway-runs", "run", runId],
    queryFn: async () => {
      if (!isRunId(runId)) return { results: [], count: 0 };
      const res = await axiosInstance.get(endpoints.gateway.requestLogs, {
        params: {
          run_id: runId,
          page: 1,
          limit: RUN_REQUESTS_LIMIT,
          ordering: "started_at",
        },
      });
      return read(res.data);
    },
    enabled: Boolean(runId),
    staleTime: 30000,
    // The page reports a failed read itself, so the app shows no toast too.
    meta: { errorHandled: true },
  });
}
