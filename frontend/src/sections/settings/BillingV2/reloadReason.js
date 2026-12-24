// Why automatic reload is off or adds nothing, in words. The codes come from
// the server and are never shown.

// Reload is off. Any other code is the card issuer's own refusal.
const TURNED_OFF = {
  payment_method_removed: {
    why: "the card it charged was removed",
    next: "Turn it on again to use your default card.",
    nextWithoutCard: "Add a card, then turn it on again.",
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
const REFUSED = /^stripe_refused_/;
const UNFINISHED = /^(settings_changed|stale_claim_cleared|payment_intent_)/;

function turnedOff(reason) {
  if (TURNED_OFF[reason]) return TURNED_OFF[reason];
  if (REFUSED.test(reason)) return TURNED_OFF.refused;
  return TURNED_OFF[UNFINISHED.test(reason) ? "unfinished" : "declined"];
}

// Reload is on, but nothing is charged until somebody saves it again.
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
  },
  reload_unsettled: {
    why: "an earlier reload has no result yet",
    next: "Contact support.",
  },
  receivable_open: {
    why: "a refunded or disputed payment is still open",
    next: "Contact support.",
  },
  blocked: {
    why: "your card cannot be charged right now",
    next: "Add credits yourself or contact support.",
  },
  agreement: { why: "it needs your agreement again", next: AGREE_AGAIN },
};
ON_BUT_IDLE.dispute_open = ON_BUT_IDLE.receivable_open;

/**
 * One notice for a reload that is off or adds nothing, or "" without a reason.
 * `canTurnOn` is false where the person cannot act on the second sentence,
 * `hasCard` where there is no card left to turn it on with.
 */
export function reloadReasonText(
  reason,
  { enabled, canTurnOn, hasCard = true },
) {
  if (!reason) return "";
  if (enabled) {
    const words =
      ON_BUT_IDLE[reason] ??
      ON_BUT_IDLE[
        /consent|payment_method/.test(reason) ? "agreement" : "blocked"
      ];
    const text = `Automatic reload is on but adds nothing because ${words.why}.`;
    return canTurnOn ? `${text} ${words.next}` : text;
  }
  const words = turnedOff(reason);
  const text = `Automatic reload was turned off because ${words.why}.`;
  if (!canTurnOn) return text;
  return `${text} ${(!hasCard && words.nextWithoutCard) || words.next}`;
}
