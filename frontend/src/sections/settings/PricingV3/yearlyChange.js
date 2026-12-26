/**
 * A contract and the free Startup Plan come with the same plan and period as a
 * paid one, but there is no subscription whose payment could be changed: the
 * "change" would be a first purchase. The server's reply does not name the
 * subscription, so only a plan minimum above zero without a contract counts.
 */
function paysForThePlan({
  custom_contract: contract,
  plan_minimum_usd: minimum,
}) {
  return !contract?.active && Number(minimum) > 0;
}

/** Whether the organization pays a plan of its own by the year now. */
export function isPaidByTheYear(data) {
  return (
    Boolean(data) &&
    !data.plan_unavailable &&
    data.billing_interval === "annual" &&
    paysForThePlan(data)
  );
}

/**
 * What the card of the current plan offers about yearly payment, or says when
 * the shown prices are not the ones the customer pays.
 * @returns {{ canChange: boolean, note: string } | null} null when the card
 *   has nothing to add.
 */
export function yearlyChangeOffer({ data, hasYearlyPrice, isAnnual }) {
  // While the plan itself is not sure, its payment period is only a guess.
  if (!hasYearlyPrice || !data || data.plan_unavailable) return null;
  if (!paysForThePlan(data)) return null;
  if (data.billing_interval === "annual") {
    return isAnnual
      ? null
      : { canChange: false, note: "You pay for this plan by the year." };
  }
  if (!isAnnual || data.billing_interval !== "monthly") return null;
  // The server would also take back the cancellation, without a word.
  if (data.pending_cancel) {
    return {
      canChange: false,
      note: "This plan is set to end, so it cannot be changed to yearly payment.",
    };
  }
  return { canChange: true, note: "You pay for this plan by the month now." };
}

const DAY = /^\d{4}-\d{2}-\d{2}$/;

/**
 * The day the whole yearly price is charged for the first time. The payment
 * provider keeps the monthly period that is running, so this is not the day of
 * the change.
 * @returns {string | null} null when the server names no day after today; an
 *   older server names today.
 */
export function firstYearlyPayment(preview) {
  const { next_charge_date: day, service_period_start: today } = preview ?? {};
  if (!DAY.test(day) || !DAY.test(today) || day <= today) return null;
  const date = new Date(day);
  if (Number.isNaN(date.getTime())) return null;
  return date.toLocaleDateString("en-US", {
    timeZone: "UTC",
    dateStyle: "long",
  });
}
