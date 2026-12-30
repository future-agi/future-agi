// The auto-reload authorization a person agrees to before any save with
// auto-reload on (managed-credits/settings/). The terms and their version are
// an exact copy of futureagi/agentcc/auto_reload_terms.py, which the generated
// settings contract also publishes (consent_version's description); a terms
// change bumps the version there, regenerates the contract and updates this
// module together (__tests__/autoReloadConsent.test.jsx fails otherwise).
//
// The server refuses every enabled save without the current version, so the
// form sends it only after the person agrees, again on every enabled save; a
// save that turns auto-reload off never carries it. Nothing here supplies
// consent on anyone's behalf.

export const AUTO_RELOAD_CONSENT_VERSION = "auto-reload-v1";

export const AUTO_RELOAD_CONSENT_TERMS =
  "I authorize Future AGI to charge my saved payment method for the selected " +
  "auto-reload amount whenever my credit balance is at or below the selected " +
  "threshold, subject to configured limits. These charges may occur without " +
  "me being present. I can stop future auto-reloads by disabling auto-reload " +
  "in my credit settings; a payment already initiated may still complete.";

export const CONSENT_TITLE = "Auto-reload authorization";
export const CONSENT_VERSION_LABEL = `Terms version ${AUTO_RELOAD_CONSENT_VERSION}`;
export const CONSENT_CHECKBOX_LABEL =
  "I agree to the auto-reload authorization above";
export const CONSENT_INCOMPLETE_TEXT =
  "Set the reload threshold and amount to see the charge you authorize.";
export const CARD_READING_TEXT = "Reading your saved card…";
export const CARD_MISSING_TEXT =
  "On the Billing page, add a card or make a saved one the default before you turn on auto-reload.";
export const CARD_UNREADABLE_TEXT =
  "Your saved card could not be read, so auto-reload cannot be agreed to right now. Reload this page to try again.";
export const CONSENT_EVERY_SAVE_NOTE =
  "Each save with auto-reload on records your agreement to these terms again.";
export const CONSENT_NOT_ACKNOWLEDGED_ERROR =
  "Agree to the auto-reload authorization before saving with auto-reload on.";
export const CONSENT_OUTDATED_SUFFIX =
  "Reload this page to see the current terms.";
export const USD_NOT_A_NUMBER_ERROR = "Enter amounts in USD as numbers.";
export const SETTINGS_NOT_SAVED_ERROR =
  "The settings were not saved. Try again.";
export const BILLING_UNAVAILABLE_NOTE =
  "Credit purchase is unavailable. You can turn off auto-reload and save without agreeing again.";

// Said while the switch here is off and an earlier reload is still on.
export const EARLIER_RELOAD_TEXT =
  "An automatic reload that was set up earlier is still on. Saving this form ends it, even if you change only the alert. To keep automatic reload, turn it on here before you save.";
// The same save, when nobody could tell yet whether an earlier reload is on.
export const EARLIER_RELOAD_CHECKING_TEXT =
  "Checking whether an automatic reload that was set up earlier is on. Save again in a moment.";
export const EARLIER_RELOAD_UNREAD_TEXT =
  "It could not be checked whether an automatic reload that was set up earlier is on. If one is, saving this form ends it.";
export const EARLIER_RELOAD_STATUS = "Auto-reload on, set up earlier";

// This release runs no automatic reload. The server reports this reason for
// every organization, whatever it has stored, and refuses turning auto-reload
// on with the same code; the form then offers no terms and no agreement.
export const AUTO_RELOAD_UNAVAILABLE_REASON = "auto_reload_unavailable";
export const AUTO_RELOAD_UNAVAILABLE_TEXT =
  "Automatic reloads are not available in this release.";
export const AUTO_RELOAD_NOT_RUNNING_TEXT = `Auto-reload is on in your settings but is not running. ${AUTO_RELOAD_UNAVAILABLE_TEXT}`;
export const AUTO_RELOAD_TURN_OFF_TO_SAVE = `${AUTO_RELOAD_UNAVAILABLE_TEXT} Turn off auto-reload to save your other settings.`;

/** Whether the credit summary says no automatic reload runs in this build. */
export function autoReloadUnavailable(summary) {
  return (
    summary?.auto_reload?.disabled_reason === AUTO_RELOAD_UNAVAILABLE_REASON
  );
}

