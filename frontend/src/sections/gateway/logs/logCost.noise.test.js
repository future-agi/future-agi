import { describe, expect, it } from "vitest";

import { formatLogCost, formatLogCostCell } from "./logCost";

// A cost summed as binary floats must not print its noise digits.
describe("Logs spend without float noise", () => {
  it("cleans the cell and the drawer spend", () => {
    expect(formatLogCostCell(0.12000000000000001)).toBe("$0.12");
    expect(formatLogCost(0.026000000000000002)).toBe("$0.026");
  });

  it("reads a small float spend as a clean amount in the list and the drawer", () => {
    expect(formatLogCostCell(0.0012345000000000001)).toBe("$0.0012345");
    expect(formatLogCost(0.0012345000000000001)).toBe("$0.0012345");
    expect(formatLogCostCell(0.0012345)).toBe("$0.0012345");
  });

  it("keeps an exact small spend", () => {
    expect(formatLogCostCell("0.000123")).toBe("$0.000123");
  });
});
