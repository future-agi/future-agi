// Why automatic reload is off or adds nothing, in words. The codes come from
// the server and are never shown.

// Reload is off.
const TURNED_OFF = {
  payment_method_removed: {
    why: "the card it charged was removed",
    next: "Turn it on again to use your default card.",
    nextWithoutCard: "Choose a default card or add one, then turn it on again.",
  },
  authentication_required: {
    why: "your bank asked to confirm the last automatic charge",
    next: "Add credits yourself or use another card, then turn it on again.",
  },
  unfinished: {
    why: "the last reload did not finish",
    next: "Turn it on again to resume.",
  },
  refused: {
    why: "the last automatic charge did not go through",
    next: "Check your payment method, then turn it on again.",
  },
  declined: {
    why: "your card was declined",
    next: "Update your payment method, then turn it on again.",
  },
};
// The same two answers when they are learned after the charge was sent.
TURNED_OFF.payment_intent_requires_action = TURNED_OFF.authentication_required;
TURNED_OFF.payment_intent_requires_payment_method = TURNED_OFF.refused;
const UNFINISHED = /^(settings_changed|stale_claim_cleared|payment_intent_)/;
// The card issuer's own refusal, such as card_declined or incorrect_cvc.
const DECLINED = /card|cvc|funds|declin/;

function turnedOff(reason) {
  if (TURNED_OFF[reason]) return TURNED_OFF[reason];
  if (UNFINISHED.test(reason)) return TURNED_OFF.unfinished;
  return TURNED_OFF[DECLINED.test(reason) ? "declined" : "refused"];
}

// Reload is on, but nothing is charged until somebody saves it again or, with
// `heldUp`, until something else is settled: a save alone changes nothing then.
// With `agreed` nothing is missing from the agreement either.
const AGREE_AGAIN = "Accept the authorization below and save.";
const ON_BUT_IDLE = {
  consent_actor_not_admin: {
    why: "the person who agreed to it is no longer an owner or admin",
    next: AGREE_AGAIN,
  },
  daily_caps_required: { why: "it has no daily limit yet", next: AGREE_AGAIN },
  amount_not_priced: {
    why: "the reload amount is no longer offered",
    next: "Choose another amount and save.",
  },
  daily_amount_cap_below_reload: {
    why: "its daily limit is lower than one reload",
    next: "Choose a smaller amount and save.",
  },
  marketplace_billed: {
    why: "your organization is billed through a cloud marketplace",
    next: "You can turn it off.",
    heldUp: true,
  },
  reload_unsettled: {
    why: "an earlier reload has no result yet",
    next: "Contact support.",
    heldUp: true,
  },
  receivable_open: {
    why: "a refunded or disputed payment is still open",
    next: "Contact support.",
    heldUp: true,
  },
  // The same card gets the same answer for a day, whoever saves meanwhile.
  card_declined: {
    why: "your card was declined",
    next: "Choose another default card, then accept the authorization below and save.",
    heldUp: true,
  },
  daily_limit_reached: {
    why: "the limit for today is used. It goes on after midnight UTC",
    next: "If you need credits before, add them yourself.",
    heldUp: true,
    agreed: true,
    again: "Once the limit for a day allows it",
  },
  no_billing_customer: {
    why: "your billing account could not be found",
    next: "Contact support.",
    heldUp: true,
  },
  // Also for a reason that this page does not know yet: it blames nothing.
  blocked: {
    why: "something holds it up right now",
    next: "Add credits yourself or contact support.",
    heldUp: true,
  },
  agreement: { why: "it needs your agreement again", next: AGREE_AGAIN },
};
ON_BUT_IDLE.dispute_open = ON_BUT_IDLE.receivable_open;

const whyIdle = (reason) =>
  ON_BUT_IDLE[reason] ??
  ON_BUT_IDLE[/consent|payment_method/.test(reason) ? "agreement" : "blocked"];

/** Whether a reload that is on adds nothing for a `reason` no save ends. */
export const reloadHeldUp = (reason) =>
  Boolean(reason && whyIdle(reason).heldUp);

/** From when on a reload that is on charges what is saved now, in words. */
export const reloadChargesFrom = (reason) =>
  reloadHeldUp(reason)
    ? (whyIdle(reason).again ?? "Once reloads can run again")
    : "After you save";

/** Whether the saved agreement stands: without a `reason`, or beside this one. */
export const agreementStands = (reason) =>
  Boolean(!reason || whyIdle(reason).agreed);

/**
 * One notice for a reload that is off or adds nothing, or "" without a reason.
 * `canTurnOn` is false where the person cannot act on the second sentence,
 * `hasCard` where no default card is left to turn it on with.
 */
export function reloadReasonText(
  reason,
  { enabled, canTurnOn, hasCard = true },
) {
  if (!reason) return "";
  if (enabled) {
    const words = whyIdle(reason);
    const text = `Automatic reload is on but adds nothing because ${words.why}.`;
    if (!canTurnOn) return text;
    const first =
      hasCard || words.heldUp ? "" : " Choose a default card or add one first.";
    return `${text}${first} ${words.next}`;
  }
  const words = turnedOff(reason);
  const text = `Automatic reload was turned off because ${words.why}.`;
  if (!canTurnOn) return text;
  return `${text} ${(!hasCard && words.nextWithoutCard) || words.next}`;
}
