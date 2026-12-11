// Exact decimal-string money helpers for customer-facing billing surfaces.
// Avoids binary floating-point drift on sums and rounds customer-facing USD
// amounts half-up to 2 decimal places using exact decimal arithmetic.
const DECIMAL = /^([+-]?)(?:(\d+)(?:\.(\d*))?|\.(\d+))(?:e([+-]?\d+))?$/i;

function decimal(value) {
  if (typeof value !== "string" && typeof value !== "number") return null;
  if (typeof value === "number" && !Number.isFinite(value)) return null;
  const source = String(value).trim();
  const match = DECIMAL.exec(source);
  if (!match) return null;
  const whole = match[2] ?? "0";
  const fraction = match[3] ?? match[4] ?? "";
  const digits = whole + fraction;
  const negative = match[1] === "-" && /[1-9]/.test(digits);
  const exponent = Number(match[5] ?? 0);
  const point = whole.length + exponent;
  if (!Number.isSafeInteger(point) || Math.abs(point) > 10000) {
    return /[1-9]/.test(digits)
      ? { negative, scientific: source.replace(/^[+-]/, "") }
      : { negative: false, whole: "0", fraction: "" };
  }
  let integer;
  let tail;
  if (point <= 0) {
    integer = "0";
    tail = "0".repeat(-point) + digits;
  } else if (point >= digits.length) {
    integer = digits + "0".repeat(point - digits.length);
    tail = "";
  } else {
    integer = digits.slice(0, point);
    tail = digits.slice(point);
  }
  return {
    negative,
    whole: integer.replace(/^0+(?=\d)/, ""),
    fraction: tail.replace(/0+$/, ""),
  };
}

function decimalText(units, scale) {
  const digits = (units < 0n ? -units : units)
    .toString()
    .padStart(scale + 1, "0");
  return `${units < 0n ? "-" : ""}${scale ? `${digits.slice(0, -scale)}.${digits.slice(-scale)}` : digits}`;
}

/**
 * Formats a USD amount rounded half-up to exact cents (2 decimal places) using
 * string/BigInt arithmetic so binary float artifacts like 18.009999999999998
 * or 6-decimal credit balances never leak to customers.
 */
export function formatUsdCents(
  value,
  { grouping = true, prefix = "$", missing = "—" } = {},
) {
  const parts = decimal(value);
  if (!parts) return missing;
  if (parts.scientific) {
    const sign = parts.negative ? "-" : "";
    return `${sign}${prefix}${parts.scientific}`;
  }

  const paddedFraction = parts.fraction.padEnd(3, "0");
  const baseCents = BigInt(parts.whole + paddedFraction.slice(0, 2));
  const roundUp = Number(paddedFraction[2]) >= 5;
  const totalCents = baseCents + (roundUp ? 1n : 0n);

  if (totalCents === 0n) {
    return `${prefix}0.00`;
  }

  const digits = totalCents.toString().padStart(3, "0");
  const wholeRaw = digits.slice(0, -2);
  const cents = digits.slice(-2);
  const whole = grouping
    ? wholeRaw.replace(/\B(?=(\d{3})+(?!\d))/g, ",")
    : wholeRaw;
  const sign = parts.negative ? "-" : "";
  return `${sign}${prefix}${whole}.${cents}`;
}

/** Exact decimal sum of API money components; unknown never means zero. */
export function sumMoneyValues(values) {
  if (!Array.isArray(values)) return null;
  const parts = values.map(decimal);
  if (parts.some((p) => !p || p.scientific)) return null;
  const scale = parts.reduce((max, p) => Math.max(max, p.fraction.length), 0);
  const total = parts.reduce((sum, p) => {
    const units =
      BigInt(p.whole + p.fraction) * 10n ** BigInt(scale - p.fraction.length);
    return sum + (p.negative ? -units : units);
  }, 0n);
  return decimalText(total, scale);
}

/** Exact decimal subtraction for displayed cost breakdowns. */
export function subtractMoneyValues(left, right) {
  const p = decimal(right);
  if (!p || p.scientific) return null;
  const opposite = `${p.negative ? "" : "-"}${p.whole}.${p.fraction || "0"}`;
  return sumMoneyValues([left, opposite]);
}

/** Sign without losing a tiny nonzero decimal to Number underflow. */
export function moneySign(value) {
  const p = decimal(value);
  if (!p) return null;
  if (!p.scientific && !/[1-9]/.test(p.whole + p.fraction)) return 0;
  return p.negative ? -1 : 1;
}

export const isMoneyValue = (value) => decimal(value) !== null;
