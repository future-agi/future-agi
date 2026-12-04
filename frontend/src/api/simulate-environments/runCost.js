import { useQuery } from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
import axios from "src/utils/axios";

export const RUN_COST_STATE = Object.freeze({
  PROVISIONAL: "provisional",
  FINAL: "final",
});

export const RUN_COST_NOT_IN_TOTAL_STATUS = Object.freeze({
  BILLED_BY_PROVIDER: "billed_by_provider",
  CUSTOMER_HOSTED: "customer_hosted",
  PENDING: "pending",
  NOT_CHARGED: "not_charged",
});

// Bounded backoff schedule for provisional cost polling (~8.75 min total),
// after which polling stops and relies on invalidation or manual refresh.
export const RUN_COST_PROVISIONAL_BACKOFF_MS = Object.freeze([
  15000, 30000, 60000, 120000, 300000,
]);

export const RUN_COST_PROVISIONAL_POLL_INTERVAL_MS =
  RUN_COST_PROVISIONAL_BACKOFF_MS[0];

export const runCostPath = (executionId) =>
  apiPath("/simulate/v3/test-executions/{test_execution_id}/cost/", {
    test_execution_id: executionId,
  });

export const runCostKey = (executionId) => ["simulation-run-cost", executionId];

/**
 * Computes the next provisional poll delay using bounded exponential backoff.
 * Stops polling (returns `false`) once the cost is final or the retry budget
 * is exhausted.
 * @param {import("@tanstack/react-query").Query} query
 * @param {readonly number[]} [backoffSchedule]
 * @returns {number | false}
 */
export function provisionalPollIntervalMs(
  query,
  backoffSchedule = RUN_COST_PROVISIONAL_BACKOFF_MS,
) {
  if (query?.state?.data?.state !== RUN_COST_STATE.PROVISIONAL) {
    return false;
  }
  const successfulPolls = Math.max(0, (query.state.dataUpdateCount || 1) - 1);
  const failedPolls = Math.max(0, query.state.errorUpdateCount || 0);
  const provisionalPolls = successfulPolls + failedPolls;
  if (provisionalPolls >= backoffSchedule.length) {
    return false;
  }
  return backoffSchedule[provisionalPolls];
}

/**
 * Fetches actual metered run cost (`GET .../cost/`).
 * @param {string} executionId
 * @param {{ signal?: AbortSignal }} [options]
 */
export async function fetchRunCost(executionId, { signal } = {}) {
  const response = await axios.get(runCostPath(executionId), { signal });
  return response.data;
}

/**
 * Reads actual metered run cost for a finished or settled execution.
 * @param {string | null | undefined} executionId
 * @param {{
 *   enabled?: boolean,
 *   pollWhileProvisional?: boolean,
 *   refetchInterval?: number | false | ((query: unknown) => number | false),
 * }} [options]
 */
export function useRunCost(
  executionId,
  { enabled = true, pollWhileProvisional = false, refetchInterval } = {},
) {
  const resolvedRefetchInterval =
    refetchInterval !== undefined
      ? refetchInterval
      : pollWhileProvisional
        ? (query) => provisionalPollIntervalMs(query)
        : false;

  const query = useQuery({
    queryKey: runCostKey(executionId),
    queryFn: ({ signal }) => fetchRunCost(executionId, { signal }),
    enabled: Boolean(executionId) && enabled,
    staleTime: 1000 * 30,
    refetchInterval: resolvedRefetchInterval,
  });

  const cost = query.data ?? null;

  return {
    ...query,
    cost,
    isProvisional: cost?.state === RUN_COST_STATE.PROVISIONAL,
    isFinal: cost?.state === RUN_COST_STATE.FINAL,
  };
}
