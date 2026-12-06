import { useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
import { getHarnessJob, listHarnessJobs } from "src/api/harness/harness";
import axios from "src/utils/axios";
import type {
  HarnessJobReadApi,
  RunCostDetailApi,
} from "src/generated/api-contracts/api.schemas";

const COST_POLL_MS = 5000;

export const MAX_RUN_CREDITS = 2_147_483_647;

export const runCostDetailKey = (executionId: string | null | undefined) =>
  ["simulate-run-cost-detail", executionId] as const;

/**
 * Format a credit value for display: integers and numbers >= 10 show whole
 * credits with grouping ("1,200"); smaller fractional figures keep up to 2
 * decimals without trailing zeros ("4.5", "0.25").
 */
export function formatRunCredits(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "0";
  const rounded =
    Math.abs(value) >= 10 || Number.isInteger(value)
      ? Math.round(value)
      : Math.round(value * 100) / 100;
  return rounded.toLocaleString("en-US", {
    maximumFractionDigits: Math.abs(rounded) >= 10 ? 0 : 2,
  });
}

export function formatRunCreditsWithUnit(
  value: number | null | undefined,
): string {
  const formatted = formatRunCredits(value);
  return `${formatted} ${formatted === "1" ? "credit" : "credits"}`;
}

export function formatRunCreditsRange(low: number, high: number): string {
  const lowStr = formatRunCredits(low);
  const highStr = formatRunCredits(high);
  if (lowStr === highStr) {
    return `≈ ${lowStr} ${lowStr === "1" ? "credit" : "credits"}`;
  }
  return `≈ ${lowStr}–${highStr} credits`;
}

export function formatCostQuantity(
  quantity: number | null | undefined,
  unit: "tokens" | "minutes" | null | undefined,
): string {
  if (quantity == null || !Number.isFinite(quantity) || !unit) return "—";
  if (unit === "tokens") {
    if (quantity >= 1_000_000) {
      return `${(quantity / 1_000_000).toLocaleString("en-US", { maximumFractionDigits: 2 })}M tokens`;
    }
    if (quantity >= 1_000) {
      return `${(quantity / 1_000).toLocaleString("en-US", { maximumFractionDigits: 1 })}K tokens`;
    }
    return `${Math.round(quantity).toLocaleString("en-US")} tokens`;
  }
  const rounded = Math.round(quantity * 100) / 100;
  return `${rounded.toLocaleString("en-US", { maximumFractionDigits: 2 })} min`;
}

export function formatCostRate(
  rateCredits: number | null | undefined,
  unit: "tokens" | "minutes" | null | undefined,
): string {
  if (rateCredits == null || !Number.isFinite(rateCredits) || !unit) {
    return "—";
  }
  if (unit === "tokens") {
    const perMillion = rateCredits * 1_000_000;
    return `${formatRunCredits(perMillion)} / 1M tokens`;
  }
  return `${formatRunCredits(rateCredits)} / min`;
}

export function formatCostTimestamp(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString("en-US", {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

async function fetchRunCostDetail(
  executionId: string,
  knownJobId: string | null,
): Promise<{ jobId: string | null; cost: RunCostDetailApi | null }> {
  if (knownJobId) {
    const job = (await getHarnessJob(knownJobId)) as HarnessJobReadApi;
    return { jobId: job?.job?.job_id ?? knownJobId, cost: job?.cost ?? null };
  }
  const jobs = (await listHarnessJobs()) as HarnessJobReadApi[];
  if (!Array.isArray(jobs)) return { jobId: null, cost: null };
  const match = jobs.find(
    (item) => item?.platform?.test_execution_id === executionId,
  );
  if (!match) return { jobId: null, cost: null };
  return {
    jobId: match.job?.job_id ?? null,
    cost: match.cost ?? null,
  };
}

/**
 * Loads the hosted run's detailed cost breakdown (`by_action`, `not_in_total`,
 * `uncounted`, and late-usage adjustments) from `GET /simulate/api/harness-jobs/{id}/`.
 * When `harnessJobId` is not yet known (e.g. a deep link to a run page), looks up
 * the matching job once from `GET /simulate/api/harness-jobs/` and caches its id.
 */
export function useRunCostDetail(
  executionId: string | null | undefined,
  {
    harnessJobId = null,
    enabled = true,
    live = false,
  }: {
    harnessJobId?: string | null;
    enabled?: boolean;
    live?: boolean;
  } = {},
) {
  const resolvedForExecutionRef = useRef<string | null | undefined>(
    executionId,
  );
  const resolvedJobIdRef = useRef<string | null>(harnessJobId);
  if (resolvedForExecutionRef.current !== executionId) {
    resolvedForExecutionRef.current = executionId;
    resolvedJobIdRef.current = harnessJobId;
  } else if (harnessJobId && resolvedJobIdRef.current !== harnessJobId) {
    resolvedJobIdRef.current = harnessJobId;
  }

  return useQuery<RunCostDetailApi | null>({
    queryKey: runCostDetailKey(executionId),
    queryFn: async () => {
      if (!executionId) return null;
      const result = await fetchRunCostDetail(
        executionId,
        resolvedJobIdRef.current,
      );
      if (result.jobId) resolvedJobIdRef.current = result.jobId;
      return result.cost;
    },
    enabled: Boolean(executionId) && enabled,
    retry: false,
    refetchInterval: (query) => {
      if (!enabled) return false;
      const state = query.state.data?.state;
      if (live || state === "running" || state === "provisional") {
        return COST_POLL_MS;
      }
      return false;
    },
    meta: { errorHandled: true },
  });
}


export const RUN_COST_STATE = Object.freeze({
  PROVISIONAL: "provisional",
  FINAL: "final",
} as const);

export const RUN_COST_NOT_IN_TOTAL_STATUS = Object.freeze({
  BILLED_BY_PROVIDER: "billed_by_provider",
  CUSTOMER_HOSTED: "customer_hosted",
  PENDING: "pending",
  NOT_CHARGED: "not_charged",
} as const);

export const RUN_COST_PROVISIONAL_BACKOFF_MS = Object.freeze([
  15000, 30000, 60000, 120000, 300000,
]);

export const RUN_COST_PROVISIONAL_POLL_INTERVAL_MS =
  RUN_COST_PROVISIONAL_BACKOFF_MS[0];

export const runCostPath = (executionId: string) =>
  apiPath("/simulate/v3/test-executions/{test_execution_id}/cost/", {
    test_execution_id: executionId,
  });

export const runCostKey = (executionId: string | null | undefined) =>
  ["simulation-run-cost", executionId] as const;

export function provisionalPollIntervalMs(
  query: any,
  backoffSchedule: readonly number[] = RUN_COST_PROVISIONAL_BACKOFF_MS,
): number | false {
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

export async function fetchRunCost(
  executionId: string,
  { signal }: { signal?: AbortSignal } = {},
) {
  const response = await axios.get(runCostPath(executionId), { signal });
  return response.data;
}

export function useRunCost(
  executionId: string | null | undefined,
  {
    enabled = true,
    pollWhileProvisional = false,
    refetchInterval,
  }: {
    enabled?: boolean;
    pollWhileProvisional?: boolean;
    refetchInterval?: number | false | ((query: unknown) => number | false);
  } = {},
) {
  const resolvedRefetchInterval =
    refetchInterval !== undefined
      ? refetchInterval
      : pollWhileProvisional
        ? (query: unknown) => provisionalPollIntervalMs(query)
        : false;

  const query = useQuery({
    queryKey: runCostKey(executionId),
    queryFn: ({ signal }) => fetchRunCost(executionId as string, { signal }),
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
