import { describe, expect, it } from "vitest";
import {
  DEPLOYMENT_AND_STATE_RATES,
  UNIFIED_PLANS,
} from "../hostedSandboxPricing";

describe("Developer plan seat and builder copy", () => {
  it("omits removed seatsLabel and does not claim unlimited builders or members on Developer", () => {
    for (const plan of Object.values(UNIFIED_PLANS)) {
      expect(plan.seatsLabel).toBeUndefined();
    }

    const devCopy = [
      UNIFIED_PLANS.developer.tagline,
      UNIFIED_PLANS.developer.cardSummary,
      ...UNIFIED_PLANS.developer.cardFeatures,
      ...UNIFIED_PLANS.developer.highlights,
    ].join(" ");

    expect(devCopy).not.toMatch(/unlimited\s+(?:builders|members)/i);
  });

  it("keeps $0/seat and unlimited builders/members copy on self-serve paid plans", () => {
    expect(DEPLOYMENT_AND_STATE_RATES.seatPriceUsdMonthly).toBe(0);

    for (const key of ["team", "business"]) {
      expect(UNIFIED_PLANS[key].cardSummary).toContain("Unlimited members.");
      expect(UNIFIED_PLANS[key].highlights).toEqual(
        expect.arrayContaining([
          expect.stringContaining("$0/seat unlimited builders"),
        ]),
      );
    }
  });
});
