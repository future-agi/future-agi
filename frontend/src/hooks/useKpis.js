import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

export const kpisKeyPrefix = ["test-execution-detail", "KPIS"];

/**
 * The one definition of the run-KPIs query: its key, its fetch and how long it
 * stays fresh.
 *
 * Callers that only need eval scores (such as the environments workspace's
 * `useRunsSummary`) can pass `{ includeDebugCounts: false }` to opt out of the
 * finished-run debug-failure count queries on the backend. That variant uses a
 * distinct `summary` sub-key under the same execution prefix so lighter summary
 * payloads never overwrite the full entry read by `useKpis`, while prefix
 * invalidation on `kpisQueryOptions(executionId).queryKey` still clears both.
 *
 * @param {string} executionId
 * @param {{ includeDebugCounts?: boolean }} [options]
 */
export const kpisQueryOptions = (
  executionId,
  { includeDebugCounts = true } = {},
) => ({
  queryKey: includeDebugCounts
    ? [...kpisKeyPrefix, executionId]
    : [...kpisKeyPrefix, executionId, "summary"],
  queryFn: ({ signal } = {}) => {
    const url = endpoints.testExecutions.kpis(executionId);
    const config = {};
    if (signal) config.signal = signal;
    if (!includeDebugCounts) {
      config.params = { include_debug_counts: "false" };
    }
    return (
      Object.keys(config).length > 0 ? axios.get(url, config) : axios.get(url)
    ).then((res) => res.data);
  },
  staleTime: 1000 * 60 * 5, // 5 minutes
});

export default function useKpis(executionId, options = {}) {
  const query = useQuery({
    ...kpisQueryOptions(executionId),
    enabled: options.enabled ?? !!executionId,
    refetchInterval: options.refetch ? 5000 : false,
    ...options,
  });

  return {
    ...query,
    isPending: query.isFetching || query.isLoading,
  };
}
