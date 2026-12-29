// Topics' billing counts in credits of $0.01: the price per 1,000, what was
// used and the project's limit (`credit_cap`) all come and go in them. Pricing
// calls $1 a credit, so a bare "credits" beside such a number reads as 100
// times what it is. People are shown US dollars, and only the requests keep
// the server's unit.

const CREDITS_PER_USD = 100;
// Plain non-negative decimal dollars only (rejects whitespace, hex, scientific).
const DECIMAL_INPUT = /^(?:\d+(?:\.\d+)?|\.\d+)$/;
// A fraction of a cent is kept, the noise of dividing by 100 is not.
const DIGITS = 6;
const tidy = (n) => Number(n.toFixed(DIGITS));

/** What so many of the server's credits cost: "$14.74", "<$0.01"; "–" while
 * it is not known. */
export function creditsAsUsd(credits) {
  if (!Number.isFinite(credits)) return "–";
  const usd = credits / CREDITS_PER_USD;
  if (usd > 0 && usd < 0.01) return "<$0.01";
  return usd.toLocaleString("en-US", { style: "currency", currency: "USD" });
}

/** An estimate, "~$0.13": a started cent counts as one. */
export const estimateAsUsd = (credits) =>
  `~${creditsAsUsd(Math.ceil(credits))}`;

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
