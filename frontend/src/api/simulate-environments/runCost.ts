import { useRef } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
import { getHarnessJob, listHarnessJobs } from "src/api/harness/harness";
import axios from "src/utils/axios";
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

/**
 * US dollars in one simulation credit. The backend charges runs and enforces
 * their credit limits in the same unit (simulate/services/harness_usage.py),
 * so every credit-to-dollar figure on screen reads from here.
 */
export const SIMULATION_CREDIT_USD = 1;

/** The credit's dollar value as the limit fields show it ("$1/credit"). */
export const SIMULATION_CREDIT_RATE_LABEL = `$${SIMULATION_CREDIT_USD.toLocaleString(
  "en-US",
  { maximumFractionDigits: 2 },
)}/credit`;

/**
 * Credits for an amount the API counts in US cents: what AI model use is
 * metered in on every plan (a build's `consumption.ai_credits`, and the
 * estimates of an analysis, a question or a report). Shown as sent, $0.24
 * would read as 24 credits beside a run's $1 credits.
 */
export const creditsFromCents = (cents: number): number =>
  cents / (100 * SIMULATION_CREDIT_USD);

/** A credit amount as the API sends it: a number, or a decimal string ("130.00"). */
export type CreditAmount = number | string | null | undefined;

const DECIMAL_TEXT = /^-?\d+(\.\d+)?$/;

/**
 * Reads a credit amount from the API. Credit limits are stored as decimals, so
 * a field can arrive as a number (130) or as decimal text ("130.00"); both read
 * as 130. Anything else (null, "", "abc", NaN) reads as null.
 */
export function parseCredits(value: unknown): number | null {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!DECIMAL_TEXT.test(trimmed)) return null;
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) ? parsed : null;
}

/**
 * A credit limit exactly as set, grouped and with up to 2 decimals
 * ("130", "1,500", "1.3"). Empty when the amount does not parse.
 */
export function formatCreditLimit(value: CreditAmount): string {
  const credits = parseCredits(value);
  if (credits == null) return "";
  return credits.toLocaleString("en-US", { maximumFractionDigits: 2 });
}

/** The text a credit-limit input starts from: "130" for 130 or "130.00". */
export function creditLimitInputValue(value: CreditAmount): string {
  const credits = parseCredits(value);
  if (credits == null) return "";
  return String(Math.round(credits * 100) / 100);
}

export const CREDIT_LIMIT_INPUT_ERROR =
  "Enter a number of credits from 0.01, with up to 2 decimals.";
export const CREDIT_LIMIT_NOT_A_NUMBER_ERROR =
  "Enter a valid number of credits.";
export const CREDIT_LIMIT_TOO_SMALL_ERROR = "Enter at least 0.01 credits.";
export const CREDIT_LIMIT_TOO_LARGE_ERROR = `Enter ${MAX_RUN_CREDITS.toLocaleString("en-US")} credits or less.`;
export const CREDIT_LIMIT_TOO_MANY_DECIMALS_ERROR =
  "Use at most 2 decimal places.";

const CREDIT_LIMIT_TEXT = /^\d+(\.\d{1,2})?$/;

/**
 * Reads a typed credit limit. The API takes a limit in credits from 0.01 with
 * up to 2 decimals, so "130", "12.5" and "0.25" are limits and "1.234", "-3",
 * "0" and "abc" are not. Empty text is no limit (null value, no error).
 */
export function parseCreditLimitInput(raw: string): {
  value: number | null;
  error: string | null;
} {
  const trimmed = raw.trim();
  if (!trimmed) return { value: null, error: null };
  if (!DECIMAL_TEXT.test(trimmed)) {
    return { value: null, error: CREDIT_LIMIT_NOT_A_NUMBER_ERROR };
  }
  const value = Number(trimmed);
  if (!Number.isFinite(value)) {
    return { value: null, error: CREDIT_LIMIT_NOT_A_NUMBER_ERROR };
  }
  if (value < 0.01) {
    return { value: null, error: CREDIT_LIMIT_TOO_SMALL_ERROR };
  }
  if (value > MAX_RUN_CREDITS) {
    return { value: null, error: CREDIT_LIMIT_TOO_LARGE_ERROR };
  }
  if (!CREDIT_LIMIT_TEXT.test(trimmed)) {
    return { value: null, error: CREDIT_LIMIT_TOO_MANY_DECIMALS_ERROR };
  }
  return { value, error: null };
}

