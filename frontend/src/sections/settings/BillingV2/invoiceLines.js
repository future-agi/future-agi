// What an invoice says in words: the name of a line, its rate, and the lines
// that lead from the usage to the total.

import {
  billedQuantityText,
  billingUnit,
  dollarMeterText,
  unitPriceText,
} from "../billingUnits";
import { fMoney } from "../UsageSummaryV2/usage-pricing";

// Readable names for Pricing V2 meter keys, used when an invoice line's
// description is a raw meter key (e.g. "sandbox_vcpu_hours"). Unknown
// snake_case keys are turned into words; anything else is shown as-is.
const INVOICE_METER_DISPLAY_NAMES = {
  observe_ingest_gb: "Observe Trace Ingest",
  gateway_logs_gb: "Gateway Log Storage",
  eval_code_checks: "Hosted Code Checks",
  eval_judge_runs: "Hosted Judge Runs",
  protect_checks: "Protect Checks",
  voice_sim_minutes: "Voice Simulation",
  real_call_scoring_minutes: "Real-Call Scoring",
  sandbox_vcpu_hours: "Sandbox Compute (vCPU-hr)",
  sandbox_ram_gib_hours: "Sandbox Memory (GiB-hr)",
  deployment_vcpu_hours: "Deployment Compute (vCPU-hr)",
  deployment_ram_gib_hours: "Deployment Memory (GiB-hr)",
  deployment_edge_requests: "Deployment Edge Requests",
  rl_environment_model_usd: "RL Environments",
  mcp_byo_calls: "MCP Tool Calls",
  mcp_managed_calls: "Managed MCP Calls",
  retention_traces_gb_month: "Extended Trace Retention",
  retention_gateway_logs_gb_month: "Extended Gateway Log Retention",
  retention_eval_results_gb_month: "Extended Eval Results Retention",
  retention_sim_recordings_gb_month: "Extended Simulation Recording Retention",
};

const SNAKE_CASE_KEY_RE = /^[a-z0-9]+(?:_[a-z0-9]+)+$/;

function humanizeMeterKey(raw) {
  const key = String(raw || "").toLowerCase();
  if (INVOICE_METER_DISPLAY_NAMES[key]) return INVOICE_METER_DISPLAY_NAMES[key];
  if (SNAKE_CASE_KEY_RE.test(key)) {
    return key
      .split("_")
      .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
      .join(" ");
  }
  return null;
}

// "Sandbox Compute: 1,234.50 vcpu_hour (2026-12)"
const QUANTITY_RE = /:\s*([\d.,]+)\s+([A-Za-z][\w-]*)(\s*\(\d{4}-\d{2}\))?$/;

/** The line's name; `withQuantity: false` where the quantity has a column. */
export function formatInvoiceLineDescription(
  item,
  { withQuantity = true } = {},
) {
  let raw = String(item?.description || item?.dimension || "").trim();
  if (!raw) return "Usage charge";
  raw = withQuantity
    ? raw.replace(QUANTITY_RE, (_all, count, unit, month = "") =>
        // Older units are words already ("GB", "events") and stay as they are.
        unit.includes("_") || /^usd$/i.test(unit)
          ? `: ${count} ${billingUnit(unit, Number(count.replace(/,/g, "")))}${month}`
          : `: ${count} ${unit}${month}`,
      )
    : raw.replace(QUANTITY_RE, "");
  const whole = humanizeMeterKey(raw);
  if (whole) return whole;
  // Backend format "{dimension} ({meter}): {qty} {unit} ({period})" — show a
  // readable meter name and keep the quantity details.
  const m = raw.match(/^([a-z0-9_]+) \(([a-z0-9_]+)\)(:.*)?$/i);
  if (m) {
    const name = humanizeMeterKey(m[2]) || humanizeMeterKey(m[1]) || m[2];
    return `${name}${m[3] || ""}`;
  }
  return raw;
}

const amountOf = (value) => {
  const parsed = Number(value ?? 0);
  return Number.isFinite(parsed) ? parsed : 0;
};
const cents = (value) => Math.round(amountOf(value) * 100);

const rateOf = (text) => amountOf(String(text ?? "").replace(/[^0-9.]/g, ""));

/**
 * The rates that a line was charged at. The stored unit price has four decimals,
 * so a price per token is 0 there; the tiers hold the exact one. A charged line
 * always has a rate: without tiers it is the average.
 */
export function invoiceRateTexts(item) {
  const inDollars = dollarMeterText(item?.dimension, item?.unit);
  if (inDollars) return [inDollars];
  const charged = (
    Array.isArray(item?.tier_breakdown) ? item.tier_breakdown : []
  ).filter((tier) => amountOf(tier?.cost) > 0 && rateOf(tier?.rate) > 0);
  if (charged.length > 0) {
    return charged.map((tier) => unitPriceText(rateOf(tier.rate), item.unit));
  }
  const quantity = amountOf(item?.quantity);
  const amount = Math.abs(amountOf(item?.amount));
  const price = amountOf(item?.unit_price);
  const isExact = Math.abs(price * quantity - amount) < 0.01;
  if (price > 0 && (isExact || quantity === 0)) {
    return [unitPriceText(price, item.unit)];
  }
  if (quantity > 0 && amount > 0) {
    const rate = unitPriceText(amount / quantity, item.unit);
    // Of a single unit it is the price, not an average.
    return [quantity === 1 ? rate : `${rate} on average`];
  }
  return [];
}

