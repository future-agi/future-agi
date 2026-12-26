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
  if (!CREDIT_LIMIT_TEXT.test(trimmed)) {
    return { value: null, error: CREDIT_LIMIT_INPUT_ERROR };
  }
  const value = Number(trimmed);
  if (!Number.isFinite(value) || value < 0.01 || value > MAX_RUN_CREDITS) {
    return { value: null, error: CREDIT_LIMIT_INPUT_ERROR };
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
