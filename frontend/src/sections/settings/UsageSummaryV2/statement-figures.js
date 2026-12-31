import { formatUtcDate, formatUtcMonth } from "../BillingV2/contractDates";
import { fMoney } from "./usage-pricing";

export const number = (value) => {
  const parsed = Number(value ?? 0);
  return Number.isFinite(parsed) ? parsed : 0;
};

const cents = (value) => Math.round(number(value) * 100);

/**
 * Whose commitment `plan_minimum_usd` is. A plan that began after the 1st buys
 * only a share of its full month: `during` says for when ("for this part of
 * December"), and `fullMonth` is the whole amount, or 0 where it is not known.
 */
export function commitmentPeriod(overview) {
  if (overview?.plan_minimum_prorated !== true) return null;
  const month = formatUtcMonth(overview.period) ?? "the month";
  const share = number(overview.plan_minimum_usd);
  const full = number(
    overview.plan_minimum_list_usd ?? overview.plan_fee_monthly_equivalent_usd,
  );
  return {
    during: `for this part of ${month}`,
    fullMonth: cents(full) > cents(share) ? full : 0,
  };
}

/** "$12.04 commitment for this part of December" or "$150.00 monthly commitment". */
export function commitmentName(overview) {
  const amount = fMoney(overview?.plan_minimum_usd);
  const part = commitmentPeriod(overview);
  return part
    ? `${amount} commitment ${part.during}`
    : `${amount} monthly commitment`;
}

/**
 * How far the usage has come against the monthly commitment of the plan, or ""
 * without one. Model and tool costs never count towards it.
 */
