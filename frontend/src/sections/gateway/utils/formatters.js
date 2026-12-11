export const EMPTY = "\u2014";

/**
 * Centralized formatting utilities for the gateway dashboard.
 * Single source of truth — do NOT duplicate these in section components.
 */

export function formatNumber(value) {
  if (value == null) return "--";
  const num = Number(value);
  if (Number.isNaN(num)) return "--";
  if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(1)}M`;
  if (num >= 1_000) return `${(num / 1_000).toFixed(1)}K`;
  return num.toLocaleString();
}

export function formatCost(value) {
  if (value == null) return "—";
  const num = Number(value);
  if (!Number.isFinite(num)) return "—";

  const abs = Math.abs(num);

  if (abs >= 1000) return `$${(num / 1000).toFixed(1)}K`;
  if (abs >= 1) return `$${num.toFixed(2)}`;
  if (abs >= 0.01) return `$${num.toFixed(4)}`;
  if (abs >= 0.001) return `$${num.toFixed(5)}`;
  if (abs > 0) return `$${num.toFixed(7).replace(/0+$/, "0")}`;

  return "$0.00";
}

export const UNPRICED_COST_SOURCE = "unpriced";

export const UNPRICED_LABEL = "Unpriced";

export const UNPRICED_TOOLTIP =
  "No price is set for this model, so this request was recorded without a cost. Add a model price to track request costs. Budgets use their own pricing and may still count this request.";

/**
 * A log is "unpriced" only when the gateway tagged it
 * `metadata.cost_source === "unpriced"` AND cost is empty or zero.
 * Other cost sources (e.g. "org_custom") and nonzero costs always win, so
 * they keep showing the normal formatted cost.
 */
export function isUnpriced(log) {
  if (!log || log.metadata?.cost_source !== UNPRICED_COST_SOURCE) return false;
  if (log.cost == null || log.cost === "") return true;
  return Number(log.cost) === 0;
}

// Axis ticks sit on round values, so zeros past the cents only widen the label
export function formatCostTick(value) {
  return formatCost(value).replace(/(\.\d{2}\d*?)0+$/, "$1");
}

export function formatPercent(value, decimals = 1) {
  if (value == null) return "--";
  const num = Number(value);
  if (Number.isNaN(num)) return "--";
  return `${num.toFixed(decimals)}%`;
}

export function formatLatency(ms) {
  if (ms == null) return "--";
  const num = Number(ms);
  if (Number.isNaN(num)) return "--";
  if (num >= 1000) return `${(num / 1000).toFixed(2)}s`;
  return `${Math.round(num)}ms`;
}

export function formatDate(dateStr) {
  if (!dateStr) return "\u2014";
  return new Date(dateStr).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
}

export function formatDateTime(dateStr) {
  if (!dateStr) return "\u2014";
  return new Date(dateStr).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function formatTokens(value) {
  if (value == null) return "0";
  const num = Number(value);
  if (Number.isNaN(num)) return "0";
  return num.toLocaleString();
}
