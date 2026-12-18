import { describe, expect, it } from "vitest";
import { UNIFIED_PLANS } from "../hostedSandboxPricing";

describe("Developer plan seatsLabel copy", () => {
  it("matches the Developer 1-builder limit in ee billing.yaml", () => {
    expect(UNIFIED_PLANS.developer.seatsLabel).toBe(
      "$0/seat (1 builder + unlimited viewers)",
    );
  });

  it("keeps unlimited builders copy on paid plans", () => {
    for (const key of ["team", "business", "enterprise"]) {
      expect(UNIFIED_PLANS[key].seatsLabel).toBe(
        "$0/seat (unlimited builders & viewers)",
      );
    }
  });
});