export function commitmentText(overview) {
  const commitment = number(overview?.plan_minimum_usd);
  if (commitment <= 0) return "";
  const eligible = number(
    overview.net_eligible_usage_usd ?? overview.eligible_usage_usd,
  );
  const part = commitmentPeriod(overview);
  const fullMonth = part?.fullMonth
    ? ` (a full month includes ${fMoney(part.fullMonth)})`
    : "";
  const plan = `Your plan includes ${fMoney(commitment)} of platform usage ${part?.during ?? "a month"}${fullMonth}`;
  return eligible >= commitment
    ? `${plan}, all of it used. ${fMoney(eligible - commitment)} is on top.`
    : `${plan}. ${fMoney(eligible)} used so far.`;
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

/**
 * The plan, add-on and contract parts of `platform_fee`, each named once.
 * `platform_fee` is their sum, so it is never shown beside one of them.
 */
export function feeParts(overview) {
  const contract = number(
    overview?.custom_contract?.price_in_total_usd ?? overview?.contract_fee_usd,
  );
  const addons = number(overview?.addon_fees_usd ?? overview?.addon_fee_usd);
  const withoutContract = number(overview?.platform_fee) - contract;
  // Some older replies leave the add-ons out of `platform_fee`.
  const holdsAddons = cents(withoutContract) >= cents(addons);
  const plan = holdsAddons ? withoutContract - addons : withoutContract;
  return {
    plan: Math.max(0, cents(plan)) / 100,
    addons,
    contract,
    total: (Math.max(0, cents(plan)) + cents(addons) + cents(contract)) / 100,
  };
}

/** The add-ons by name, with their prices where these make up what is charged. */
export function addonNames(overview) {
  const addons = Array.isArray(overview?.addons) ? overview.addons : [];
  const listed = addons.reduce((sum, one) => sum + cents(one.monthly_usd), 0);
  const isListPrice = listed === cents(feeParts(overview).addons);
  const names = addons.map((one) => {
    const name = one.display_name || one.key;
    return isListPrice ? `${name} (${fMoney(one.monthly_usd)})` : name;
  });
  const isPartMonth =
    names.length > 0 && !isListPrice && overview.addon_fees_prorated === true;
  return `${names.join(" · ")}${isPartMonth ? ", for part of the month" : ""}`;
}

const isYearly = (overview) =>
  String(overview?.billing_interval ?? "").toLowerCase() === "annual" &&
  number(overview?.plan_minimum_usd) > 0;

/**
 * Whether the yearly fee counts as charged. An older server leaves the field
 * out, and then it does. `null` is an answer: nobody can say, as for a
 * subscription whose payment is late.
 */
export const isYearlyFeePaid = (overview) =>
  overview?.yearly_fee_paid === undefined || overview.yearly_fee_paid === true;

/**
 * Whether the yearly fee was charged, in words, or "" where that is not known
 * and on a plan without one.
 * A yearly plan bought within a month pays its first full year on the 1st.
 */
export function yearlyFeeText(overview) {
  if (!isYearly(overview)) return "";
  if (isYearlyFeePaid(overview)) return "Your yearly plan is already paid";
  if (overview.yearly_fee_paid !== false) return "";
  const payment = overview.first_yearly_payment;
  const day = formatUtcDate(payment?.date);
  return day && number(payment.amount_usd) > 0
    ? `Your first yearly payment of ${fMoney(payment.amount_usd)} is due ${day}`
    : "";
}

/**
 * What of the total is already paid with the year. A yearly plan is paid in
 * advance, so its monthly commitment is not due again. A server that names the
 * prepaid part has left it out of the total. For one that does not, the figures
 * tell: with and without the commitment, the totals are one commitment apart.
 */
function paidWithTheYear(overview) {
  if (!isYearly(overview) || !hasStatementTotals(overview)) return 0;
  if (typeof overview.prepaid_minimum_usd === "number") return 0;
  const commitment = cents(overview.plan_minimum_usd);
  const eligible = cents(
    overview.net_eligible_usage_usd ?? overview.eligible_usage_usd,
  );
  const { addons, contract } = feeParts(overview);
  const other =
    cents(
      overview.net_passthrough_usage_usd ?? overview.passthrough_usage_usd,
    ) +
    cents(addons) +
    cents(contract) +
    cents(overview.usage_at_older_prices_usd);
  const counted = Math.max(commitment, eligible) + other;
  const leftOut = Math.max(0, eligible - commitment) + other;
  const total = cents(overview.total_with_platform ?? overview.total);
  return Math.abs(total - counted) < Math.abs(total - leftOut)
    ? commitment / 100
    : 0;
}

/**
 * What the period comes to for the customer, to the cent: the total and the
 * projection (`null` where the server sent none), and the usage that a yearly
 * plan has paid for.
 */
export function periodDue(overview) {
  const paid = paidWithTheYear(overview);
  const due = (value) =>
    value == null || !Number.isFinite(Number(value))
      ? null
      : Math.max(0, cents(value) - cents(paid)) / 100;
  const eligible = number(
    overview?.net_eligible_usage_usd ?? overview?.eligible_usage_usd,
  );
  return {
    total: due(overview?.total_with_platform ?? overview?.total),
    projected: due(overview?.projected_total_usd),
    // Over several months only the server can tell: each has its own limit.
    coveredByYear:
      isYearly(overview) && hasStatementTotals(overview)
        ? number(
            overview.prepaid_minimum_covered_usd ??
              Math.min(eligible, number(overview.plan_minimum_usd)),
          )
        : 0,
    isYearly: isYearly(overview),
  };
}

/**
 * The lines that lead to the total, in order. They always add up to it: what a
 * reply does not explain is a line of its own and never left out. Over several
 * months the figures are sums, so nothing is said of what one month costs.
 */
export function statementLines(overview, { oneMonth = true } = {}) {
  const { scoped, balance, credits } = appliedCredits(overview);
  const fees = feeParts(overview);
  const due = periodDue(overview);
  const commitment = number(overview.plan_minimum_usd);
  const part = commitmentPeriod(overview);
  const isFeePaid = isYearlyFeePaid(overview);
  const covered = `${fMoney(commitment)} of platform usage ${part?.during ?? "each month"}`;
  const coveredByMonth = isFeePaid
    ? `Already paid: ${covered}`
    : `Your plan includes ${covered}`;
  const coveredByRange = isFeePaid ? "Already paid with the year" : undefined;
  const lines = [
    {
      key: "eligible",
      label: "Platform usage",
      note: oneMonth ? commitmentText(overview) : undefined,
      value: number(overview.eligible_usage_usd),
      always: true,
    },
    {
      key: "passthrough",
      label: "Model and tool costs",
      note:
        commitment > 0
          ? "Billed at upstream cost (0% markup), on top of your monthly commitment"
          : "Billed at upstream cost (0% markup)",
      value: number(overview.passthrough_usage_usd),
    },
    {
      key: "older",
      label: "Usage at your earlier prices",
      value: number(overview.usage_at_older_prices_usd),
    },
    {
      key: "monthly-credits",
      label: "Plan and contract credits",
      value: -scoped,
    },
    {
      key: "balance-credits",
      label: "Paid from credit balance",
      note: oneMonth
        ? "Taken from your balance when the month closes"
        : undefined,
      value: -balance,
    },
    {
      key: "credits",
      label: "Credits applied",
      value: scoped <= 0 && balance <= 0 ? -credits : 0,
    },
    {
      key: "commitment",
      label: "Rest of your monthly commitment",
      note: oneMonth
        ? `Your plan costs at least ${fMoney(commitment)} ${part?.during ?? "a month"}, and platform usage counts towards it`
        : "What the platform usage of each month left of your plan's price",
      value: due.isYearly ? 0 : fees.plan,
    },
    {
      key: "covered",
      label: "Covered by your yearly plan",
      note: oneMonth ? coveredByMonth : coveredByRange,
      value: -due.coveredByYear,
    },
    {
      key: "addons",
      label: "Add-ons",
      note: oneMonth ? addonNames(overview) : undefined,
      value: fees.addons,
    },
    { key: "contract", label: "Contract price", value: fees.contract },
  ];
  if (due.total !== null) {
    const sum = lines.reduce((all, line) => all + cents(line.value), 0);
    const rest = cents(due.total) - sum;
    // A cent is the server's own rounding.
    if (Math.abs(rest) > 1) {
      lines.push({
        key: "other",
        label: "Other charges and adjustments",
        value: rest / 100,
      });
    }
  }
  return lines.filter((line) => line.always || cents(line.value) !== 0);
}
