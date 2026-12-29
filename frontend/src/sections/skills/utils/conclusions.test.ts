import { describe, expect, it } from "vitest";

import { usd } from "./conclusions";

describe("usd", () => {
  it("formats whole and cent amounts with two decimal places", () => {
    expect(usd("0")).toBe("$0.00");
    expect(usd("0.00000000")).toBe("$0.00");
    expect(usd("2.12000000")).toBe("$2.12");
    expect(usd("25")).toBe("$25.00");
    expect(usd("1250.5")).toBe("$1,250.50");
    expect(usd("0.01")).toBe("$0.01");
  });

  it("preserves sub-cent precision instead of rounding $0.005 up to $0.01", () => {
    expect(usd("0.00500000")).toBe("$0.005");
    expect(usd("0.0005")).toBe("$0.0005");
    expect(usd("0.000048")).toBe("$0.000048");
    expect(usd("0.00000001")).toBe("$0.00000001");
  });

  it("returns null for empty or non-numeric inputs", () => {
    expect(usd(null)).toBeNull();
    expect(usd(undefined)).toBeNull();
    expect(usd("")).toBeNull();
    expect(usd("not-a-number")).toBeNull();
  });
});
