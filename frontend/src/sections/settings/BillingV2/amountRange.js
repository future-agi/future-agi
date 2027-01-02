// The smallest and largest amount a credit form may send. A limit that a reply
// does not name is left out, and then only the server checks it.

import { fMoney } from "../UsageSummaryV2/usage-pricing";

const limit = (value) => (Number(value) > 0 ? Number(value) : null);

/** "At least $25.00, at most $10,000.00.", or "" where neither is known. */
export function rangeText({ min, max }) {
  const parts = [
    limit(min) && `at least ${fMoney(min)}`,
    limit(max) && `at most ${fMoney(max)}`,
  ].filter(Boolean);
  const text = parts.join(", ");
  return text && `${text.charAt(0).toUpperCase()}${text.slice(1)}.`;
}

/**
 * Why a typed amount cannot be sent, or "". `subject` starts the sentence:
 * "The reload amount must be" gives "The reload amount must be at least $25.00."
 * `partCents`: a balance is kept in parts of a cent, a charge is not.
 */
export function rangeError(typed, { min, max, partCents = false }, subject) {
  const amount = String(typed ?? "").trim() === "" ? NaN : Number(typed);
  if (!Number.isFinite(amount) || amount < (limit(min) ?? 0)) {
    return `${subject} at least ${fMoney(min)}.`;
  }
  if (limit(max) && amount > limit(max)) {
    return `${subject} at most ${fMoney(max)}.`;
  }
  // 25.999 is neither of the charges next to it.
  if (!partCents && Math.abs(amount * 100 - Math.round(amount * 100)) > 1e-6) {
    return `${subject} in whole cents, such as 25.50.`;
  }
  return "";
}
