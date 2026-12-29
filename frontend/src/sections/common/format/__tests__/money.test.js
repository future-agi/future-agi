import { describe, it, expect } from "vitest";
import {
  formatUsdCents,
  isMoneyValue,
  moneySign,
  subtractMoneyValues,
  sumMoneyValues,
} from "../money";

describe("format/money", () => {
  describe("formatUsdCents", () => {
    it("rounds half-up to 2 decimal places from strings and numbers", () => {
      expect(formatUsdCents("18.009999999999998")).toBe("$18.01");
      expect(formatUsdCents(18.009999999999998)).toBe("$18.01");
      expect(formatUsdCents("987.654321")).toBe("$987.65");
      expect(formatUsdCents(987.654321)).toBe("$987.65");
      expect(formatUsdCents("987.655")).toBe("$987.66");
      expect(formatUsdCents("0.005")).toBe("$0.01");
      expect(formatUsdCents("0.0049")).toBe("$0.00");
      expect(formatUsdCents("999.995")).toBe("$1,000.00");
    });

    it("formats grouping, negatives, and never emits -$0.00", () => {
      expect(formatUsdCents(15000)).toBe("$15,000.00");
      expect(formatUsdCents("15000", { grouping: false })).toBe("$15000.00");
      expect(formatUsdCents("-20")).toBe("-$20.00");
      expect(formatUsdCents("-0.004")).toBe("$0.00");
      expect(formatUsdCents(-0)).toBe("$0.00");
    });

    it("returns missing placeholder for null, undefined, empty, or non-finite values", () => {
      expect(formatUsdCents(null)).toBe("—");
      expect(formatUsdCents(undefined)).toBe("—");
      expect(formatUsdCents("")).toBe("—");
      expect(formatUsdCents(Number.NaN)).toBe("—");
      expect(formatUsdCents(Number.POSITIVE_INFINITY)).toBe("—");
      expect(formatUsdCents(null, { missing: "Unmeasured" })).toBe(
        "Unmeasured",
      );
    });
  });

  describe("sumMoneyValues & subtractMoneyValues", () => {
    it("avoids binary floating-point drift when summing 12.34 + 5.67", () => {
      expect(sumMoneyValues([12.34, 5.67])).toBe("18.01");
      expect(sumMoneyValues(["12.34", "5.67"])).toBe("18.01");
      expect(formatUsdCents(sumMoneyValues(["12.34", "5.67"]))).toBe("$18.01");
    });

    it("returns null when any operand is missing", () => {
      expect(sumMoneyValues(["12.34", null])).toBeNull();
      expect(subtractMoneyValues("18.40", "4.40")).toBe("14.0");
      expect(formatUsdCents(subtractMoneyValues("18.40", "4.40"))).toBe(
        "$14.00",
      );
      expect(subtractMoneyValues("18.40", null)).toBeNull();
    });
  });

  describe("moneySign & isMoneyValue", () => {
    it("identifies sign and validity cleanly", () => {
      expect(moneySign("-20.00")).toBe(-1);
      expect(moneySign("0.000001")).toBe(1);
      expect(moneySign("0.00")).toBe(0);
      expect(moneySign(null)).toBeNull();
      expect(isMoneyValue("42.50")).toBe(true);
      expect(isMoneyValue("not-a-number")).toBe(false);
    });
  });
});
