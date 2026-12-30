// How the billing pages write units, prices and billed quantities. The price
// catalog names its units in snake_case ("vcpu_hour"); no page may show those.

const UNIT_NAMES = {
  vcpu_hour: ["vCPU-hour", "vCPU-hours"],
  gib_hour: ["GiB-hour", "GiB-hours"],
  gpu_hour: ["GPU-hour", "GPU-hours"],
  cu_hour: ["CU-hour", "CU-hours"],
  gb_month: ["GB-month", "GB-months"],
  gb: ["GB", "GB"],
  mb: ["MB", "MB"],
  usd: ["USD", "USD"],
};

const UNIT_ALIASES = {
  vcpu_hr: "vcpu_hour",
  gib_hr: "gib_hour",
  memory_gib_hour: "gib_hour",
  gpu_hr: "gpu_hour",
  cu_hr: "cu_hour",
};

function unitKey(unit) {
  const key = String(unit ?? "")
    .trim()
    .toLowerCase()
    .replace(/[\s-]+/g, "_")
    .replace(/s$/, "");
  return UNIT_ALIASES[key] ?? key;
}

/** "vCPU-hours" for "vcpu_hour"; the singular for a count of one. */
export function billingUnit(unit, count = 2) {
  const key = unitKey(unit);
  if (!key) return "";
  const isOne = Math.abs(Number(count)) === 1;
  const names = UNIT_NAMES[key];
  if (names) return isOne ? names[0] : names[1];
  const words = key.replace(/_/g, " ");
  return isOne ? words : `${words}s`;
}

/** A meter counted in dollars: what it cost is what is billed, at no rate. */
export const isDollarUnit = (unit) => unitKey(unit) === "usd";

// Passed on at the vendor's price.
const AT_COST_METERS = new Set([
  "model_passthrough_usd",
  "paid_tool_upstream_usd",
]);

export const PASS_THROUGH_TEXT = "Billed at upstream cost (0% markup)";
const AS_USED_TEXT = "Billed in dollars, as used";

/**
 * What stands in place of a unit price for a meter counted in dollars, or "".
 * "$1 per USD" is how the catalog says it, and reads like a fee of $1.
 */
export function dollarMeterText(meter, unit) {
  if (AT_COST_METERS.has(meter)) return PASS_THROUGH_TEXT;
  return isDollarUnit(unit) ? AS_USED_TEXT : "";
}

export function formatCatalogUnitPrice(price) {
  const num = Number(price);
  if (!Number.isFinite(num)) return "$0.00";
  if (num === 0) return "$0.00";
  const abs = Math.abs(num);
  // Below $1, keep four significant digits so sub-cent and per-token rates
  // are exact: $0.048 stays $0.048 (not $0.05) and $0.0000004 stays
  // $0.0000004 (not $0.00).
  const places = Math.min(20, Math.ceil(-Math.log10(abs)) + 3);
  const fixed =
    abs >= 1 ? num.toFixed(2) : num.toFixed(places).replace(/0+$/, "");
  const parts = fixed.split(".");
  if (parts.length === 1) {
    return `$${parts[0]}.00`;
  }
  const decimals = parts[1].length < 2 ? parts[1].padEnd(2, "0") : parts[1];
  return `$${parts[0]}.${decimals}`;
}

const MILLION = 1_000_000;
// Below this, a price is read per million: $0.40 per 1M, not $0.0000004.
const PER_MILLION_BELOW = 0.0001;

/** "$0.048 per vCPU-hour", or "$0.40 per 1M requests" for a tiny price. */
export function unitPriceText(price, unit) {
  const num = Number(price);
  return num > 0 && num < PER_MILLION_BELOW
    ? `${formatCatalogUnitPrice(num * MILLION)} per 1M ${billingUnit(unit)}`
    : `${formatCatalogUnitPrice(num)} per ${billingUnit(unit, 1)}`;
}

/** A billed quantity with its unit; dollars are written as dollars. */
export function billedQuantityText(quantity, unit) {
  const num = Number(quantity);
  if (!Number.isFinite(num) || num === 0) return "";
  if (isDollarUnit(unit)) {
    return num.toLocaleString("en-US", { style: "currency", currency: "USD" });
  }
  const isTiny = Math.abs(num) < PER_MILLION_BELOW;
  const text = isTiny
    ? String(Number(num.toPrecision(2)))
    : num.toLocaleString("en-US", { maximumFractionDigits: 4 });
  // A plan or an add-on is an "item", which says nothing beside its name.
  const name = unitKey(unit) === "item" ? "" : billingUnit(unit, num);
  return name ? `${text} ${name}` : text;
}
