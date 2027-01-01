import { describe, expect, it } from "vitest";

import { formatCost, formatCostCell, roundAverageCost } from "../formatters";

// The analytics API sends an average as str(Decimal / count): up to 28
// significant digits, in exponent form below 0.000001
// (agentcc/services/analytics.py, _format_priced_avg).
describe("roundAverageCost", () => {
  it.each([
    ["0.000004855072463768115942028985507", "$0.00000486"],
    ["4.855072463768115942028985507E-7", "$0.000000486"],
    ["0.0001454411276948590381426202322", "$0.000145"],
    ["0.010000", "$0.01"],
    ["0.009999", "$0.01"],
    ["12.3456", "$12.35"],
    ["1234.5678", "$1,234.57"],
    ["0", "$0.00"],
  ])("shows the average %s as %s", (value, shown) => {
    expect(formatCostCell(roundAverageCost(value))).toBe(shown);
  });

  it("shortens an average the page divided itself", () => {
    expect(formatCost(roundAverageCost(0.087701 / 603))).toBe("$0.000145");
    expect(formatCost(roundAverageCost(0))).toBe("$0.00");
  });

  it("leaves an unknown average unknown", () => {
    expect(roundAverageCost(null)).toBeNull();
    expect(formatCostCell(roundAverageCost(undefined))).toBe("—");
    expect(formatCostCell(roundAverageCost(""))).toBe("—");
  });

  it("does not touch a charged amount: the cell keeps its digits", () => {
    expect(formatCostCell("0.000123456789")).toBe("$0.000123456789");
  });
});
