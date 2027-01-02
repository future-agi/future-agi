/**
 * Transparent per-second hosted sandbox pricing & competitor comparison.
 *
 * Mirrors the sealed rate card in omega-ee (`packages/billing/src/sandbox-pricing.ts`):
 *   - Compute: Standard by default, Performance for dedicated compute.
 *   - Egress:      $0.09 / GB std ($0.16 / GB prem; 1 GB Dev · 10 GB Team · 100 GB Business / mo free)
 *   - Storage:     $0.10 / GB-month (first 5 GB free)
 *   - Infrastructure failures (`failed_infra`): $0.00 billed.
 */

// The parity loader reads this file standalone. Mirror PricingV3/sandboxCompute.js.
// The per-second catalog prices are rounded to eight decimal places.
// Calculate estimates from hourly rates so a full hour matches the rate card.
export const SANDBOX_COMPUTE_TIERS = Object.freeze({
  standard: Object.freeze({
    id: "standard",
    label: "Standard",
    cpuUsdPerVcpuHour: 0.0014,
    ramUsdPerGibHour: 0.0011,
    cpuUsdPerVcpuSecond: 0.00000039,
    ramUsdPerGibSecond: 0.00000031,
    referenceContainerHourUsd: 0.0072,
    reference4v8gHourUsd: 0.0144,
  }),
  performance: Object.freeze({
    id: "performance",
    label: "Performance",
    cpuUsdPerVcpuHour: 0.0045,
    ramUsdPerGibHour: 0.002,
    cpuUsdPerVcpuSecond: 0.00000125,
    ramUsdPerGibSecond: 0.00000056,
    referenceContainerHourUsd: 0.017,
    reference4v8gHourUsd: 0.034,
  }),
});

export function sandboxComputeTier(id = "standard") {
  return id === "performance"
    ? SANDBOX_COMPUTE_TIERS.performance
    : SANDBOX_COMPUTE_TIERS.standard;
}

export function sandboxRateText(tier) {
  return `$${tier.cpuUsdPerVcpuHour.toFixed(4)}/vCPU-hr + $${tier.ramUsdPerGibHour.toFixed(4)}/GiB-hr`;
}

export const SECONDS_PER_HOUR = 3600;

export const HOSTED_SANDBOX_RATES = Object.freeze({
  ...SANDBOX_COMPUTE_TIERS.standard,
  egressUsdPerGb: 0.09,
  egressPremiumUsdPerGb: 0.16,
  egressFreeGbPerMonth: 1,
  storageUsdPerGbMonth: 0.1,
  storageFreeGb: 5,
  snapshotUsdPerGbMonth: 0.03,
  snapshotFreeGb: 5,
  keptFilesUsdPerGbMonth: 0.1,
  keptFilesFreeGb: 1,
  idlePausedUsdPerHour: 0,
  failedInfraChargeUsd: 0,
  warmClaimP50Ms: 81.49,
  referenceContainerVcpus: 2,
  referenceContainerRamGib: 4,
});

