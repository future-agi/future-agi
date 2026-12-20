import { describe, it, expect } from "vitest";
import { TIER_ROWS } from "../AnyAgentFrameworkPanel";
import { DEPLOYMENT_TIER_LIMITS } from "src/sections/settings/PricingV3/constants";

describe("AnyAgentFrameworkPanel TIER_ROWS (OME-1603 / OME-1607)", () => {
  it("matches canonical Pricing V2 deployment concurrency and replica limits", () => {
    const byTier = Object.fromEntries(
      TIER_ROWS.map((row) => [row.tier.toLowerCase(), row]),
    );

    expect(byTier.developer.conc).toBe(String(DEPLOYMENT_TIER_LIMITS.developer.maxConcurrentRuns));
    expect(byTier.developer.replicas).toBe(
      `${DEPLOYMENT_TIER_LIMITS.developer.minReplicas}→${DEPLOYMENT_TIER_LIMITS.developer.maxReplicas}`,
    );

    expect(byTier.team.conc).toBe(String(DEPLOYMENT_TIER_LIMITS.team.maxConcurrentRuns));
    expect(byTier.team.replicas).toBe(
      `${DEPLOYMENT_TIER_LIMITS.team.minReplicas}→${DEPLOYMENT_TIER_LIMITS.team.maxReplicas}`,
    );

    expect(byTier.business.conc).toBe("1,000");
    expect(byTier.business.replicas).toBe(
      `${DEPLOYMENT_TIER_LIMITS.business.minReplicas}→${DEPLOYMENT_TIER_LIMITS.business.maxReplicas}`,
    );

    expect(byTier.enterprise.conc).toBe("10,000+");
    expect(byTier.enterprise.replicas).toBe("2→unlimited");
  });
});
