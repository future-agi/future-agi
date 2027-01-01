import { describe, expect, it } from "vitest";
import { rangeError, rangeText } from "../amountRange";

const RANGE = { min: 25, max: 10000 };

describe("the limits of an amount", () => {
  it.each([
    [RANGE, "At least $25.00, at most $10,000.00."],
    [{ min: "25.00" }, "At least $25.00."],
    [{ min: 0, max: 500 }, "At most $500.00."],
    [{ min: NaN, max: null }, ""],
  ])("%o reads %s", (range, text) => {
    expect(rangeText(range)).toBe(text);
  });

  it.each(["25", "10000", 99.5, "40.1", "1e3"])("takes %s", (amount) => {
    expect(rangeError(amount, RANGE, "It must be")).toBe("");
  });

  it.each([
    ["24.99", "It must be at least $25.00."],
    ["", "It must be at least $25.00."],
    ["-30", "It must be at least $25.00."],
    ["ten", "It must be at least $25.00."],
    ["10000.01", "It must be at most $10,000.00."],
    ["25.999", "It must be in whole cents, such as 25.50."],
  ])("refuses %s", (amount, text) => {
    expect(rangeError(amount, RANGE, "It must be")).toBe(text);
  });

  it("takes a part of a cent only for a balance", () => {
    const balance = { min: 5, partCents: true };
    expect(rangeError("5.005001", balance, "It must be")).toBe("");
    expect(rangeError("4.999", balance, "It must be")).toBe(
      "It must be at least $5.00.",
    );
  });

  it("checks nothing that it does not know", () => {
    expect(rangeError("1000000", { min: 5 }, "It must be")).toBe("");
    expect(rangeError("0", {}, "It must be")).toBe("");
  });
});
