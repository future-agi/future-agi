// How the Usage page writes quantities and rates.

import { fCurrency, fUsage, formatUsageUnit } from "src/utils/format-number";

import { isDollarUnit } from "../billingUnits";
import { isIncludedAtNoCharge, sharedAllowanceFor } from "./statement-families";

/** "Above 1,000,000 requests" for the server's "Above 1000000 request". */
export function readableTierRange(range, unit) {
  const text = String(range ?? "")
    .split(" ")
    .map((word) =>
      /^\d{4,}$/.test(word) ? Number(word).toLocaleString("en-US") : word,
    )
    .join(" ");
  if (!unit) return text;
  // Also in brackets or before a comma: "All usage (gb_month)".
  const label = formatUsageUnit(unit);
  const escaped = String(unit).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return text.replace(new RegExp(`\\b${escaped}\\b`, "g"), label);
}

export function getSingularUnit(unit) {
  if (!unit) return "unit";
  return formatUsageUnit(unit, 1) || "unit";
}

export function formatTierRate(rateStr) {
  if (rateStr == null) return "$0";
  const num = parseFloat(String(rateStr).replace(/[^0-9.-]/g, ""));
  if (!Number.isFinite(num) || num === 0) return "$0";
  return fCurrency(num, true);
}

const DISCRETE_UNITS = new Set([
  "event",
  "events",
  "request",
  "requests",
  "hit",
  "hits",
  "token",
  "tokens",
  "call",
  "calls",
  "run",
  "runs",
  "check",
  "checks",
  "trace",
  "traces",
  "credit",
  "credits",
  "command",
  "commands",
]);

export function isDiscreteUnit(unit) {
  return DISCRETE_UNITS.has(
    String(unit || "")
      .trim()
      .toLowerCase(),
  );
}

export function normalizeUsageValue(value, unit) {
  const numericValue = Number(value || 0);
  if (!Number.isFinite(numericValue)) return 0;
  return isDiscreteUnit(unit) ? Math.round(numericValue) : numericValue;
}

export function formatUsageNumber(value, unit, { exact = false } = {}) {
  const normalizedValue = normalizeUsageValue(value, unit);
  if (normalizedValue === 0) return "0";

  if (exact) {
    return normalizedValue.toLocaleString(undefined, {
      maximumFractionDigits: isDiscreteUnit(unit) ? 0 : 4,
    });
  }

  if (normalizedValue >= 1e9) return `${(normalizedValue / 1e9).toFixed(1)}B`;
  if (normalizedValue >= 1e6) return `${(normalizedValue / 1e6).toFixed(1)}M`;
  if (normalizedValue >= 1e3) return `${(normalizedValue / 1e3).toFixed(1)}K`;
  if (Number.isInteger(normalizedValue))
    return normalizedValue.toLocaleString();
  return normalizedValue.toFixed(1);
}

export function formatUsage(value, unit, options) {
  const normalizedValue = normalizeUsageValue(value, unit);
  const formattedNumber = formatUsageNumber(value, unit, options);
  const label = formatUsageUnit(unit, normalizedValue);
  return label ? `${formattedNumber} ${label}` : formattedNumber;
}

/**
 * A quantity in the meter's own unit. A tiny one is not shown as zero, and a
 * credit is a dollar, so its cents are shown.
 */
export function meterQuantity(value, unit) {
  const quantity = Number(value || 0);
  if (isDollarUnit(unit)) {
    return quantity.toLocaleString("en-US", {
      style: "currency",
      currency: "USD",
    });
  }
  if (/^credits?$/i.test(unit || "") && !Number.isInteger(quantity)) {
    const cents = quantity.toLocaleString("en-US", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    return `${cents} ${formatUsageUnit(unit, quantity)}`;
  }
  return quantity > 0 && quantity < 0.0001
    ? fUsage(quantity, unit)
    : formatUsage(quantity, unit, { exact: true });
}

/** What of a meter is free, and what is billed where that is known. */
export function allowanceText(dim, periodMonthCount = 1) {
  if (isIncludedAtNoCharge(dim)) return "Included at no charge";
  const allowance = Number(dim.free_allowance || 0);
  if (!(allowance > 0)) return "";
  const unit = dim.display_unit;
  const free = `${meterQuantity(allowance, unit)} free`;
  // A free amount of the Developer plan can be there once and for all.
  const isOnce = dim.free_period === "once";
  const each = periodMonthCount > 1 && !isOnce ? " each month" : "";
  const shared = sharedAllowanceFor(dim.key);
  // How much of a shared allowance this meter took is not in the reply.
  if (shared) return `${free}${each}, shared by ${shared.label}`;
  const billed = Number(dim.current_usage || 0) - allowance;
  // Allowances are monthly, so over several months the difference says nothing.
  // Not every meter is charged above its allowance.
  const charged = Number(dim.estimated_cost || 0) > 0;
  if (periodMonthCount > 1 || billed <= 0 || !charged) return `${free}${each}`;
  return `${free}, ${meterQuantity(billed, unit)} billed`;
}
