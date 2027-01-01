import { describe, expect, it } from "vitest";
import {
  billedQuantityText,
  billingUnit,
  dollarMeterText,
  unitPriceText,
} from "../billingUnits";

describe("units on the billing pages", () => {
  it.each([
    ["vcpu_hour", "vCPU-hour", "vCPU-hours"],
    ["vCPU-hr", "vCPU-hour", "vCPU-hours"],
    ["memory_gib_hour", "GiB-hour", "GiB-hours"],
    ["gib_hour", "GiB-hour", "GiB-hours"],
    ["gpu_hour", "GPU-hour", "GPU-hours"],
    ["cu_hour", "CU-hour", "CU-hours"],
    ["gb_month", "GB-month", "GB-months"],
    ["GB", "GB", "GB"],
    ["request", "request", "requests"],
  ])("writes %s as %s and %s", (unit, one, many) => {
    expect(billingUnit(unit, 1)).toBe(one);
    expect(billingUnit(unit)).toBe(many);
  });

  it("reads tiny prices per 1M, 100K, or 1K to match public docs", () => {
    expect(unitPriceText(0.0000004, "request")).toBe("$0.40 per 1M requests");
    expect(unitPriceText(0.000003, "token")).toBe("$3.00 per 1M tokens");
    expect(unitPriceText(0.00001, "hit")).toBe("$1.00 per 100K hits");
    expect(unitPriceText(0.00024, "call")).toBe("$0.24 per 1K calls");
    expect(unitPriceText(0.0005, "run")).toBe("$0.50 per 1K runs");
    // The tiers of one meter share the scale of the lowest.
    expect(unitPriceText(0.001, "run", 0.00075)).toBe("$1.00 per 1K runs");
    expect(unitPriceText(0.008, "gib_hour")).toBe("$0.008 per GiB-hour");
    expect(unitPriceText(0.048, "vcpu_hour")).toBe("$0.048 per vCPU-hour");
  });

  it("has words in place of a rate for a meter in dollars", () => {
    const text = "Billed at upstream cost (0% markup)";
    expect(dollarMeterText("model_passthrough_usd", "usd")).toBe(text);
    expect(dollarMeterText("paid_tool_upstream_usd", "usd")).toBe(text);
    expect(dollarMeterText("ai_feature_usd", "USD")).toBe(
      "Billed in dollars, as used",
    );
    expect(dollarMeterText("rl_environment_model_usd", "credit")).toBe("");
    expect(dollarMeterText("sandbox_vcpu_hours", "vcpu_hour")).toBe("");
  });

  it("writes a quantity in its unit, and dollars as dollars", () => {
    expect(billedQuantityText("1234.5000", "vcpu_hour")).toBe(
      "1,234.5 vCPU-hours",
    );
    expect(billedQuantityText(57.21, "usd")).toBe("$57.21");
    expect(billedQuantityText(1, "item")).toBe("1");
    expect(billedQuantityText(0, "gb")).toBe("");
  });
});