export const invoiceQuantityText = (item) =>
  billedQuantityText(item?.quantity, item?.unit);

const line = (label, amount) => ({ label, amount: amountOf(amount) });
const sumOf = (lines) => lines.reduce((sum, one) => sum + cents(one.amount), 0);

const isUsageLine = (item) =>
  Boolean(item?.dimension) &&
  (item.line_type === undefined || item.line_type === "usage");

// The lines that explain why the listed ones do not reach the total. The reply
// names the same fee on a line of its own or only in its figures, so a figure is
// added only when it is a part of what is missing.
function missingLines(invoice, missing) {
  const commitment = amountOf(invoice?.unconsumed_minimum_usd);
  const addons = amountOf(invoice?.addon_fees_usd);
  const contract = amountOf(invoice?.contract_fee_usd);
  // `platform_fee` is the sum of these three, where the reply names them.
  const platform = Math.max(
    0,
    amountOf(invoice?.platform_fee) - commitment - addons - contract,
  );
  const figures = [
    line("Monthly platform fee", platform),
    line("Rest of the monthly commitment", commitment),
    line("Add-on fees", addons),
    line("Contract price", contract),
    line(
      "Covered by your yearly plan",
      -Math.abs(amountOf(invoice?.prepaid_minimum_covered_usd)),
    ),
    line("Credits applied", -Math.abs(amountOf(invoice?.credits_applied))),
    line("Discounts", -Math.abs(amountOf(invoice?.discount_usd))),
    line("Tax", invoice?.tax),
  ].filter((one) => cents(one.amount) !== 0);
  for (let pick = (1 << figures.length) - 1; pick > 0; pick -= 1) {
    const chosen = figures.filter((_one, index) => pick & (1 << index));
    if (Math.abs(sumOf(chosen) - missing) <= 1) return chosen;
  }
  return null;
}

/**
 * The lines of an opened invoice from the reply itself. `isComplete` is false
 * when they do not reach the total, and the payment provider's own invoice has
 * to be asked.
 */
export function linesFromDetail(total, detail) {
  const items = Array.isArray(detail?.line_items) ? detail.line_items : [];
  const missing = cents(total) - sumOf(items);
  if (Math.abs(missing) <= 1) return { items, extra: [], isComplete: true };
  const extra = missingLines(detail?.invoice, missing);
  return { items, extra: extra ?? [], isComplete: extra !== null };
}

const otherLine = (total, lines) => {
  const rest = cents(total) - sumOf(lines);
  return Math.abs(rest) <= 1
    ? []
    : [line("Other charges and adjustments", rest / 100)];
};

/** The lines as they are, with what they leave open as a line of its own. */
export const withOtherLine = (total, items, extra) => [
  ...extra,
  ...otherLine(total, [...items, ...extra]),
];

/**
 * The lines of the payment provider's invoice. Our own usage lines take the
 * place of its usage line when both come to the same amount; otherwise they are
 * `meteredUsage`, shown apart, and in no sum.
 */
export function linesFromBreakdown(total, breakdown, items) {
  const groups = breakdown?.groups ?? {};
  const named = (list) =>
    (Array.isArray(list) ? list : []).map((one) =>
      line(one.name || one.description || "Charge", one.amount_usd),
    );
  const usage = items.filter(isUsageLine);
  const providerUsage = named(groups.usage);
  const isSameUsage =
    usage.length > 0 && Math.abs(sumOf(usage) - sumOf(providerUsage)) <= 1;
  const lines = [
    ...named(groups.plan),
    ...named(groups.addons),
    ...(isSameUsage ? [] : providerUsage),
    ...named(groups.credits),
    ...named(groups.other),
    line("Discounts", -Math.abs(amountOf(breakdown?.discount_usd))),
    line("Tax", breakdown?.tax_usd),
  ].filter((one) => cents(one.amount) !== 0);
  const shownUsage = isSameUsage ? usage : [];
  return {
    items: shownUsage,
    extra: withOtherLine(total, shownUsage, lines),
    meteredUsage: isSameUsage ? [] : usage,
  };
}

/**
 * What an invoice took from the customer's balance and from the card, and what
 * it keeps for the next one. Each figure is the first that `sources` name, and
 * null where none does: an older server, or an invoice only we have. The
 * breakdown sends its amounts as text.
 */
export function invoicePayment(...sources) {
  const figure = (key) => {
    const value = sources.find((one) => one?.[key] != null)?.[key];
    return value == null ? null : amountOf(value);
  };
  return {
    card: figure("amount_paid_usd"),
    balance: figure("balance_applied_usd"),
    kept: figure("kept_for_next_invoice_usd"),
  };
}

/** "$0.11 from your balance, $4.94 paid by card", or "" where the total says it. */
export function invoicePaymentText({ card, balance, kept }) {
  if (kept > 0) return `${fMoney(kept)} kept for your next invoice`;
  if (!(balance > 0)) return "";
  const fromBalance = `${fMoney(balance)} from your balance`;
  return card > 0
    ? `${fromBalance}, ${fMoney(card)} paid by card`
    : fromBalance;
}

/** Whether the payment provider has an invoice of its own for this row. */
export const hasProviderInvoice = (inv) =>
  Boolean(
    inv?.stripe_invoice_id ||
      inv?.hosted_invoice_url ||
      inv?.stripe_invoice_url ||
      String(inv?.id ?? "").startsWith("in_"),
  );
