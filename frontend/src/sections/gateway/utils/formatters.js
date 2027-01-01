import {
  formatExactMoney,
  isMoneyValue,
} from "src/sections/common/format/money";
import { formatUsdCost } from "src/utils/format-usd-cost";
import { cleanCost } from "./costNoise";

export { cleanCost };

// Float noise only comes from a number summed or multiplied in JS. A decimal
// string is the API's exact amount (MONEY-QUAL-31) and keeps every digit.
const denoise = (value) =>
  typeof value === "number" ? cleanCost(value) : value;

/**
 * Centralized formatting utilities for the gateway dashboard.
 * Single source of truth — do NOT duplicate these in section components.
 */

/** The one mark for a value that is missing or unknown (never 0, "-" or N/A). */
export const EMPTY = "\u2014";

export function formatNumber(value) {
  if (value == null) return EMPTY;
  const num = Number(value);
  if (!Number.isFinite(num)) return EMPTY;
  if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(1)}M`;
  if (num >= 1_000) return `${(num / 1_000).toFixed(1)}K`;
  return num.toLocaleString();
}

// Exact primary text, not rounded cells with hover-only detail.
function money(value) {
  return isMoneyValue(value) ? value : null;
}

/** Ledger/cell/balance styles retain grouping without a fractional digit cap. */
export function formatExactCost(value) {
  return formatExactMoney(value, { grouping: true });
}

/** Plain trace/dataset style deliberately remains ungrouped ($1000.00). */
export function formatCost(value) {
  return formatUsdCost(denoise(value), EMPTY);
}

export function formatCostCell(value) {
  return formatExactCost(denoise(value));
}

/**
 * An average cost before it is formatted: three significant digits, and never
 * fewer than cents. A quotient's digits need not end. For averages only: an
 * amount that was charged is shown exactly.
 */
export function roundAverageCost(value) {
  if (value == null || value === "") return value;
  const amount = Number(value);
  if (!Number.isFinite(amount) || amount === 0) return value;
  const places = 2 - Math.floor(Math.log10(Math.abs(amount)));
  return amount.toFixed(Math.min(20, Math.max(2, places)));
}

/** Exact primary text leaves no concealed digits requiring a tooltip. */
export function costTooltip() {
  return null;
}

export function formatBalance(value) {
  return formatExactCost(value);
}

export function balanceTooltip() {
  return null;
}

/** What a request's cost reads when the gateway found no price for it. */
export const NO_PRICE = "No price found";

export const UNPRICED_COST_SOURCE = "unpriced";

export const UNPRICED_LABEL = "Unpriced";

export const UNPRICED_TOOLTIP =
  "No price is set for this model, so this request was recorded without a cost. Add a model price to track request costs. Budgets use their own pricing and may still count this request.";

/** Whether the gateway found no price for a request (its cost is unknown, not 0). */
export function isUnpriced(log) {
  if (!log) return false;
  const taggedUnpriced = [
    log?.cost_source,
    log?.metadata?.cost_source,
    log?.billing?.cost_source,
  ].includes(UNPRICED_COST_SOURCE);
  if (!taggedUnpriced) return false;
  // A recorded nonzero cost always wins over a contradictory unpriced tag.
  if (log.cost == null || log.cost === "") return true;
  return Number(log.cost) === 0;
}

/** What a request's cost reads while the log does not have it yet. */
export const COST_PENDING = "Cost not known yet";

/** Whether the log does not have the request's cost yet (only a real `true`). */
export function isCostPending(log) {
  return log?.metadata?.cost_pending === true;
}

/** Why a request's cost is unknown, or null when it is known. */
export function unknownCostText(log) {
  if (isCostPending(log)) return COST_PENDING;
  return isUnpriced(log) ? NO_PRICE : null;
}

/**
 * Whether a request's cost is a control-plane estimate: the gateway tagged it
 * unpriced (blocking own-key budgets count it conservatively rather than using
 * this estimate), while the control plane recorded a positive cost from its
 * catalogue. A cost that is not known yet is no estimate.
 */
export function isEstimatedCost(log) {
  if (!log || isCostPending(log)) return false;
  const taggedUnpriced = [
    log?.cost_source,
    log?.metadata?.cost_source,
    log?.billing?.cost_source,
  ].includes(UNPRICED_COST_SOURCE);
  if (!taggedUnpriced) return false;
  const n = Number(log.cost);
  return Number.isFinite(n) && n > 0;
}

export const ESTIMATED_COST_HINT =
  "Estimated cost from the control plane catalogue; blocking budgets count unpriced own-key calls conservatively until a model price override is set.";

// A floor: the priced part of a total some of whose requests had no price.
const AT_LEAST = "\u2265\u00a0";

// An exact endpoint is itself a valid bound; do not snap stored decimals.
function boundCost(value) {
  return formatExactCost(value);
}

export function formatCostUpperBound(value) {
  return formatExactCost(value);
}

/** "3 of 6 requests had no price found"; "1 request ..." when the count is not known. */
export function unpricedNote(unpriced, requests) {
  const n = Number(unpriced) || 0;
  const total = requests == null || requests === "" ? null : Number(requests);
  const counted = Number.isFinite(total)
    ? `${n.toLocaleString()} of ${total.toLocaleString()} requests`
    : `${n.toLocaleString()} ${n === 1 ? "request" : "requests"}`;
  return `${counted} had no price found`;
}

/** "3 of 6 requests used an estimated cost"; "1 request ..." when the count is not known. */
export function estimatedNote(estimated, requests) {
  const n = Number(estimated) || 0;
  const total = requests == null || requests === "" ? null : Number(requests);
  const counted = Number.isFinite(total)
    ? `${n.toLocaleString()} of ${total.toLocaleString()} requests`
    : `${n.toLocaleString()} ${n === 1 ? "request" : "requests"}`;
  return `${counted} used an estimated cost`;
}

/**
 * How a cost total reads when the gateway may have found no price for some
 * of its requests (the API's unpriced_requests: each is summed as 0), or when
 * the control plane filled in estimated prices (estimated_cost_requests).
 * Unknown is not free:
 * - every request unpriced: EMPTY, titled NO_PRICE, as a Logs row reads;
 * - some, with a priced part of 0: EMPTY too ("≥ $0.00" says nothing),
 *   titled "No price found for 20 of 30 requests";
 * - some: the priced part as a floor ("≥ $0.035"), titled with how many had
 *   none; floored to ledger precision below a dollar, cents above, regardless of the
 *   cell or custom display format (never "≥ <$0.0001");
 * - none: the amount (`cell`: formatCostCell, titled with the exact amount).
 * When estimated > 0, the rendered figure is marked with "(est.)" and its
 * title notes that part (or all) of the figure is an estimate while blocking
 * budgets count unpriced own-key calls conservatively.
 * `format` replaces a fully priced amount's format (a non-zero amount it
 * rounds to zero uses shared display); `of` names the figure in the title
 * ("total", "average", "estimate"). Returns { text, title, unknown }.
 */
export function costTotal(
  value,
  { unpriced, estimated, requests, cell = false, format, of = "total" } = {},
) {
  const n = Number(unpriced) || 0;
  const est = Number(estimated) || 0;
  const total = requests == null || requests === "" ? null : Number(requests);
  const known = Number.isFinite(total);
  if (n > 0 && known && n >= total) {
    return { text: EMPTY, title: NO_PRICE, unknown: true };
  }
  const amount = money(value);
  if (amount === null) return { text: EMPTY, title: null, unknown: false };
  if (
    n > 0 &&
    formatExactMoney(amount, { minimumFractionDigits: 0 }) === "$0"
  ) {
    const of_ = known
      ? `${n.toLocaleString()} of ${total.toLocaleString()}`
      : n.toLocaleString();
    return {
      text: EMPTY,
      title: `${NO_PRICE} for ${of_} ${n === 1 && !known ? "request" : "requests"}`,
      unknown: true,
    };
  }
  if (n > 0) {
    const baseTitle = `${unpricedNote(n, total)}, so this ${of} counts only the priced ones.`;
    return {
      text:
        est > 0
          ? `${AT_LEAST}${boundCost(amount)} (est.)`
          : `${AT_LEAST}${boundCost(amount)}`,
      title:
        est > 0
          ? `${baseTitle} ${estimatedNote(est, total)} (blocking budgets count unpriced own-key calls conservatively).`
          : baseTitle,
      unknown: false,
    };
  }
  // Callers may no longer silently replace money with a rounded custom label.
  const shown = cell ? formatCostCell(value) : formatCost(value);
  if (est > 0) {
    const scope = known && est >= total ? `this ${of}` : `part of this ${of}`;
    return {
      text: `${shown} (est.)`,
      title: `${estimatedNote(est, total)}, so ${scope} is an estimate; blocking budgets count unpriced own-key calls conservatively.`,
      unknown: false,
    };
  }
  return {
    text: shown,
    title: cell && !format ? costTooltip(value) : null,
    unknown: false,
  };
}

/** Exact ticks need no separate focus-only/hover-only recovery path. */
export function formatCostTick(value) {
  return formatCost(value);
}

const COMPACT_USD = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  notation: "compact",
  minimumFractionDigits: 0,
  maximumFractionDigits: 1,
});

/**
 * A cost on a chart: a value-axis tick, a bar's or a slice's value, a donut's
 * total, a tooltip (Analytics > Cost). The grids' format (formatCostCell:
 * grouped thousands, the exact digits). `compact` shortens $1,000 and up
 * ("$25K") on an axis too narrow for full amounts; the bars' labels and the
 * tooltips keep the exact amount.
 */
export function formatChartCost(value, { compact = false } = {}) {
  const amount = Number(value);
  if (compact && Number.isFinite(amount) && Math.abs(amount) >= 1000) {
    return COMPACT_USD.format(amount);
  }
  return formatCostCell(value);
}

export function formatPercent(value, decimals = 1) {
  if (value == null) return EMPTY;
  const num = Number(value);
  if (!Number.isFinite(num)) return EMPTY;
  return `${num.toFixed(decimals)}%`;
}

export function formatLatency(ms) {
  if (ms == null) return EMPTY;
  const num = Number(ms);
  if (!Number.isFinite(num)) return EMPTY;
  if (num >= 1000) return `${(num / 1000).toFixed(2)}s`;
  return `${Math.round(num)}ms`;
}

function validDate(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

export function formatDate(dateStr) {
  const date = validDate(dateStr);
  if (!date) return EMPTY;
  return date.toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
}

export function formatDateTime(dateStr) {
  const date = validDate(dateStr);
  if (!date) return EMPTY;
  return date.toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/**
 * A span of time a person can read: "850 ms", "1.50 s", "2 m 53 s",
 * "48 h 13 m". Under a minute keeps the latency form; from a minute on it
 * is whole units (h, m, s), zero units after the first dropped.
 */
export function formatDuration(ms) {
  if (ms == null || ms === "") return EMPTY;
  const n = Number(ms);
  if (!Number.isFinite(n)) return EMPTY;
  if (n < 0) return `-${formatDuration(-n)}`;
  if (n < 1000) return `${Math.round(n)} ms`;
  if (n < 59500) return `${(n / 1000).toFixed(2)} s`;
  const total = Math.round(n / 1000);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const sec = total % 60;
  return [h && `${h} h`, (h || m) && `${m} m`, (!h || sec) && `${sec} s`]
    .filter(Boolean)
    .join(" ");
}

/** A whole count with grouping ("1,234"); EMPTY when it is not a number. */
export function formatCount(value) {
  if (value == null) return EMPTY;
  const num = Number(value);
  if (!Number.isFinite(num)) return EMPTY;
  return num.toLocaleString();
}

export const formatTokens = formatCount;
