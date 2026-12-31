// Insights, Topics, Ask, and Why billing counts in server credits of $0.01:
// prices per 1,000, run estimates, actual spend and project caps (`credit_cap`)
// all come and go in them. Pricing V2 calls $1 a credit (and bills in USD), so
// a bare "credits" beside a cent count reads as 100 times what it is. People
// are shown US dollars, and only the requests keep the server's unit.

import { formatCatalogUnitPrice } from "src/sections/settings/billingUnits";

const CREDITS_PER_USD = 100;
// Plain non-negative decimal dollars only (rejects whitespace, hex, scientific).
const DECIMAL_INPUT = /^(?:\d+(?:\.\d+)?|\.\d+)$/;
// A fraction of a cent is kept, the noise of dividing by 100 is not.
const DIGITS = 6;
const tidy = (n) => Number(n.toFixed(DIGITS));

/** What so many of the server's credits cost: "$14.74", "<$0.01"; "–" while
 * it is not known. Negative inputs clamp to "$0.00". */
export function creditsAsUsd(credits) {
  if (!Number.isFinite(credits)) return "–";
  const safe = Math.max(0, credits);
  if (safe > 0 && safe < 1) return "<$0.01";
  const whole = Math.trunc(safe);
  const cents = whole + (safe - whole >= 0.5 ? 1 : 0);
  return (cents / CREDITS_PER_USD).toLocaleString("en-US", {
    style: "currency",
    currency: "USD",
  });
}

/** Prose estimate in USD: "about $0.60", "under $0.01", "about $0.00". */
export function creditsAsUsdWords(credits) {
  const text = creditsAsUsd(Math.max(0, Number(credits) || 0));
  return text.startsWith("<") ? `under ${text.slice(1)}` : `about ${text}`;
}

/** Per-unit price from server credits ($0.01 each): keeps sub-cent precision
 * ("$0.001" for 0.1 credits) using billing's catalog unit-price formatter. */
export function creditsAsUnitUsd(credits) {
  if (!Number.isFinite(credits)) return "–";
  return formatCatalogUnitPrice(tidy(Math.max(0, credits) / CREDITS_PER_USD));
}

/** An estimate, "~$0.13": a started cent counts as one. Negative inputs clamp
 * to "~$0.00". */
export const estimateAsUsd = (credits) =>
  Number.isFinite(credits)
    ? `~${creditsAsUsd(Math.ceil(tidy(Math.max(0, credits))))}`
    : "–";

/** The server's limit as the dollars somebody types; "" where there is none. */
export const capToUsdInput = (cap) =>
  cap == null ? "" : String(tidy(Number(cap) / CREDITS_PER_USD));

/** Whether what somebody typed can be a limit: nothing, for no limit, or a
 * plain non-negative decimal amount that is still a number in the server's unit. */
export const isUsdInput = (text) => {
  if (text === "") return true;
  if (typeof text !== "string" || !DECIMAL_INPUT.test(text)) return false;
  const n = Number(text);
  return n >= 0 && Number.isFinite(n * CREDITS_PER_USD);
};

/** The dollars somebody typed as the server's limit; null for no limit.
 * Throws for what is no amount: sent as JSON, Infinity and NaN are null too,
 * and would take the limit away. */
export function usdInputToCap(text) {
  if (!isUsdInput(text))
    throw new RangeError("The monthly limit is not a valid amount.");
  return text === "" ? null : tidy(Number(text) * CREDITS_PER_USD);
}
