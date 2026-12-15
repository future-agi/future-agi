import { useRef } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { getHarnessJob, listHarnessJobs } from "src/api/harness/harness";
import type {
  HarnessJobReadApi,
  RunCostDetailApi,
} from "src/generated/api-contracts/api.schemas";
import {
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

const COST_POLL_MS = MIN_FALLBACK_POLL_MS;

export const MAX_RUN_CREDITS = 2_147_483_647;
export const SIMULATION_CREDIT_USD = 0.01;

export function formatRunCreditsUsd(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "$0.00";
  const usd = value * SIMULATION_CREDIT_USD;
  return `$${usd.toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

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

  const queryClient = useQueryClient();
  const isEnabled = Boolean(executionId) && enabled;
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN &&
        event.test_execution_id === String(executionId)) ||
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB &&
        (event.test_execution_id === String(executionId) ||
          (resolvedJobIdRef.current !== null &&
            event.job_id === String(resolvedJobIdRef.current)))),
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey: runCostDetailKey(executionId) });
    },
  });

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
    enabled: isEnabled,
    retry: false,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) => {
      const state = query.state.data?.state;
      const active =
        enabled && (live || state === "running" || state === "provisional");
      return fallbackRefetchInterval(query, {
        active,
        baseMs: COST_POLL_MS,
      });
    },
    meta: { errorHandled: true },
  });
}
