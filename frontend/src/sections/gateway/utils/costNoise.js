// Costs summed or multiplied as binary floats arrive with noise digits
// ($0.12000000000000001). A cost is shown to the precision a float can
// honestly carry, so the noise never reaches a screen. Exact decimal strings
// with few digits pass through unchanged.

const SIGNIFICANT_DIGITS = 12;

export function cleanCost(value) {
  if (value == null || value === "") return value;
  const n = Number(value);
  if (!Number.isFinite(n)) return value;
  if (n === 0) return "0";
  const rounded = Number(n.toPrecision(SIGNIFICANT_DIGITS));
  const abs = Math.abs(rounded);
  if (abs < 1e-6) {
    return rounded.toFixed(SIGNIFICANT_DIGITS).replace(/\.?0+$/, "");
  }
  return String(rounded);
}
