import { describe, it, expect } from "vitest";

import {
  OMEGA_SANDBOX_RATES,
  SANDBOX_COMPUTE_TIERS as SURFACE_TIERS,
  HOSTED_SANDBOX_RATES as SANDBOX_SURFACE_RATES,
  SANDBOX_GPU_TIERS as SANDBOX_SURFACE_GPU_TIERS,
} from "src/sections/omega/sandboxes/lib/pricing";

import { getV2FeatureGroups } from "../constants";
import {
  DEPLOYMENT_AND_STATE_RATES,
  HOSTED_SANDBOX_RATES,
  SANDBOX_GPU_TIERS,
  SANDBOX_COMPUTE_TIERS,
  UNIFIED_PLANS,
  UNIFIED_PLAN_LIST,
} from "../hostedSandboxPricing";

describe("Pricing V2 plan-ladder, Enterprise GPU sentinel, and sandbox rate parity", () => {
  it("enforces the single 4-plan ladder and -1 Enterprise GPU sentinel (never 0)", () => {
    expect(UNIFIED_PLAN_LIST.map((p) => p.key)).toEqual([
      "developer",
      "team",
      "business",
      "enterprise",
    ]);

    expect(UNIFIED_PLANS.developer).toMatchObject({
      monthlyMinUsd: 0,
      maxConcurrentGpus: 1,
    });
    expect(UNIFIED_PLANS.team).toMatchObject({
      monthlyMinUsd: 29,
      annualTotalUsd: 312,
      maxConcurrentGpus: 8,
    });
    expect(UNIFIED_PLANS.business).toMatchObject({
      monthlyMinUsd: 150,
      annualTotalUsd: 1620,
      maxConcurrentGpus: 32,
    });
    expect(UNIFIED_PLANS.enterprise.maxConcurrentGpus).toBe(-1);
    expect(UNIFIED_PLANS.enterprise.maxConcurrentGpus).not.toBe(0);
    expect(UNIFIED_PLANS.enterprise.maxSessionHours).toBe(-1);

    const gpuRow = getV2FeatureGroups().flatMap((g) => g.features).find(
      (row) => row.key === "gpu_concurrency",
    );
    expect(gpuRow).toBeDefined();
    expect(gpuRow.format(1)).toBe("1");
    expect(gpuRow.format(8)).toBe("8");
    expect(gpuRow.format(32)).toBe("32");
    expect(gpuRow.format(-1)).toBe("Custom");
  });

  it("shares both compute tiers and keeps deployments separately priced", () => {
    expect(SURFACE_TIERS).toEqual(SANDBOX_COMPUTE_TIERS);
    expect(Object.isFrozen(SURFACE_TIERS)).toBe(true);
    for (const tier of Object.values(SURFACE_TIERS)) {
      expect(Object.isFrozen(tier)).toBe(true);
    }
    expect(SURFACE_TIERS.performance).toMatchObject({
      cpuUsdPerVcpuHour: 0.0045,
      ramUsdPerGibHour: 0.002,
      cpuUsdPerVcpuSecond: 0.00000125,
      ramUsdPerGibSecond: 0.00000056,
      referenceContainerHourUsd: 0.017,
      reference4v8gHourUsd: 0.034,
    });
    expect(SANDBOX_SURFACE_RATES).toMatchObject(SURFACE_TIERS.standard);
    expect(HOSTED_SANDBOX_RATES).toMatchObject(SURFACE_TIERS.standard);
    expect(DEPLOYMENT_AND_STATE_RATES.deploymentCpuUsdPerVcpuHour).toBe(0.03);
    expect(DEPLOYMENT_AND_STATE_RATES.deploymentRamUsdPerGibHour).toBe(0.008);
  });

  it("keeps AI Gateway model markup at 0% and aligns omega sandbox rates with Pricing V2", () => {
    expect(DEPLOYMENT_AND_STATE_RATES.gatewayByokMarkupPct).toBe(0);
    expect(DEPLOYMENT_AND_STATE_RATES.gatewayRequestFeeUsd).toBe(0);

    expect(OMEGA_SANDBOX_RATES.cpuUsdPerVcpuHour).toBe(HOSTED_SANDBOX_RATES.cpuUsdPerVcpuHour);
    expect(OMEGA_SANDBOX_RATES.ramUsdPerGibHour).toBe(HOSTED_SANDBOX_RATES.ramUsdPerGibHour);
    expect(OMEGA_SANDBOX_RATES.egressUsdPerGb).toBe(0.09);
    expect(OMEGA_SANDBOX_RATES.egressUsdPerGb).toBe(HOSTED_SANDBOX_RATES.egressUsdPerGb);
    expect(OMEGA_SANDBOX_RATES.egressUsdPerGb).toBe(SANDBOX_SURFACE_RATES.egressUsdPerGb);
    expect(OMEGA_SANDBOX_RATES.egressPremiumUsdPerGb).toBe(0.16);
    expect(OMEGA_SANDBOX_RATES.egressFreeGbPerMonth).toBe(1);
    expect(OMEGA_SANDBOX_RATES.egressFreeGbByPlan).toEqual({
      developer: 1,
      team: 10,
      business: 100,
    });
    expect(OMEGA_SANDBOX_RATES.storageUsdPerGbMonth).toBe(HOSTED_SANDBOX_RATES.storageUsdPerGbMonth);
    expect(OMEGA_SANDBOX_RATES.storageFreeGb).toBe(HOSTED_SANDBOX_RATES.storageFreeGb);
    expect(SANDBOX_SURFACE_GPU_TIERS).toEqual(SANDBOX_GPU_TIERS);
    expect(SANDBOX_SURFACE_GPU_TIERS).toHaveLength(9);
  });
});
