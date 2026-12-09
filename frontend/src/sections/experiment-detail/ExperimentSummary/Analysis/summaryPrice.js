/**
 * A price for reading: two significant digits below $1 (`$0.00042`), cents
 * from $1 up (`$3.20`). The stored value is exact; a screen is not.
 * `—` without a number.
 */
export function fmtPrice(usd) {
  const n = typeof usd === "string" && usd.trim() !== "" ? Number(usd) : usd;
  if (typeof n !== "number" || !Number.isFinite(n)) return "—";
  const sign = n < 0 ? "-" : "";
  const a = Math.abs(n);
  if (a === 0) return "$0.00";
  if (a >= 1) return `${sign}$${a.toFixed(2)}`;
  const two = Number(a.toPrecision(2));
  return `${sign}$${two.toFixed(1 - Math.floor(Math.log10(two)))}`;
}
