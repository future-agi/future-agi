// What each metered price of the plans reply reads like, for the table on Plans
// & Pricing and for its list of all rates.

import { canonicalEntries } from "src/utils/utils";
import { DEFAULT_GATEWAY_LOG_STORAGE_OPTIONS } from "../BillingV2/retentionConstants";
import { sharedAllowanceFor } from "../UsageSummaryV2/statement-families";
import {
  PASS_THROUGH_TEXT,
  billingUnit,
  dollarMeterText,
  formatCatalogUnitPrice,
  scaledUnitPriceHint,
  unitPriceText,
} from "../billingUnits";

// Usage billed in credits on the invoice, so the rate tables have no
// per-unit row for it.
export const CREDIT_BILLED_DIMENSIONS = new Set(["rl_environment_model_usd"]);

const RETENTION = "retention_extended_gb_month";
const GATEWAY_LOGS = "gateway_logs_gb";
// Costs nothing however much is used, so it is no price.
const INCLUDED_METERS = new Set(["setup_helper_runs"]);

const priceOf = (tier) => Number(tier?.price_per_unit || 0);
const tiersOf = (dim) => (Array.isArray(dim?.tiers) ? dim.tiers : []);

const count = (value) => {
  const num = Number(value);
  if (num >= 1_000_000_000) return `${+(num / 1_000_000_000).toPrecision(3)}B`;
  if (num >= 1_000_000) return `${+(num / 1_000_000).toPrecision(3)}M`;
  return num.toLocaleString("en-US");
};

const isIncluded = (meter, dim) =>
  INCLUDED_METERS.has(meter) || dim?.is_included === true;

// Internal meters and meters that are not billable are implementation details,
// even when the catalog marks them as included.  Keeping them out here means
// neither the table nor the all-rates drawer can expose their display names.
const isExcludedMeter = (meter, dim) =>
  meter === "setup_helper_runs" ||
  dim?.is_internal === true ||
  dim?.is_paid === false;

/** Extended retention is sold on Team and Business only. */
function retentionTerms(dim, plan) {
  const price = tiersOf(dim)
    .map(priceOf)
    .find((one) => one > 0);
  if (dim?.available !== false && plan !== "developer" && price > 0)
    return null;
  if (plan === "enterprise") {
    return { range: "Set in your contract", price: "By contract" };
  }
  const rate = Number(dim?.plan_rates?.team ?? dim?.plan_usd?.team ?? 0);
  return {
    range: "Not included on Developer",
    price:
      rate > 0
        ? `Upgrade to Team or Business: ${unitPriceText(rate, dim.display_unit)}`
        : "Upgrade to Team or Business",
  };
}

/** Each way of keeping gateway logs has its own price. */
function logModes(dim) {
  const raw = tiersOf(dim)
    .map(priceOf)
    .find((one) => one > 0);
  const modes =
    Array.isArray(dim?.mode_rates) && dim.mode_rates.length > 0
      ? dim.mode_rates.map((mode) => ({ key: mode.mode, usd: mode.usd_per_gb }))
      : DEFAULT_GATEWAY_LOG_STORAGE_OPTIONS.map((mode) => ({
          key: mode.key,
          usd: mode.key === "raw_050" && raw ? raw : mode.usdPerGb,
        }));
  const names = {
    off: "Logs off (default)",
    raw_050: "Raw logs",
    observe_100: "Full traces, where already on",
  };
  return modes.map(({ key, usd }) => ({
    label: names[key] || String(key).replace(/_/g, " "),
    price: unitPriceText(usd, dim?.display_unit || "gb"),
  }));
}

function allowanceTerms(meter, dim) {
  const amount = Number(dim?.free_allowance || 0);
  if (!(amount > 0)) return null;
  const period =
    { once: ", once", month: " each month" }[dim.free_period] ?? "";
  const shared = dim.free_pool ? sharedAllowanceFor(meter) : null;
  return {
    text: `First ${count(amount)} ${billingUnit(dim.display_unit, amount)}${period}`,
    shared: shared ? `shared by ${shared.label}` : "",
  };
}