export const SANDBOX_GPU_TIERS = Object.freeze([
  Object.freeze({
    id: "t4",
    displayName: "NVIDIA T4",
    vramGb: 16,
    usdPerGpuHour: 0.5,
    perSecondDisplay: "$0.000139 / GPU-s",
    modalReferenceUsdPerGpuHour: 0.54,
  }),
  Object.freeze({
    id: "l4",
    displayName: "NVIDIA L4",
    vramGb: 24,
    usdPerGpuHour: 0.69,
    perSecondDisplay: "$0.000192 / GPU-s",
    modalReferenceUsdPerGpuHour: 0.74,
  }),
  Object.freeze({
    id: "a10g",
    displayName: "NVIDIA A10G",
    vramGb: 24,
    usdPerGpuHour: 0.92,
    perSecondDisplay: "$0.000256 / GPU-s",
    modalReferenceUsdPerGpuHour: 0.99,
  }),
  Object.freeze({
    id: "l40s",
    displayName: "NVIDIA L40S",
    vramGb: 48,
    usdPerGpuHour: 1.79,
    perSecondDisplay: "$0.000497 / GPU-s",
    modalReferenceUsdPerGpuHour: 1.99,
  }),
  Object.freeze({
    id: "a100_40gb",
    displayName: "NVIDIA A100 (40 GB)",
    vramGb: 40,
    usdPerGpuHour: 1.99,
    perSecondDisplay: "$0.000553 / GPU-s",
    modalReferenceUsdPerGpuHour: 2.19,
  }),
  Object.freeze({
    id: "a100_80gb",
    displayName: "NVIDIA A100 (80 GB)",
    vramGb: 80,
    usdPerGpuHour: 2.49,
    perSecondDisplay: "$0.000692 / GPU-s",
    modalReferenceUsdPerGpuHour: 2.69,
  }),
  Object.freeze({
    id: "h100",
    displayName: "NVIDIA H100 (80 GB SXM5)",
    vramGb: 80,
    usdPerGpuHour: 3.49,
    perSecondDisplay: "$0.000969 / GPU-s",
    modalReferenceUsdPerGpuHour: 4.29,
  }),
  Object.freeze({
    id: "h200",
    displayName: "NVIDIA H200 (141 GB)",
    vramGb: 141,
    usdPerGpuHour: 4.29,
    perSecondDisplay: "$0.001192 / GPU-s",
    modalReferenceUsdPerGpuHour: 4.99,
  }),
  Object.freeze({
    id: "b200",
    displayName: "NVIDIA B200 (192 GB)",
    vramGb: 192,
    usdPerGpuHour: 6.49,
    perSecondDisplay: "$0.001803 / GPU-s",
    modalReferenceUsdPerGpuHour: 7.49,
  }),
]);

export const OMEGA_SANDBOX_RATES = Object.freeze({
  ...HOSTED_SANDBOX_RATES,
  label: "Omega Sandboxes",
  egressFreeGbByPlan: Object.freeze({ developer: 1, team: 10, business: 100 }),
});

export const COMPETITOR_SANDBOX_RATES = Object.freeze({
  modal: Object.freeze({
    label: "Modal",
    cpuUsdPerVcpuHour: 0.071,
    ramUsdPerGibHour: 0.024,
  }),
  e2bDaytona: Object.freeze({
    label: "E2B / Daytona",
    cpuUsdPerVcpuHour: 0.0504,
    ramUsdPerGibHour: 0.0162,
  }),
});

/** Compute hourly USD rate for a sandbox shape (`cpus`, `memoryMb`). */
export function hourlyComputeUsd(
  cpus,
  memoryMb,
  rates = OMEGA_SANDBOX_RATES,
) {
  const safeCpus = Number.isFinite(Number(cpus)) && Number(cpus) > 0 ? Number(cpus) : 0;
  const safeGib =
    Number.isFinite(Number(memoryMb)) && Number(memoryMb) > 0
      ? Number(memoryMb) / 1024
      : 0;
  const tier =
    rates && typeof rates === "object" ? rates : sandboxComputeTier(rates);
  return safeCpus * tier.cpuUsdPerVcpuHour + safeGib * tier.ramUsdPerGibHour;
}

/** Per-second compute USD rate for a sandbox shape. */
export function perSecondComputeUsd(
  cpus,
  memoryMb,
  rates = OMEGA_SANDBOX_RATES,
) {
  return hourlyComputeUsd(cpus, memoryMb, rates) / SECONDS_PER_HOUR;
}

/** Percentage savings of `omega` vs `competitor` (rounded to 1 decimal). */
export function savingsPercent(omegaRate, competitorRate) {
  if (!Number.isFinite(competitorRate) || competitorRate <= 0) return 0;
  const pct = ((competitorRate - omegaRate) / competitorRate) * 100;
  return Math.max(0, Math.round(pct * 10) / 10);
}