/** The server's refusals of an enabled save for want of a current agreement. */
export const CONSENT_REFUSAL_CODES = Object.freeze([
  "auto_reload_consent_required",
  "auto_reload_consent_outdated",
  "auto_reload_consent_actor_required",
]);

// Format the same canonical number sent in JSON, not the ledger's rounded
// display figure. Expand exponent notation and pad cents without rounding
// any significant digit, including for inputs the server may later refuse.
function consentUsd(value) {
  const number = usd(value);
  if (number === null) throw new RangeError("A USD amount must be set.");
  const [coefficient, exponent = "0"] = Math.abs(number).toString().split("e");
  const [integer, fraction = ""] = coefficient.split(".");
  const digits = integer + fraction;
  const point = integer.length + Number(exponent);
  const decimal =
    point <= 0
      ? `0.${"0".repeat(-point)}${digits}`
      : `${digits.padEnd(point, "0").slice(0, point)}.${digits.slice(point)}`;
  const [whole, part = ""] = decimal.split(".");
  return `${number < 0 ? "-" : ""}$${whole}.${part.padEnd(2, "0")}`;
}

/**
 * The charge the person authorizes, for the threshold, amount and card shown
 * (`card` as in nextCard; without it no agreement can be given).
 */
export function chosenChargeText(threshold, amount, card = null) {
  let where = "your saved payment method";
  if (card) {
    where = card.last4
      ? `your card ending in ${card.last4}`
      : "your default card";
  }
  return `Future AGI will charge ${consentUsd(amount)} to ${where} whenever your credit balance is at or below ${consentUsd(threshold)}.`;
}

/** Said when the save moves a running reload to another card, else "". */
export function movedCardText(reload, card) {
  const charged = reload?.enabled ? reload.reload_payment_method : null;
  if (!charged?.id || !card || charged.id === card.id) return "";
  const from = charged.last4 ? ` ending in ${charged.last4}` : "";
  const to = card.last4 ? ` ending in ${card.last4}` : "";
  return `Auto-reload now charges another card${from}. Saving moves it to your default card${to}.`;
}

// A form value as the contract's JSON number: empty is null; anything else
// must be a finite number (the form refuses other input before saving, so a
// throw here is a programming error, never a request).
function usd(value) {
  if (value === "" || value === null || value === undefined) return null;
  const number = Number(value);
  if (!Number.isFinite(number)) {
    throw new RangeError("A USD amount must be a finite number.");
  }
  return number;
}

// The low-balance email's fields. A level alone turns the email on, so only
// the two choices without a level ("default", "off") name on or off.
function lowBalanceFields(choice, levelUsd) {
  if (choice === "own") return { low_balance_threshold_usd: levelUsd };
  return {
    low_balance_threshold_usd: null,
    low_balance_alert_enabled: choice === "default",
  };
}

/**
 * The managed-credits/settings/ body. An enabled body is built only with the
 * current version the person agreed to and the card shown beside it; a disabled
 * body never carries either, whatever is passed. USD values are JSON numbers, as the contract types them.
 */
export function creditSettingsBody({
  lowBalanceChoice = "own",
  lowBalance,
  enabled,
  threshold,
  amount,
  consentVersion,
  paymentMethodId,
}) {
  const alert = lowBalanceFields(lowBalanceChoice, usd(lowBalance));
  if (enabled !== true) {
    return {
      ...alert,
      auto_reload: { enabled: false, threshold_usd: null, amount_usd: null },
    };
  }
  if (consentVersion !== AUTO_RELOAD_CONSENT_VERSION) {
    throw new Error("auto-reload consent not acknowledged");
  }
  if (!paymentMethodId) throw new Error("no card was shown to agree to");
  return {
    ...alert,
    auto_reload: {
      enabled: true,
      consent_version: AUTO_RELOAD_CONSENT_VERSION,
      payment_method_id: paymentMethodId,
      threshold_usd: usd(threshold),
      amount_usd: usd(amount),
    },
  };
}

/** A failed settings save, in the server's own words where it gave any. */
export function settingsErrorText(err) {
  const result = err?.result;
  const text =
    (result &&
      typeof result === "object" &&
      typeof result.message === "string" &&
      result.message) ||
    (typeof result === "string" && result) ||
    (typeof err?.message === "string" && err.message) ||
    SETTINGS_NOT_SAVED_ERROR;
  return err?.code === "auto_reload_consent_outdated"
    ? `${text} ${CONSENT_OUTDATED_SUFFIX}`
    : text;
}
