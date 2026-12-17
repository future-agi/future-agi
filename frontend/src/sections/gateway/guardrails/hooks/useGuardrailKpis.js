import {
  useGuardrailOverview,
  useGuardrailRules,
  useGuardrailTrends,
} from "./useGuardrailAnalytics";
import { EMPTY } from "../../utils/formatters";

// A query still showing the previous window's answer (placeholder data while
// the new window loads) is not read: the cells must never mix two windows.
const read = (query) =>
  !query.isLoading &&
  !query.isError &&
  !query.isPlaceholderData &&
  query.data != null;

const sum = (list, field) =>
  list.reduce((total, item) => total + Number(item?.[field] || 0), 0);

/**
 * The guardrail totals for a window, from one place so every strip that
 * shows them (the Analytics tab and the Rules tab) reads the same numbers:
 *
 * - Requests: every request in the window (the overview).
 * - Matched: requests with at least one match, as the chart plots them (its
 *   series, else the overview while it loads or when it fails). Its share of
 *   requests never tops 100%.
 * - Rule blocks and rule warnings: rule results, as the per-rule table counts
 *   them (its rows, else the overview). One request can match several rules,
 *   so these can outnumber requests: they are counts, never a percentage. No
 *   endpoint says how many requests had a block or a warning.
 */
export function guardrailTotals({ overview, rules, trends }) {
  const o = (!overview.isPlaceholderData && overview.data) || {};
  const requests = o.total_requests ?? undefined;
  const series = Array.isArray(trends.data?.series) ? trends.data.series : [];
  const ruleList = Array.isArray(rules.data) ? rules.data : [];
  const matched = read(trends)
    ? sum(series, "trigger_count")
    : o.guardrail_triggered ?? undefined;
  const ruleBlocks = read(rules) ? sum(ruleList, "block_count") : o.block_count;
  const ruleWarnings = read(rules) ? sum(ruleList, "warn_count") : o.warn_count;
  const total = Number(requests);
  // A share only where it is one: never of no requests, never above 100%
  // when the two reads disagree.
  const matchedShare =
    matched != null && total > 0 && Number(matched) <= total
      ? (Number(matched) / total) * 100
      : null;
  const rawLatency = o.avg_guardrail_latency_ms;
  const avgLatencyMs =
    rawLatency !== undefined &&
    rawLatency !== null &&
    rawLatency !== "" &&
    Number.isFinite(Number(rawLatency))
      ? Number(rawLatency)
      : null;
  return {
    requests,
    matched,
    matchedShare,
    ruleBlocks,
    ruleWarnings,
    avgLatencyMs,
  };
}

// "812 ms" or "1.24 s", with a space as the Providers tab writes it. No
// request in the window means no latency: the empty mark, never "0 ms".
export function guardrailLatency(ms, requests) {
  if (ms === null || ms === undefined || !Number(requests)) return EMPTY;
  const n = Number(ms);
  if (!Number.isFinite(n)) return EMPTY;
  return n >= 1000 ? `${(n / 1000).toFixed(2)} s` : `${Math.round(n)} ms`;
}

const count = (value) =>
  value === undefined || value === null
    ? EMPTY
    : Number(value).toLocaleString();

/** The strip cells for guardrailTotals, in the order both tabs show them. */
export function guardrailTotalItems(
  totals,
  { overviewFailed = false, failureShown = false } = {},
) {
  // A missing total says why: left out of the answer, or not loaded (unless
  // the page already says the overview failed).
  const missing = overviewFailed
    ? failureShown
      ? null
      : "Not loaded"
    : "Not reported";
  const item = (label, value, detail = null) => ({
    label,
    value: count(value),
    detail: value != null ? detail : missing,
  });
  const items = [
    item("Requests", totals.requests),
    item(
      "Matched",
      totals.matched,
      totals.matchedShare != null ? `${totals.matchedShare.toFixed(1)}%` : null,
    ),
    item("Rule blocks", totals.ruleBlocks),
    item("Rule warnings", totals.ruleWarnings),
  ];
  if (totals.avgLatencyMs !== null && totals.avgLatencyMs !== undefined) {
    items.push({
      label: "Avg latency",
      value: guardrailLatency(totals.avgLatencyMs, totals.requests),
      detail: null,
    });
  }
  return items;
}

/**
 * The three guardrail analytics reads for a window and the totals drawn from
 * them. `granularity` is the chart's bucket size; `failureShown` when the page
 * says the overview failed itself.
 */
export function useGuardrailKpis({ start, end, granularity, failureShown }) {
  const window = { start, end };
  const overview = useGuardrailOverview(window);
  const rules = useGuardrailRules(window);
  const trends = useGuardrailTrends({ ...window, granularity });
  const totals = guardrailTotals({ overview, rules, trends });
  return {
    overview,
    rules,
    trends,
    totals,
    items: guardrailTotalItems(totals, {
      overviewFailed: overview.isError,
      failureShown,
    }),
  };
}