/** Side-by-side hourly and per-second rate comparison for a given shape. */
export function compareSandboxRates(cpus, memoryMb, computeTier = "standard") {
  const omegaHourly = hourlyComputeUsd(cpus, memoryMb, computeTier);
  const modalHourly = hourlyComputeUsd(
    cpus,
    memoryMb,
    COMPETITOR_SANDBOX_RATES.modal,
  );
  const e2bDaytonaHourly = hourlyComputeUsd(
    cpus,
    memoryMb,
    COMPETITOR_SANDBOX_RATES.e2bDaytona,
  );
  return {
    omegaHourly,
    omegaPerSecond: omegaHourly / SECONDS_PER_HOUR,
    modalHourly,
    e2bDaytonaHourly,
    savingsVsModalPct: savingsPercent(omegaHourly, modalHourly),
    savingsVsE2bDaytonaPct: savingsPercent(omegaHourly, e2bDaytonaHourly),
  };
}

/**
 * Estimate live accrued compute cost for a sandbox.
 *
 * - Infrastructure failure outcomes always bill `$0.00` (`failed_infra`).
 * - Hibernated or paused sandboxes do not accrue compute while stopped.
 * - Uses server-reported `meter.wallMs` when present, falling back to active elapsed time.
 */
export function estimateAccruedCost(sandbox, nowMs = Date.now()) {
  if (!sandbox) {
    return {
      accruedUsd: 0,
      activeSeconds: 0,
      hourlyUsd: 0,
      perSecondUsd: 0,
      failedInfraFree: false,
      accruing: false,
    };
  }
  const cpus = sandbox.limits?.cpus ?? 0;
  const memoryMb = sandbox.limits?.memoryMb ?? 0;
  const hourlyUsd = hourlyComputeUsd(cpus, memoryMb, sandbox.computeTier);
  const perSecondUsd = hourlyUsd / SECONDS_PER_HOUR;

  if (
    sandbox.outcome === "failed_infra" ||
    sandbox.lastOutcome === "failed_infra"
  ) {
    return {
      accruedUsd: 0,
      activeSeconds: 0,
      hourlyUsd,
      perSecondUsd,
      failedInfraFree: true,
      accruing: false,
    };
  }

  const isActive = sandbox.state === "active" && !sandbox.pausedAt;
  const wallMs = Number(sandbox.meter?.wallMs);
  let activeSeconds = 0;

  if (Number.isFinite(wallMs) && wallMs > 0) {
    activeSeconds = wallMs / 1000;
    if (isActive && sandbox.updatedAt) {
      const sinceUpdate = Math.max(
        0,
        (nowMs - Date.parse(sandbox.updatedAt)) / 1000,
      );
      activeSeconds += Math.min(sinceUpdate, 3600);
    }
  } else if (sandbox.createdAt) {
    const startMs = Date.parse(sandbox.createdAt);
    const endMs = isActive
      ? nowMs
      : Date.parse(sandbox.pausedAt || sandbox.updatedAt || sandbox.createdAt);
    if (Number.isFinite(startMs) && Number.isFinite(endMs) && endMs > startMs) {
      activeSeconds = (endMs - startMs) / 1000;
    }
  }

  const accruedUsd = activeSeconds * perSecondUsd;
  return {
    accruedUsd,
    activeSeconds,
    hourlyUsd,
    perSecondUsd,
    failedInfraFree: false,
    accruing: isActive,
  };
}

/** Format a USD figure with sensible precision for sub-cent per-second meters. */
export function formatUsd(amount, { decimals } = {}) {
  const value = Number.isFinite(Number(amount)) ? Math.max(0, Number(amount)) : 0;
  if (typeof decimals === "number") return `$${value.toFixed(decimals)}`;
  if (value === 0) return "$0.00";
  if (value < 0.01) return `$${value.toFixed(4)}`;
  if (value < 1) return `$${value.toFixed(3)}`;
  return `$${value.toFixed(2)}`;
}
