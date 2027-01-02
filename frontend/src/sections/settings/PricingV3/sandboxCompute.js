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

export const COMPUTE_DIMENSIONS = {
  sandbox_standard: ["sandbox_vcpu_hours", "sandbox_ram_gib_hours"],
  sandbox_performance: ["sandbox_perf_vcpu_hours", "sandbox_perf_ram_gib_hours"],
  deployments: ["deployment_vcpu_hours", "deployment_ram_gib_hours"],
};

export function sandboxComputeTier(id = "standard") {
  return id === "performance"
    ? SANDBOX_COMPUTE_TIERS.performance
    : SANDBOX_COMPUTE_TIERS.standard;
}

export function sandboxRateText(tier) {
  return `$${tier.cpuUsdPerVcpuHour.toFixed(4)}/vCPU-hr + $${tier.ramUsdPerGibHour.toFixed(4)}/GiB-hr`;
}
