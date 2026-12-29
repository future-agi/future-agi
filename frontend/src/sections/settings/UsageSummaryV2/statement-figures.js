import { fMoney } from "./usage-pricing";

export const number = (value) => {
  const parsed = Number(value ?? 0);
  return Number.isFinite(parsed) ? parsed : 0;
};

/**
 * How far the usage has come against the plan minimum, or "" without one.
 * Vendor costs never count towards it.
 */
export function planMinimumText(overview) {
  const minimum = number(overview?.plan_minimum_usd);
  if (minimum <= 0) return "";
  const credits = number(overview.credits_applied) > 0;
  const eligible = number(
    overview.net_eligible_usage_usd ?? overview.eligible_usage_usd,
  );
  const after = credits ? " after credits" : "";
  if (eligible >= minimum) {
    return `Covers your ${fMoney(minimum)} plan minimum${after}, with ${fMoney(eligible - minimum)} above it`;
  }
  return `${fMoney(eligible)} of your ${fMoney(minimum)} plan minimum used${after}`;
}

/** Whether the server sent the figures that the lines are made of. */
export const hasStatementTotals = (overview) =>
  overview?.is_pricing_v2 === true &&
  typeof overview.eligible_usage_usd === "number";

/**
 * The credits as they were taken off. The server rounds each figure by itself,
 * so the last credit line takes the cent that would keep the lines from adding
 * up to the total.
 */
export function appliedCredits(overview) {
  const scoped = number(overview.scoped_credits_applied_usd);
  const balance = number(overview.wallet_credits_applied_usd);
  const credits = number(overview.credits_applied);
  if (
    credits <= 0 ||
    overview.net_eligible_usage_usd == null ||
    overview.net_passthrough_usage_usd == null
  ) {
    return { scoped, balance, credits };
  }
  const cents = (value) => Math.round(number(value) * 100);
  const taken =
    cents(overview.eligible_usage_usd) +
    cents(overview.passthrough_usage_usd) -
    cents(overview.net_eligible_usage_usd) -
    cents(overview.net_passthrough_usage_usd);
  if (balance > 0) {
    return { scoped, balance: (taken - cents(scoped)) / 100, credits };
  }
  if (scoped > 0) return { scoped: taken / 100, balance, credits };
  return { scoped, balance, credits: taken / 100 };
}
