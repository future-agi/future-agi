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

export const RUN_COST_PROVISIONAL_POLL_INTERVAL_MS = 15000;

export const runCostPath = (executionId) =>
  apiPath("/simulate/v3/test-executions/{test_execution_id}/cost/", {
    test_execution_id: executionId,
  });

export const runCostKey = (executionId) => ["simulation-run-cost", executionId];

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
        ? (query) =>
            query.state.data?.state === RUN_COST_STATE.PROVISIONAL
              ? RUN_COST_PROVISIONAL_POLL_INTERVAL_MS
              : false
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