function rateRows(meter, dim, plan) {
  const unit = dim?.display_unit || "unit";
  const dollarText = dollarMeterText(meter, unit);
  if (dollarText) {
    return [
      {
        range: dollarText === PASS_THROUGH_TEXT ? "Pass-through" : "All usage",
        price: dollarText,
      },
    ];
  }
  if (meter === RETENTION) {
    const terms = retentionTerms(dim, plan);
    if (terms) return [terms];
  }
  const free = allowanceTerms(meter, dim);
  const rows = free
    ? [
        {
          range: free.shared ? `${free.text}, ${free.shared}` : free.text,
          isFree: true,
        },
      ]
    : [];
  if (meter === GATEWAY_LOGS) {
    return [
      ...rows,
      ...logModes(dim).map(({ label, price }) => ({ range: label, price })),
    ];
  }
  const tiers = tiersOf(dim);
  // Older plans price storage by the month it is kept.
  const suffix = meter === "storage" ? "/mo" : "";
  const lowest = Math.min(...tiers.map(priceOf).filter((price) => price > 0));
  tiers.forEach((tier, index) => {
    const from = tiers[index - 1]?.up_to || 0;
    if (priceOf(tier) === 0) {
      // At $0 without an allowance it is not on sale to this plan. "Free" would
      // promise it.
      if (!tier.up_to && !free) return;
      rows.push({
        range: tier.up_to
          ? `First ${count(tier.up_to)} ${billingUnit(unit)}`
          : "All usage",
        isFree: true,
      });
      return;
    }
    let range = free ? "Above the free allowance" : "All usage";
    if (tiers.length > 1) {
      range = tier.up_to
        ? `${count(from)} – ${count(tier.up_to)} ${billingUnit(unit)}`
        : `Above ${count(from)} ${billingUnit(unit)}`;
    }
    rows.push({
      range,
      price: `${unitPriceText(priceOf(tier), unit, lowest)}${suffix}`,
    });
  });
  return rows;
}

/**
 * The priced meters with their rows, and the names of those that cost nothing.
 * `plan` is the current plan's key.
 */
export function buildUsageRateTable(pricing, { plan } = {}) {
  const meters = [];
  const included = [];
  canonicalEntries(pricing || {}).forEach(([key, dim]) => {
    const meter = String(key || "").toLowerCase();
    if (CREDIT_BILLED_DIMENSIONS.has(meter) || isExcludedMeter(meter, dim))
      return;
    const name = dim?.display_name || key;
    if (isIncluded(meter, dim)) {
      included.push(name);
      return;
    }
    const rows = rateRows(meter, dim, plan);
    if (rows.length > 0) meters.push({ key, name, rows });
  });
  return { meters, included };
}

const perUnit = (price, unit) => {
  // Tiny per-unit rates also show their public-docs scale (per 1K / 100K / 1M).
  const scaled = scaledUnitPriceHint(price);
  const hint = scaled ? ` (${scaled})` : "";
  return `${formatCatalogUnitPrice(price)} / ${billingUnit(unit, 1)}${hint}`;
};

/** One line for the list of all rates, or null for what is not priced. */
export function usageRateLine(key, dim, { plan } = {}) {
  const meter = String(key || "").toLowerCase();
  const name = String(dim?.display_name || "").toLowerCase();
  if (
    meter.includes("seat") ||
    name.includes("seat fee") ||
    CREDIT_BILLED_DIMENSIONS.has(meter) ||
    isExcludedMeter(meter, dim) ||
    isIncluded(meter, dim)
  ) {
    return null;
  }
  const unit = dim?.display_unit || "unit";
  const line = {
    key: `catalog-${key}`,
    dimensionKey: meter,
    surface: dim?.display_name || key,
    rule: "Live rate from pricing catalog",
  };
  const dollarText = dollarMeterText(meter, unit);
  if (dollarText) {
    return {
      ...line,
      rate: dollarText,
      allowance:
        dollarText === PASS_THROUGH_TEXT
          ? "On top of your monthly commitment"
          : "Counts toward your monthly commitment",
    };
  }
  if (meter === RETENTION) {
    const terms = retentionTerms(dim, plan);
    if (terms) return { ...line, rate: terms.price, allowance: terms.range };
  }
  const free = allowanceTerms(meter, dim);
  const paid = tiersOf(dim).filter((tier) => priceOf(tier) > 0);
  const freeTier = tiersOf(dim).find((tier) => priceOf(tier) === 0);
  let allowance = "Metered per unit";
  if (freeTier?.up_to) {
    allowance = `First ${count(freeTier.up_to)} ${billingUnit(unit)} free`;
  } else if (free) {
    allowance = `${free.text} free${free.shared ? `, ${free.shared}` : ""}`;
  }
  if (meter === GATEWAY_LOGS) {
    const rate = logModes(dim)
      .map(({ label, price }) => `${label}: ${price}`)
      .join(" · ");
    return { ...line, rate, allowance };
  }
  if (paid.length === 0) return null;
  const first = perUnit(priceOf(paid[0]), unit);
  return {
    ...line,
    rate:
      paid.length === 1
        ? first
        : `${first}, down to ${perUnit(priceOf(paid.at(-1)), unit)} at volume`,
    allowance,
    rule:
      paid.length > 1
        ? `${paid.length} volume tiers from pricing catalog`
        : line.rule,
  };
}
