import { formatResetCountdown } from "../utils/resetWindow";

// A limit reset is a credit that a provider gave the account and a person
// spends. It is not a usage window, which resets by itself.

export const CLAUDE_USAGE_URL = "https://claude.ai/settings/usage";

const shortDate = (iso) => {
  const ms = Date.parse(iso || "");
  return Number.isFinite(ms)
    ? new Date(ms).toLocaleDateString(undefined, {
        day: "numeric",
        month: "short",
      })
    : "";
};

const isCount = (value) => Number.isInteger(value) && value >= 0;

export const resetsText = (count) =>
  `${count} ${count === 1 ? "reset" : "resets"}`;

/**
 * What to say about the limit resets of an account's quota, worded the same
 * wherever it is shown. null when the provider has none or the gateway does
 * not report them.
 *
 * `button` says whether resetting is offered: "on", "off" with the `reason`,
 * or null.
 */
export function limitResetFacts(limitReset) {
  if (!limitReset || typeof limitReset !== "object") return null;
  const count = limitReset.available_count;
  const unknown = {
    state: "unknown",
    text: "Resets not checked",
    button: "off",
    reason: "Refresh this account to check its resets.",
  };
  switch (limitReset.state) {
    case "available": {
      if (!isCount(count) || count === 0) return unknown;
      const expires = shortDate(limitReset.next_expires_at);
      const refused = limitReset.can_reset === false;
      return {
        state: "available",
        text: expires
          ? `${resetsText(count)} · first expires ${expires}`
          : resetsText(count),
        button: refused ? "off" : "on",
        reason: refused ? "This account cannot be reset right now." : "",
      };
    }
    case "not_needed":
      if (!isCount(count)) return unknown;
      return {
        state: "not_needed",
        text: `${resetsText(count)} · nothing to reset now`,
        button: "off",
        reason: "None of this account's limits have been used.",
      };
    case "none":
      return { state: "none", text: "No resets available", button: null };
    case "cooldown": {
      const next = shortDate(limitReset.next_available_at);
      return {
        state: "cooldown",
        text: next ? `Next reset available ${next}` : "No reset available yet",
        button: "off",
        reason: "The provider allows the next reset later.",
      };
    }
    case "external":
      return {
        state: "external",
        text: "Manage resets in Claude",
        href: CLAUDE_USAGE_URL,
        reason:
          "Claude shows and uses limit resets only in its own apps. Refresh this account after you use one.",
        button: null,
      };
    case "unknown":
      return unknown;
    default:
      return null;
  }
}

/** "5h window: 92% used, resets by itself in 1h 10m" */
export function windowResetText({ label, usedPct, resetsAt }) {
  const countdown = formatResetCountdown(resetsAt);
  const used = `${label} window: ${usedPct}% used`;
  if (!countdown) return used;
  return `${used}, ${
    countdown === "Resetting now"
      ? "resetting now"
      : countdown.replace("Resets in", "resets by itself in")
  }`;
}

const OUTCOMES = {
  already_redeemed: {
    severity: "success",
    message: "This reset already went through. Nothing more was used.",
  },
  nothing_to_reset: {
    severity: "info",
    message: "Nothing to reset right now. No reset was used.",
  },
  no_credit: {
    severity: "info",
    message: "No resets are available. Nothing was used.",
  },
  unconfirmed: {
    severity: "warning",
    message:
      "We could not confirm the reset. Check again; this will not use a second one.",
  },
  reset_in_progress: {
    severity: "info",
    message: "Somebody is already resetting this account.",
  },
};

const FINAL_OUTCOMES = new Set([
  "reset",
  "already_redeemed",
  "nothing_to_reset",
  "no_credit",
  "refused",
  "reauth_required",
]);

/** Whether an attempt is over. Any other answer has to be asked for again. */
export const isFinalOutcome = (outcome) => FINAL_OUTCOMES.has(outcome);

/** What to tell the person about the outcome of a reset. `wasOpen`: an earlier
 * request of the same attempt was not answered, so it may have used a reset. */
export function resetOutcome(result, { wasOpen = false } = {}) {
  const outcome = result?.outcome;
  if (outcome === "reset") {
    const left = result.available_count;
    let rest = "";
    if (left === 0) rest = " No resets left.";
    else if (isCount(left)) rest = ` ${resetsText(left)} left.`;
    return { severity: "success", message: `Limit reset.${rest}` };
  }
  if (outcome === "refused" || outcome === "reauth_required") {
    const why =
      outcome === "refused"
        ? result.reason || "The provider refused the reset."
        : "This account has to be reconnected before it can be reset.";
    return {
      severity: "error",
      message: wasOpen ? why : `${why} No reset was used.`,
    };
  }
  return OUTCOMES[outcome] || OUTCOMES.unconfirmed;
}

// One attempt per account and tab. It is kept until its result is final, so
// that a reload asks about the same attempt and does not spend a second reset.
const attemptKey = (accountId) => `gateway:limit-reset:${accountId}`;

/** The unfinished attempt ({ id, sent }) of an account, or null. */
export function readResetAttempt(accountId) {
  try {
    const saved = JSON.parse(
      window.sessionStorage.getItem(attemptKey(accountId)),
    );
    return saved && typeof saved.id === "string" && saved.id
      ? { id: saved.id, sent: saved.sent === true }
      : null;
  } catch {
    return null;
  }
}

/** Whether the attempt was saved: without that, a reload would lose it. */
export function saveResetAttempt(accountId, attempt) {
  try {
    window.sessionStorage.setItem(
      attemptKey(accountId),
      JSON.stringify(attempt),
    );
    return true;
  } catch {
    return false;
  }
}

export function clearResetAttempt(accountId) {
  try {
    window.sessionStorage.removeItem(attemptKey(accountId));
  } catch {
    // Nothing was saved either.
  }
}
