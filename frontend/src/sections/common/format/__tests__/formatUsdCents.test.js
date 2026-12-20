import { describe, expect, it } from "vitest";
import { formatUsdCents } from "../money";

describe("formatUsdCents", () => {
  it("rounds half-up to exact cents without binary float drift", () => {
    expect(formatUsdCents("18.009999999999998")).toBe("$18.01");
    expect(formatUsdCents("1234.565")).toBe("$1,234.57");
    expect(formatUsdCents("0.004")).toBe("$0.00");
    expect(formatUsdCents("-0.004")).toBe("$0.00");
    expect(formatUsdCents("-12.345")).toBe("-$12.35");
    expect(formatUsdCents(null)).toBe("—");
  });
});
