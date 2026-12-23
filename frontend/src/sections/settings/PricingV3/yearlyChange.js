/**
 * What the card of the current plan offers about yearly payment, or says when
 * the shown prices are not the ones the customer pays.
 * @returns {{ canChange: boolean, note: string } | null} null when the card
 *   has nothing to add.
 */
export function yearlyChangeOffer({ data, hasYearlyPrice, isAnnual }) {
  // While the plan itself is not sure, its payment period is only a guess.
  if (!hasYearlyPrice || !data || data.plan_unavailable) return null;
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
