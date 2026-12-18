import { describe, expect, it } from "vitest";
import { UNIFIED_PLANS } from "../hostedSandboxPricing";

describe("Developer plan seatsLabel copy", () => {
  it("does not advertise an unenforced 1-builder cap", () => {
    expect(UNIFIED_PLANS.developer.seatsLabel).toBe(
      "$0/seat (unlimited builders & viewers)",
    );
    expect(UNIFIED_PLANS.developer.seatsLabel).not.toMatch(/1\s*builder/i);
  });

  it("keeps consistent unlimited $0/seat copy across all unified plans", () => {
    for (const plan of Object.values(UNIFIED_PLANS)) {
      expect(plan.seatsLabel).toBe("$0/seat (unlimited builders & viewers)");
    }
  });
});
