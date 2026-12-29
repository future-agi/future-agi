import { describe, expect, it } from "vitest";
import { formatSpend, formatTokens } from "../spendFormat";

describe("spend and token wording on the task form", () => {
  it("shows spend in USD with two decimals", () => {
    expect(formatSpend(1234.5)).toBe("$1,234.50");
    expect(formatSpend(0.25)).toBe("$0.25");
    expect(formatSpend(0)).toBe("$0.00");
  });

  it("shows an amount under a cent as <$0.01", () => {
    expect(formatSpend(0.00006)).toBe("<$0.01");
    expect(formatSpend("0.000056")).toBe("<$0.01");
  });

  it("reads tokens with thousands separators and in / out counts", () => {
    expect(formatTokens(162, 82, 80)).toBe("162 tokens (82 in, 80 out)");
    expect(formatTokens(12345, 2345)).toBe(
      "12,345 tokens (2,345 in, 10,000 out)",
    );
    expect(formatTokens(1)).toBe("1 token");
  });
});