export function formatRunCreditsUsd(value: CreditAmount): string {
  const credits = parseCredits(value);
  if (credits == null) return "$0.00";
  const usd = credits * SIMULATION_CREDIT_USD;
  return `$${usd.toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

export const runCostDetailKey = (executionId: string | null | undefined) =>
  ["simulate-run-cost-detail", executionId] as const;

/**
 * A credit total to the cent ("18.5", "1,200.25"). Below a cent it keeps two
 * significant digits ("0.0069"), so a small charge never reads as 0.
 */
export function formatCreditTotal(value: number): string {
  return value !== 0 && Math.abs(value) < 0.01
    ? value.toLocaleString("en-US", { maximumSignificantDigits: 2 })
    : value.toLocaleString("en-US", { maximumFractionDigits: 2 });
}

/**
 * Format a credit value for display: integers and numbers >= 10 show whole
 * credits with grouping ("1,200"); smaller fractional figures keep up to 2
 * decimals without trailing zeros ("4.5", "0.25"), and an amount under a cent
 * two significant digits ("0.0025").
 */
export function formatRunCredits(amount: CreditAmount): string {
  const value = parseCredits(amount);
  if (value == null) return "0";
  if (Math.abs(value) < 0.01) return formatCreditTotal(value);
  const rounded =
    Math.abs(value) >= 10 || Number.isInteger(value)
      ? Math.round(value)
      : Math.round(value * 100) / 100;
  return rounded.toLocaleString("en-US", {
    maximumFractionDigits: Math.abs(rounded) >= 10 ? 0 : 2,
  });
}

export function formatRunCreditsWithUnit(value: CreditAmount): string {
  const formatted = formatRunCredits(value);
  return `${formatted} ${formatted === "1" ? "credit" : "credits"}`;
}

// Sandbox compute is billed by the hour. The generated contract does not name
// these units yet, so a unit nobody named here is written as it was sent.
const HOURLY_UNITS: Record<string, string> = {
  vcpu_hour: "vCPU-hour",
  vcpu_hours: "vCPU-hour",
  gib_hour: "GiB-hour",
  gib_hours: "GiB-hour",
};

const costUnit = (unit: string, isOne: boolean): string => {
  const hourly = HOURLY_UNITS[unit];
  if (!hourly) return unit.replace(/_/g, " ");
  return isOne ? hourly : `${hourly}s`;
};

export function formatCostQuantity(
  quantity: number | null | undefined,
  unit: string | null | undefined,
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
  if (unit !== "minutes") {
    const formatted = formatCreditTotal(quantity);
    return `${formatted} ${costUnit(unit, formatted === "1")}`;
  }
  const rounded = Math.round(quantity * 100) / 100;
  return `${rounded.toLocaleString("en-US", { maximumFractionDigits: 2 })} min`;
}

export function formatCostRate(
  rateCredits: number | null | undefined,
  unit: string | null | undefined,
): string {
  if (rateCredits == null || !Number.isFinite(rateCredits) || !unit) {
    return "—";
  }
  if (unit === "tokens") {
    const perMillion = rateCredits * 1_000_000;
    return `${formatRunCredits(perMillion)} / 1M tokens`;
  }
  if (unit !== "minutes") {
    // An hour costs a few cents: 0.048 must not read as 0.05.
    const rate = rateCredits.toLocaleString("en-US", {
      maximumSignificantDigits: 4,
    });
    return `${rate} / ${costUnit(unit, true)}`;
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
  { signal }: { signal?: AbortSignal } = {},
): Promise<{ jobId: string | null; cost: RunCostDetailApi | null }> {
  if (knownJobId) {
    const job = (await getHarnessJob(knownJobId, {
      signal,
    })) as HarnessJobReadApi;
    return { jobId: job?.job?.job_id ?? knownJobId, cost: job?.cost ?? null };
  }
  const jobs = (await listHarnessJobs({ signal })) as HarnessJobReadApi[];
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
  const { connected, fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN &&
        event.test_execution_id === String(executionId)) ||
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB &&
        (event.test_execution_id === String(executionId) ||
          (resolvedJobIdRef.current !== null &&
            event.job_id === String(resolvedJobIdRef.current)))),
    onInvalidate: () => {
      queryClient.invalidateQueries({
        queryKey: runCostDetailKey(executionId),
      });
    },
  });

  return useQuery<RunCostDetailApi | null>({
    queryKey: runCostDetailKey(executionId),
    queryFn: async ({ signal }) => {
      if (!executionId) return null;
      const result = await fetchRunCostDetail(
        executionId,
        resolvedJobIdRef.current,
        { signal },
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
      // With the socket up too: usage reported during a run sends no event, nor
      // does the final cost of an Epoch's check run.
      if (connected && active) return COST_POLL_MS;
      return fallbackRefetchInterval(query, {
        active,
        baseMs: COST_POLL_MS,
      });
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

interface RunCostQuery {
  state?: {
    data?: { state?: string } | null;
    dataUpdateCount?: number;
    errorUpdateCount?: number;
  };
}

export function provisionalPollIntervalMs(
  query: RunCostQuery | null | undefined,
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
        ? (query: RunCostQuery) => provisionalPollIntervalMs(query)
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
