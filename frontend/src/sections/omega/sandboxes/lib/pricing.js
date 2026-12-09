/**
 * Transparent per-second hosted sandbox pricing & competitor comparison.
 *
 * Mirrors the sealed rate card in omega-ee (`packages/billing/src/sandbox-pricing.ts`):
 *   - Compute CPU: $0.048 / vCPU-hour ($0.00001333 / vCPU-second)
 *   - Compute RAM: $0.015 / GiB-hour  ($0.00000417 / GiB-second)
 *   - Egress:      $0.16 / GB (first 1 GB/month free)
 *   - Storage:     $0.13 / GB-month (first 5 GB free)
 *   - Infrastructure failures (`failed_infra`): $0.00 billed.
 */

export const SECONDS_PER_HOUR = 3600;

export const OMEGA_SANDBOX_RATES = Object.freeze({
  label: "Omega Sandboxes",
  cpuUsdPerVcpuHour: 0.048,
  ramUsdPerGibHour: 0.015,
  cpuUsdPerVcpuSecond: 0.048 / SECONDS_PER_HOUR,
  ramUsdPerGibSecond: 0.015 / SECONDS_PER_HOUR,
  egressUsdPerGb: 0.16,
  egressFreeGbPerMonth: 1,
  storageUsdPerGbMonth: 0.13,
  storageFreeGb: 5,
  failedInfraChargeUsd: 0,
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
  return safeCpus * rates.cpuUsdPerVcpuHour + safeGib * rates.ramUsdPerGibHour;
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
export function compareSandboxRates(cpus, memoryMb) {
  const omegaHourly = hourlyComputeUsd(cpus, memoryMb, OMEGA_SANDBOX_RATES);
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
  const hourlyUsd = hourlyComputeUsd(cpus, memoryMb);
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
