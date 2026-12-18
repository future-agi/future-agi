/**
 * Unified Master Pricing V2 — Single Source of Truth across Future AGI & Omega.
 *
 * - Single 4-plan $0/seat ladder: Developer ($0), Team ($29/mo min, $26/mo yr),
 *   Business ($150/mo min, $135/mo yr, optional $250/mo Security Pack),
 *   Enterprise ($30K/yr floor).
 * - One-time credits only: 10 credits ($10) at signup + 10 ($10) on card verify
 *   (1 credit = $1; zero recurring monthly credit grants).
 * - Active-only Sandbox/Deployment compute ($0.048/vCPU-h + $0.015/GiB-h;
 *   $0 paused/hibernated/approval-wait) + 9 GPU tiers (T4 $0.50 -> B200 $6.49).
 * - AI Gateway 0.0% model markup + optional Log Storage toggle + Managed MCP.
 * - Living Memory (BAR-Mem v4): $0.00 Zero-Vector Recalls, $0.15/GB-mo, $1.50/1M ingest.
 */

export const HOSTED_SANDBOX_RATES = Object.freeze({
  cpuUsdPerVcpuHour: 0.048,
  cpuUsdPerVcpuSecond: 0.00001333,
  ramUsdPerGibHour: 0.015,
  ramUsdPerGibSecond: 0.00000417,
  egressUsdPerGb: 0.12,
  egressPremiumUsdPerGb: 0.16,
  egressFreeGbDev: 1,
  egressFreeGbTeam: 10,
  egressFreeGbBusiness: 100,
  egressFreeGbPerMonth: Object.freeze({
    developer: 1,
    team: 10,
    business: 100,
  }),
  storageUsdPerGbMonth: 0.13,
  storageFreeGb: 5,
  snapshotUsdPerGbMonth: 0.05,
  snapshotFreeGb: 5,
  keptFilesUsdPerGbMonth: 0.1,
  keptFilesFreeGb: 1,
  idlePausedUsdPerHour: 0,
  failedInfraChargeUsd: 0,
  warmClaimP50Ms: 81.49,
  referenceContainerVcpus: 2,
  referenceContainerRamGib: 4,
  referenceContainerHourUsd: 0.156,
});

export const UNIFIED_PLANS = Object.freeze({
  developer: Object.freeze({
    key: "developer",
    name: "Developer",
    tagline: "Build and ship with core Observe, Evals, Sandboxes, Memory, and AI Gateway.",
    monthlyMinUsd: 0,
    annualMonthlyEquivUsd: 0,
    annualTotalUsd: 0,
    priceLabel: "$0",
    annualPriceLabel: "$0",
    billingNote: "Free allowances + 10 one-time signup credits (+10 on card verify). No monthly recurring credits.",
    defaultHardCapLabel: "Credits & allowances only (no surprise charges)",
    seatsLabel: "$0/seat (1 builder + unlimited viewers)",
    workspacesLabel: "1 workspace",
    concurrencyLabel: "20 concurrent sandboxes (1 GPU)",
    maxSessionLabel: "1h max session (15m auto-hibernate)",
    maxConcurrentSandboxes: 20,
    burstConcurrentSandboxes: 20,
    maxConcurrentGpus: 1,
    maxSessionHours: 1,
    maxSessionSeconds: 3600,
    traceRetentionDays: 14,
    egressFreeGbPerMonth: 1,
    gpuConcurrencyLabel: "1 concurrent GPU (T4–B200)",
    memoryLabel: "1 GB Living Memory · $0 recalls · Graph UI included",
    mcpLabel: "5 MCP servers · 20K free tool calls/mo",
    retentionLabel: "14-day trace & log retention",
    supportLabel: "Community support · US/EU $0 surcharge",
    // Plain-English plan-card copy: one sentence + four bullets, no internal codenames.
    cardSummary: "$10 credit at signup, +$10 when you add a card.",
    cardFeatures: Object.freeze([
      "1 workspace",
      "20 sandboxes, 1 GPU, 1 h sessions",
      "14-day trace history",
      "Community support",
    ]),
    highlights: Object.freeze([
      "10 one-time signup credits ($10) + 10 on card verify",
      "20 concurrent sandboxes · 1 GPU · 1h max session",
      "1 GB Living Memory · $0 recalls · Graph Explorer UI",
      "AI Gateway 0% markup · $0/req unlogged proxy (500 RPM)",
      "5 MCP servers · 20K free tool calls · 100K free edge reqs/mo",
    ]),
  }),
  team: Object.freeze({
    key: "team",
    name: "Team",
    badge: "Most popular",
    tagline: "Full platform for growing AI teams. Minimum is 100% applied to eligible usage.",
    monthlyMinUsd: 29,
    annualMonthlyEquivUsd: 26,
    annualTotalUsd: 312,
    priceLabel: "$29/mo min",
    annualPriceLabel: "$26/mo min",
    billingNote: "$29/mo usage minimum ($312/yr annual, ~10% off) — 100% applied to eligible usage.",
    defaultHardCapLabel: "$87/mo default editable hard cap",
    seatsLabel: "$0/seat (unlimited builders & viewers)",
    workspacesLabel: "3 workspaces",
    concurrencyLabel: "100 concurrent sandboxes (burst to 250 · $0 slot fee)",
    maxSessionLabel: "8h max session (unlimited hibernate/resume)",
    maxConcurrentSandboxes: 100,
    burstConcurrentSandboxes: 250,
    maxConcurrentGpus: 8,
    maxSessionHours: 8,
    maxSessionSeconds: 28800,
    traceRetentionDays: 30,
    egressFreeGbPerMonth: 10,
    gpuConcurrencyLabel: "Up to 8 concurrent GPUs (T4–B200)",
    memoryLabel: "5 GB Living Memory · Automated Dreaming unlocked",
    mcpLabel: "25 MCP servers · 100K free tool calls/mo",
    retentionLabel: "30-day trace retention (extendable to 90d)",
    supportLabel: "Email support · US/EU $0 surcharge",
    cardSummary: "Includes $29 of usage. Unlimited members.",
    cardFeatures: Object.freeze([
      "3 workspaces",
      "100 sandboxes (burst 250), 8 GPUs, 8 h sessions",
      "30-day trace history",
      "Email support",
    ]),
    highlights: Object.freeze([
      "$0/seat unlimited builders · 3 workspaces",
      "100 concurrent sandboxes (elastic burst to 250, $0 slot fee) · 8 GPUs · 8h max session",
      "5 GB Living Memory · Automated Dreaming unlocked",
      "Cloud Deployments included ($0 idle · $0 per-run fee)",
      "25 MCP servers · 100K free calls/mo · $87 default cap",
    ]),
  }),
  business: Object.freeze({
    key: "business",
    name: "Business",
    tagline: "High-concurrency production fleets, governance, and optional Security Pack.",
    monthlyMinUsd: 150,
    annualMonthlyEquivUsd: 135,
    annualTotalUsd: 1620,
    priceLabel: "$150/mo min",
    annualPriceLabel: "$135/mo min",
    billingNote: "$150/mo usage minimum ($1,620/yr annual, 10% off) — optional +$250/mo Security Pack.",
    defaultHardCapLabel: "$450/mo default editable hard cap",
    seatsLabel: "$0/seat (unlimited builders & viewers)",
    workspacesLabel: "10 workspaces",
    concurrencyLabel: "1,000 concurrent sandboxes (burst to 2,500 · $0 slot fee)",
    maxSessionLabel: "24h max session (auto-checkpoint)",
    maxConcurrentSandboxes: 1000,
    burstConcurrentSandboxes: 2500,
    maxConcurrentGpus: 32,
    maxSessionHours: 24,
    maxSessionSeconds: 86400,
    traceRetentionDays: 90,
    egressFreeGbPerMonth: 100,
    gpuConcurrencyLabel: "Up to 32 concurrent GPUs (T4–B200)",
    memoryLabel: "25 GB Living Memory · Cryptographic ACLs + Eval Compiler",
    mcpLabel: "Unlimited MCP servers · 100K free tool calls/mo",
    retentionLabel: "90-day trace retention (extendable to 180d / 365d)",
    supportLabel: "Priority next-business-day email · US/EU $0 surcharge",
    securityPackMonthlyUsd: 250,
    cardSummary: "Includes $150 of usage. Unlimited members.",
    cardFeatures: Object.freeze([
      "10 workspaces",
      "1,000 sandboxes (burst 2,500), 32 GPUs, 24 h sessions",
      "90-day trace history",
      "Priority support",
    ]),
    highlights: Object.freeze([
      "$0/seat unlimited builders · 10 workspaces",
      "1,000 concurrent sandboxes (elastic burst to 2,500, $0 slot fee) · 32 GPUs · 24h max session",
      "25 GB Living Memory · Cryptographic ACLs + TrajectDB Compiler",
      "Voice Sim at $0.20/min (all AI included) · 90d retention",
      "Optional +$250/mo Security Pack (SAML SSO, HIPAA BAA, PII masking, audit export)",
    ]),
  }),
  enterprise: Object.freeze({
    key: "enterprise",
    name: "Enterprise",
    tagline: "Dedicated capacity, PrivateLink / VPC / BYOC, self-hosted EE, and custom SLA.",
    monthlyMinUsd: 2500,
    annualMonthlyEquivUsd: 2500,
    annualTotalUsd: 30000,
    priceLabel: "$30K/yr",
    annualPriceLabel: "$30K/yr",
    billingNote: "Annual contract ($30,000/yr floor; AWS/GCP Marketplace eligible). Security Pack + SLA included.",
    defaultHardCapLabel: "Contract cap + custom alerts",
    seatsLabel: "$0/seat (unlimited builders & viewers)",
    workspacesLabel: "Unlimited workspaces",
    concurrencyLabel: "10,000+ concurrent sandboxes (dedicated/BYOC)",
    maxSessionLabel: "Unlimited persistent sessions",
    maxConcurrentSandboxes: 10000,
    burstConcurrentSandboxes: 10000,
    maxConcurrentGpus: -1,
    maxSessionHours: -1,
    maxSessionSeconds: -1,
    traceRetentionDays: 365,
    gpuConcurrencyLabel: "Custom GPU reservations",
    memoryLabel: "Unlimited Living Memory · BYO KMS · Air-gapped option",
    mcpLabel: "Unlimited + Private MCP Registry & Custom OAuth",
    retentionLabel: "1-year+ retention + BYO S3/GCS + SIEM stream",
    supportLabel: "Dedicated Slack + FDE + 99.95% SLA + private regions",
    cardSummary: "Annual contract, deployed your way.",
    cardFeatures: Object.freeze([
      "10,000+ sandboxes, custom GPUs, unlimited sessions",
      "VPC, BYOC or self-hosted",
      "SAML SSO and HIPAA included",
      "1-year+ trace history · 99.95% SLA",
    ]),
    highlights: Object.freeze([
      "10,000+ concurrent sandboxes · Custom GPUs · unlimited sessions",
      "Security Pack included (SAML SSO, HIPAA BAA, ZDR, SIEM)",
      "Dedicated 10,000+ QPS Gateway · AWS PrivateLink / GCP PSC",
      "VPC / BYOC / Air-Gapped Self-Hosted EE deployment",
      "Dedicated Slack channel + Forward-Deployed Engineer + SLA",
    ]),
  }),
});

export const UNIFIED_PLAN_LIST = Object.freeze([
  UNIFIED_PLANS.developer,
  UNIFIED_PLANS.team,
  UNIFIED_PLANS.business,
  UNIFIED_PLANS.enterprise,
]);

export const SECURITY_PACK_ADDON = Object.freeze({
  key: "security_pack",
  name: "Security Pack",
  eligiblePlan: "business",
  monthlyFeeUsd: 250,
  priceLabel: "+$250/mo",
  tagline: "Optional add-on for Business (included in Enterprise).",
  bullets: Object.freeze([
    "SAML SSO & Custom RBAC roles",
    "HIPAA BAA & cryptographic ZDR attestation",
    "Inline PII/PHI vault masking",
    "Audit-log export & scheduled SIEM / data-lake export",
  ]),
});

// Dedicated Warm Pool add-on (50 warm-pool isolated containers per pack), optional on Team & Business.
// Keeps BURST_PACK_ADDON and WARM_POOL_ADDON exports and API key aliases working while
// accurately reflecting what the pack reserves (50 warm-pool isolated containers, not concurrency slots).
export const BURST_PACK_ADDON = Object.freeze({
  key: "concurrency_burst_pack",
  warmPoolKey: "warm_pools",
  name: "Dedicated Warm Pool (50 warm-pool isolated containers)",
  shortName: "Dedicated Warm Pool",
  eligiblePlans: Object.freeze(["team", "business"]),
  monthlyFeeUsd: 200,
  sandboxesPerPack: 50,
  maxPacks: 20,
  priceLabel: "+$200/mo",
});

export const WARM_POOL_ADDON = BURST_PACK_ADDON;

/**
 * Overlay live backend `data.pricing_v2.plans` onto static UNIFIED_PLANS
 * defaults so backend catalog price and limit updates flow through immediately
 * while preserving static fallback when `pricing_v2` is absent.
 */
export function resolveCatalogPlans(pricingV2) {
  const livePlans = Array.isArray(pricingV2?.plans) ? pricingV2.plans : null;
  if (!livePlans || livePlans.length === 0) {
    return { plansByKey: UNIFIED_PLANS, planList: UNIFIED_PLAN_LIST };
  }

  const byKey = {};
  livePlans.forEach((entry) => {
    if (entry && typeof entry.key === "string") {
      byKey[entry.key] = entry;
    }
  });

  const formatUsdInt = (n) => `$${Number(n).toLocaleString("en-US")}`;
  const formatCount = (n) => Number(n).toLocaleString("en-US");

  const merged = {};
  UNIFIED_PLAN_LIST.forEach((base) => {
    const live = byKey[base.key];
    if (!live) {
      merged[base.key] = base;
      return;
    }
    const monthlyMinUsd =
      live.monthly_usd != null ? Number(live.monthly_usd) : base.monthlyMinUsd;
    const annualTotalUsd =
      live.annual_usd != null ? Number(live.annual_usd) : base.annualTotalUsd;
    const annualMonthlyEquivUsd =
      live.annual_monthly_equivalent_usd != null
        ? Number(live.annual_monthly_equivalent_usd)
        : live.annual_usd != null
          ? Math.round(Number(live.annual_usd) / 12)
          : base.annualMonthlyEquivUsd;
    const maxConcurrentSandboxes =
      live.sandbox_concurrency != null
        ? Number(live.sandbox_concurrency)
        : base.maxConcurrentSandboxes;
    const burstConcurrentSandboxes =
      live.sandbox_elastic_concurrency != null
        ? Number(live.sandbox_elastic_concurrency)
        : base.burstConcurrentSandboxes;
    const maxConcurrentGpus =
      live.gpu_concurrency != null
        ? Number(live.gpu_concurrency)
        : base.maxConcurrentGpus;
    const maxSessionHours =
      live.max_session_hours != null
        ? Number(live.max_session_hours)
        : base.maxSessionHours;
    const traceRetentionDays =
      live.retention?.included_days != null
        ? Number(live.retention.included_days)
        : base.traceRetentionDays;
    const workspaces =
      live.workspaces != null ? Number(live.workspaces) : null;

    let cardSummary = base.cardSummary;
    if (base.key === "team" || base.key === "business") {
      const includedUsd =
        live.usage_minimum_usd != null
          ? Number(live.usage_minimum_usd)
          : monthlyMinUsd;
      cardSummary = `Includes ${formatUsdInt(includedUsd)} of usage. Unlimited members.`;
    }

    let cardFeatures = base.cardFeatures;
    if (base.key === "developer" || base.key === "team" || base.key === "business") {
      const wsBullet =
        workspaces == null
          ? base.cardFeatures[0]
          : workspaces < 0
            ? "Unlimited workspaces"
            : `${formatCount(workspaces)} ${workspaces === 1 ? "workspace" : "workspaces"}`;
      const burstPart =
        burstConcurrentSandboxes && burstConcurrentSandboxes > maxConcurrentSandboxes
          ? ` (burst ${formatCount(burstConcurrentSandboxes)})`
          : "";
      const gpuPart =
        maxConcurrentGpus === 1
          ? "1 GPU"
          : `${formatCount(maxConcurrentGpus)} GPUs`;
      const computeBullet = `${formatCount(maxConcurrentSandboxes)} sandboxes${burstPart}, ${gpuPart}, ${maxSessionHours} h sessions`;
      const retentionBullet = `${traceRetentionDays}-day trace history`;
      cardFeatures = Object.freeze([
        wsBullet,
        computeBullet,
        retentionBullet,
        base.cardFeatures[3],
      ]);
    }

    merged[base.key] = Object.freeze({
      ...base,
      name: live.display_name || base.name,
      monthlyMinUsd,
      annualTotalUsd,
      annualMonthlyEquivUsd,
      maxConcurrentSandboxes,
      burstConcurrentSandboxes,
      maxConcurrentGpus,
      maxSessionHours,
      traceRetentionDays,
      cardSummary,
      cardFeatures,
    });
  });

  const planList = Object.freeze(UNIFIED_PLAN_LIST.map((p) => merged[p.key]));
  return { plansByKey: Object.freeze(merged), planList };
}

/**
 * Overlay live backend `data.pricing_v2.addons` onto static add-on defaults
 * while keeping the truthful Dedicated Warm Pool label.
 */
export function resolveCatalogAddons(pricingV2) {
  const addons = Array.isArray(pricingV2?.addons) ? pricingV2.addons : [];
  const liveSecurity = addons.find((a) => a?.key === "security_pack") || null;
  const liveBurst = addons.find((a) => a?.key === "sandbox_burst") || null;

  const securityMonthlyUsd =
    liveSecurity?.monthly_usd != null
      ? Number(liveSecurity.monthly_usd)
      : SECURITY_PACK_ADDON.monthlyFeeUsd;
  const burstMonthlyUsd =
    liveBurst?.monthly_usd != null
      ? Number(liveBurst.monthly_usd)
      : BURST_PACK_ADDON.monthlyFeeUsd;
  const sandboxesPerPack =
    liveBurst?.sandboxes_per_pack != null
      ? Number(liveBurst.sandboxes_per_pack)
      : pricingV2?.burst_pack_sandboxes != null
        ? Number(pricingV2.burst_pack_sandboxes)
        : BURST_PACK_ADDON.sandboxesPerPack;
  const maxPacks =
    liveBurst?.max_quantity != null
      ? Number(liveBurst.max_quantity)
      : BURST_PACK_ADDON.maxPacks;

  const liveSecurityFeatures = Array.isArray(liveSecurity?.features)
    ? liveSecurity.features
    : [];
  const includesIpAllowlist = liveSecurityFeatures.includes("ip_allowlist");
  const securityBullets = includesIpAllowlist
    ? Object.freeze([
        "SAML SSO & Custom RBAC roles",
        "HIPAA BAA & cryptographic ZDR attestation",
        "Inline PII/PHI vault masking & IP allow-list",
        "Audit-log export & scheduled SIEM / data-lake export",
      ])
    : SECURITY_PACK_ADDON.bullets;

  return {
    securityPack: Object.freeze({
      ...SECURITY_PACK_ADDON,
      monthlyFeeUsd: securityMonthlyUsd,
      priceLabel: `+$${securityMonthlyUsd.toLocaleString("en-US")}/mo`,
      includesIpAllowlist,
      bullets: securityBullets,
    }),
    burstPack: Object.freeze({
      ...BURST_PACK_ADDON,
      name: `Dedicated Warm Pool (${sandboxesPerPack} warm-pool isolated containers)`,
      monthlyFeeUsd: burstMonthlyUsd,
      sandboxesPerPack,
      maxPacks,
      priceLabel: `+$${burstMonthlyUsd.toLocaleString("en-US")}/mo`,
    }),
  };
}

// Preserved exports mapped strictly to Unified Master Pricing V2 (zero legacy $99 / $100+$10/mo).
export const HOSTED_SANDBOX_PLANS = UNIFIED_PLANS;
export const HOSTED_SANDBOX_PLAN_LIST = UNIFIED_PLAN_LIST;
export const HOSTED_SANDBOX_ENTERPRISE_PLAN = UNIFIED_PLANS.enterprise;

export const HOSTED_SANDBOX_DIMENSIONS = Object.freeze([
  Object.freeze({
    key: "cpu",
    label: "Sandbox & Deployment CPU",
    rateDisplay: "$0.048 / vCPU-hour",
    perSecondDisplay: "$0.00001333 / vCPU-s",
    allowanceDisplay: "Active-only ($0 paused / approval-wait) · covered by signup credits or plan minimum",
  }),
  Object.freeze({
    key: "ram",
    label: "Sandbox & Deployment RAM",
    rateDisplay: "$0.015 / GiB-hour",
    perSecondDisplay: "$0.00000417 / GiB-s",
    allowanceDisplay: "Active-only ($0.156/hr for 2 vCPU / 4 GiB) · $0 paused",
  }),
  Object.freeze({
    key: "egress",
    label: "Outbound Egress",
    rateDisplay: "$0.12 / GB ($0.16 premium)",
    perSecondDisplay: null,
    allowanceDisplay: "1 GB Dev · 10 GB Team · 100 GB Business / mo free",
  }),
  Object.freeze({
    key: "storage",
    label: "Persistent Volumes & Kept Files",
    rateDisplay: "$0.13 / GB-mo Vol · $0.10 / GB-mo Kept Files",
    perSecondDisplay: null,
    allowanceDisplay: "First 5 GB volumes + 1 GB Kept Files (datasets/KB/prompts) free",
  }),
]);

export const HOSTED_SANDBOX_EXTRA_DIMENSIONS = Object.freeze([
  Object.freeze({
    key: "snapshot",
    label: "Cold Snapshots & Checkpoints",
    rateDisplay: "$0.05 / GB-month",
    perSecondDisplay: null,
    allowanceDisplay: "First 5 GB free · $0 snapshot creation fee",
  }),
  Object.freeze({
    key: "idle",
    label: "Paused / Hibernated / Approval-Wait",
    rateDisplay: "$0.00 / hour",
    perSecondDisplay: "$0.000000 / s",
    allowanceDisplay: "Auto-hibernate stops CPU, RAM & GPU billing immediately; infra errors bill $0.00",
  }),
]);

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

export const DEPLOYMENT_AND_STATE_RATES = Object.freeze({
  deploymentCpuUsdPerVcpuHour: 0.048,
  deploymentRamUsdPerGibHour: 0.015,
  deploymentRunSurchargeUsd: 0,
  seatPriceUsdMonthly: 0,
  managedMemoryUsdPerGbMonth: 0.15,
  managedMemoryFreeGbPerMonth: 1,
  managedMemoryRecallUsd: 0,
  managedMemoryTextIngestPer1MTokens: 1.5,
  managedMemoryMultimodalIngestPer1MTokens: 3.0,
  managedMemoryDreamingPer1MTokens: 0.5,
  managedPostgresComputeUsdPerCuHour: 0.096,
  managedPostgresFreeCuHoursPerMonth: 50,
  managedPostgresStorageUsdPerGbMonth: 0.25,
  managedPostgresFreeStorageGb: 1,
  managedKvUsdPer100kCommands: 0.15,
  managedKvFreeCommandsPerMonth: 500_000,
  managedKvStorageUsdPerGbMonth: 0.2,
  managedKvFreeStorageGb: 0.25,
  objectStorageUsdPerGbMonth: 0.02,
  objectStorageFreeGb: 5,
  gatewayByokMarkupPct: 0,
  gatewayManagedMarkupPct: 0,
  gatewayRequestFeeUsd: 0,
  gatewayRawLogsUsdPerGb: 0.5,
  gatewayIndexedLogsUsdPerGb: 1.0,
  gatewayProtectPer1kChecks: 0.6,
  gatewaySemanticCachePer100kHits: 1.0,
  gatewayAutoRouterPer100kDecisions: 0.5,
  mcpByoUsdPer1kCalls: 0.24,
  mcpManagedOauthUsdPer1kCalls: 1.5,
  mcpTriggersUsdPer1k: 0.15,
  observeUsdPerGb: 1.0,
  evalChecksCreditsPer1k: 0.5,
  evalJudgeCreditsPer1k: 1.0,
  voiceSimTeamUsdPerMin: 0.25,
  voiceSimBusinessUsdPerMin: 0.2,
});

export const DEPLOYMENT_STATE_DIMENSIONS = Object.freeze([
  Object.freeze({
    key: "gateway_core",
    label: "AI Gateway (0% Model Markup & Optional Logs)",
    rateDisplay: "0.0% markup · $0/req unlogged · Logs: $0.50/GB raw / $1.00/GB indexed",
    allowanceDisplay: "Log Storage toggle OFF = $0 ZDR · Protect AI $0.60/1K · Semantic Cache $1/100K · Auto-Router $0.50/100K",
  }),
  Object.freeze({
    key: "mcp_connectors",
    label: "Connectors & Managed MCP",
    rateDisplay: "$0.24 / 1K BYO MCP · $1.50 / 1K Managed OAuth · $0.15 / 1K triggers",
    allowanceDisplay: "20K free calls/mo Dev (100K Team+) · $0 auth event fee · 0% markup on 3rd-party paid tools",
  }),
  Object.freeze({
    key: "living_memory",
    label: "Agent memory",
    rateDisplay: "$0.00 recalls · $0.15 / GB-mo · $1.50 / 1M text · $3.00 / 1M multimodal",
    allowanceDisplay: "1 / 5 / 25 GB included · $0 BYOK writes · consolidation $0.50/1M ($0 BYOK) · memory graph view free on all plans",
  }),
  Object.freeze({
    key: "observe_evals",
    label: "Observe & Evaluations",
    rateDisplay: "Observe $1.00 → $0.50 / GB · Checks $0.50 / 1K · Judge $1.00 → $0.75 / 1K",
    allowanceDisplay: "1 GB/mo free Observe (no per-event tariff) · Local SDK evals $0 · Error Feed $20/1K traces",
  }),
  Object.freeze({
    key: "simulate_voice",
    label: "Simulate & Voice Agents",
    rateDisplay: "Voice $0.25/min (Dev/Team) · $0.20/min (Business) — all AI included",
    allowanceDisplay: "Per-second billing (10s min) · Real-call import scoring $0.02/min · Text Sim & Epochs: compute + model + evals",
  }),
  Object.freeze({
    key: "omega_console",
    label: "Omega Console & Cloud Deployments",
    rateDisplay: "Console: model at provider list ($0 BYOK) + active compute · Deploy: $0/run",
    allowanceDisplay:
      "$0/seat · $0 idle · 100K/1M/10M free edge reqs/mo then $0.40/1M · Warm 0.5c/1G ~$28/mo vs Mastra $100/mo · LangSmith $380/mo",
  }),
  Object.freeze({
    key: "managed_postgres",
    label: "Managed PostgreSQL, Redis/KV & Object Store",
    rateDisplay: "PG $0.096/CU-h + $0.25/GB · KV $0.15/100K + $0.20/GB · Object $0.02/GB",
    allowanceDisplay: "50 CU-h + 1 GB PG, 500K + 256 MB KV, 5 GB Object free · $0 for BYO databases",
  }),
]);

export const COMPETITOR_PRICING_BENCHMARKS = Object.freeze({
  checkedAt: "2026-12-08",
  omega: Object.freeze({
    name: "Omega (Future AGI)",
    cpuUsdPerVcpuHour: 0.048,
    ramUsdPerGibHour: 0.015,
    referenceContainerHourUsd: 0.156,
    seatUsdMonthly: 0,
  }),
  vercel: Object.freeze({
    name: "Vercel Sandbox / Fluid Compute",
    cpuUsdPerVcpuHour: 0.128,
    ramUsdPerGibHour: 0.0212,
    referenceContainerHourUsd: 0.3408,
    seatUsdMonthly: 20,
    snapshotUsdPerGbMonth: 0.08,
  }),
  modal: Object.freeze({
    name: "Modal Sandboxes",
    cpuUsdPerVcpuHour: 0.0707,
    ramUsdPerGibHour: 0.024,
    referenceContainerHourUsd: 0.2374,
    seatUsdMonthly: 0,
  }),
  e2b: Object.freeze({
    name: "E2B / Daytona",
    cpuUsdPerVcpuHour: 0.0504,
    ramUsdPerGibHour: 0.0162,
    referenceContainerHourUsd: 0.1656,
    proBaseMonthlyUsd: 150,
  }),
  daytona: Object.freeze({
    name: "Daytona",
    cpuUsdPerVcpuHour: 0.0504,
    ramUsdPerGibHour: 0.0162,
    referenceContainerHourUsd: 0.1656,
    h100UsdPerHour: 4.29,
  }),
  langsmith: Object.freeze({
    name: "LangSmith + LangGraph Platform",
    plusSeatUsdMonthly: 39,
  }),
});

export const WHY_OMEGA_PILLARS = Object.freeze([
  Object.freeze({
    key: "cost",
    title: "Active-only Sandboxes & GPUs ($0 idle)",
    detail:
      "$0.048/vCPU-hr + $0.015/GiB-hr ($0.156/hr for 2 vCPU / 4 GiB) + 9 GPU tiers (T4 $0.50 → B200 $6.49). Paused sandboxes and approval-wait bill $0.00.",
  }),
  Object.freeze({
    key: "gateway",
    title: "0% Model Markup & Managed MCP",
    detail:
      "0.0% markup on Managed & BYOK model traffic, $0/req unlogged proxy, optional Log Storage toggle ($0.50/GB raw / $1.00/GB indexed), and $0.24/1K BYO MCP.",
  }),
  Object.freeze({
    key: "memory",
    title: "Living Memory (BAR-Mem v4) with $0 Recalls",
    detail:
      "Sub-100ms Zero-Vector Recalls at $0.00, $0.15/GB-mo storage (1/5/25 GB included), $1.50/1M text ingest, and Graph Explorer UI free on every plan.",
  }),
]);

export const HOSTED_SANDBOX_COPY = Object.freeze({
  sectionTitle: "Active-Only Sandboxes, GPUs & Full-Stack Platform Rates",
  sectionDescription:
    "One unified credit wallet (1 credit = $1 USD) across Future AGI & Omega surfaces. Eligible usage draws directly from your Team ($29/mo) or Business ($150/mo) minimum; AI Gateway 0%-markup model credits sit outside the minimum.",
  plansHeading: "Unified platform plans",
  ratesHeading: "Active-only sandbox & storage rates",
  gpuHeading: "On-demand GPU rates (9 tiers · T4 to B200)",
  deploymentsHeading: "AI Gateway, MCP, Living Memory, Observe, Evals, Voice & Console",
  deploymentsDescription:
    "Billed transparently in credits (1 credit = $1) with $0/seat across all plans, $0 approval-wait, $0 Zero-Vector Memory recalls, and 0% model markup on AI Gateway.",
  calculatorHeading: "Interactive monthly cost & TCO savings calculator",
});

function nonNegative(value) {
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : 0;
}

function roundUsd(value) {
  return Math.round((value + Number.EPSILON) * 1_000_000) / 1_000_000;
}

function roundUsd2(value) {
  if (!Number.isFinite(value) || value <= 0) return 0;
  return Math.round((value + Number.EPSILON) * 100) / 100;
}

function savingsPct(omegaUsd, competitorUsd) {
  if (!Number.isFinite(competitorUsd) || competitorUsd <= 0) return 0;
  return Math.max(0, Math.round(((competitorUsd - omegaUsd) / competitorUsd) * 1000) / 10);
}

/**
 * Monthly free outbound egress allowance (GB) for the given Unified V2 plan.
 */
export function getEgressFreeGbForPlan(plan = "developer") {
  const key = typeof plan === "string" ? plan.trim().toLowerCase() : "developer";
  if (key === "business" || key === "enterprise") {
    return HOSTED_SANDBOX_RATES.egressFreeGbPerMonth.business;
  }
  if (key === "team") {
    return HOSTED_SANDBOX_RATES.egressFreeGbPerMonth.team;
  }
  return HOSTED_SANDBOX_RATES.egressFreeGbPerMonth.developer;
}

/**
 * Calculate metered hosted sandbox spend in USD after monthly free allowances.
 */
export function calculateHostedSandboxCost({
  vcpuHours = 0,
  gibHours = 0,
  egressGb = 0,
  storageGbMonths = 0,
  plan = "developer",
} = {}) {
  const cpuUsd = roundUsd(
    nonNegative(vcpuHours) * HOSTED_SANDBOX_RATES.cpuUsdPerVcpuHour,
  );
  const ramUsd = roundUsd(
    nonNegative(gibHours) * HOSTED_SANDBOX_RATES.ramUsdPerGibHour,
  );
  const billableEgress = Math.max(
    0,
    nonNegative(egressGb) - getEgressFreeGbForPlan(plan),
  );
  const egressUsd = roundUsd(
    billableEgress * HOSTED_SANDBOX_RATES.egressUsdPerGb,
  );
  const billableStorage = Math.max(
    0,
    nonNegative(storageGbMonths) - HOSTED_SANDBOX_RATES.storageFreeGb,
  );
  const storageUsd = roundUsd(
    billableStorage * HOSTED_SANDBOX_RATES.storageUsdPerGbMonth,
  );
  return {
    cpuUsd,
    ramUsd,
    egressUsd,
    storageUsd,
    totalUsd: roundUsd(cpuUsd + ramUsd + egressUsd + storageUsd),
  };
}

/**
 * Estimate hourly compute USD for a container shape (vCPUs + memory in MiB).
 */
export function estimateSandboxSizeHourlyUsd(cpus, memoryMb) {
  const gib = nonNegative(memoryMb) / 1024;
  return roundUsd(
    nonNegative(cpus) * HOSTED_SANDBOX_RATES.cpuUsdPerVcpuHour +
      gib * HOSTED_SANDBOX_RATES.ramUsdPerGibHour,
  );
}

/**
 * Calculate full-stack monthly Omega cost (Sandboxes + GPUs + Snapshots +
 * Deployments + Living Memory / Postgres / Redis-KV / Object Store) and side-by-side
 * compute & seat comparison against Vercel, Modal, E2B/Daytona, and LangSmith.
 */
export function calculateFullStackEstimate({
  sandboxVcpuHours = 0,
  sandboxGibHours = 0,
  egressGb = 0,
  storageGbMonths = 0,
  snapshotGbMonths = 0,
  gpuTierId = "none",
  gpuHours = 0,
  paused = false,
  deploymentVcpuHours = 0,
  deploymentGibHours = 0,
  managedMemoryGb = 0,
  managedPostgresCuHours = 0,
  managedPostgresStorageGb = 0,
  managedKvCommandsK = 0,
  managedKvStorageGb = 0,
  objectStorageGb = 0,
  teamSeats = 0,
  plan = "developer",
} = {}) {
  const activeSandboxVcpu = paused ? 0 : nonNegative(sandboxVcpuHours);
  const activeSandboxGib = paused ? 0 : nonNegative(sandboxGibHours);
  const baseSandbox = calculateHostedSandboxCost({
    vcpuHours: activeSandboxVcpu,
    gibHours: activeSandboxGib,
    egressGb,
    storageGbMonths,
    plan,
  });

  const billableSnapshots = Math.max(
    0,
    nonNegative(snapshotGbMonths) - HOSTED_SANDBOX_RATES.snapshotFreeGb,
  );
  const snapshotUsd = roundUsd(
    billableSnapshots * HOSTED_SANDBOX_RATES.snapshotUsdPerGbMonth,
  );

  const gpuTier = SANDBOX_GPU_TIERS.find((g) => g.id === gpuTierId) || null;
  const activeGpuHours = paused || !gpuTier ? 0 : nonNegative(gpuHours);
  const gpuUsd = roundUsd(
    gpuTier ? activeGpuHours * gpuTier.usdPerGpuHour : 0,
  );

  const activeDeployVcpu = paused ? 0 : nonNegative(deploymentVcpuHours);
  const activeDeployGib = paused ? 0 : nonNegative(deploymentGibHours);
  const deploymentComputeUsd = roundUsd(
    activeDeployVcpu * DEPLOYMENT_AND_STATE_RATES.deploymentCpuUsdPerVcpuHour +
      activeDeployGib * DEPLOYMENT_AND_STATE_RATES.deploymentRamUsdPerGibHour,
  );

  const memoryUsd = roundUsd(
    Math.max(
      0,
      nonNegative(managedMemoryGb) -
        DEPLOYMENT_AND_STATE_RATES.managedMemoryFreeGbPerMonth,
    ) * DEPLOYMENT_AND_STATE_RATES.managedMemoryUsdPerGbMonth,
  );
  const postgresComputeUsd = roundUsd(
    Math.max(
      0,
      nonNegative(managedPostgresCuHours) -
        DEPLOYMENT_AND_STATE_RATES.managedPostgresFreeCuHoursPerMonth,
    ) * DEPLOYMENT_AND_STATE_RATES.managedPostgresComputeUsdPerCuHour,
  );
  const postgresStorageUsd = roundUsd(
    Math.max(
      0,
      nonNegative(managedPostgresStorageGb) -
        DEPLOYMENT_AND_STATE_RATES.managedPostgresFreeStorageGb,
    ) * DEPLOYMENT_AND_STATE_RATES.managedPostgresStorageUsdPerGbMonth,
  );
  const kvCommands = nonNegative(managedKvCommandsK) * 1000;
  const kvCommandsUsd = roundUsd(
    (Math.max(
      0,
      kvCommands - DEPLOYMENT_AND_STATE_RATES.managedKvFreeCommandsPerMonth,
    ) /
      100_000) *
      DEPLOYMENT_AND_STATE_RATES.managedKvUsdPer100kCommands,
  );
  const kvStorageUsd = roundUsd(
    Math.max(
      0,
      nonNegative(managedKvStorageGb) -
        DEPLOYMENT_AND_STATE_RATES.managedKvFreeStorageGb,
    ) * DEPLOYMENT_AND_STATE_RATES.managedKvStorageUsdPerGbMonth,
  );
  const objectStorageUsd = roundUsd(
    Math.max(
      0,
      nonNegative(objectStorageGb) -
        DEPLOYMENT_AND_STATE_RATES.objectStorageFreeGb,
    ) * DEPLOYMENT_AND_STATE_RATES.objectStorageUsdPerGbMonth,
  );

  const stateLayerUsd = roundUsd(
    memoryUsd +
      postgresComputeUsd +
      postgresStorageUsd +
      kvCommandsUsd +
      kvStorageUsd +
      objectStorageUsd,
  );
  const totalUsd = roundUsd(
    baseSandbox.totalUsd +
      snapshotUsd +
      gpuUsd +
      deploymentComputeUsd +
      stateLayerUsd,
  );

  const totalCpuH = activeSandboxVcpu + activeDeployVcpu;
  const totalGibH = activeSandboxGib + activeDeployGib;
  const omegaComputeUsd = roundUsd(
    baseSandbox.cpuUsd + baseSandbox.ramUsd + gpuUsd + deploymentComputeUsd,
  );
  const gpuModalUsd = gpuTier
    ? activeGpuHours * gpuTier.modalReferenceUsdPerGpuHour
    : 0;
  const vercelComputeUsd = roundUsd2(
    totalCpuH * COMPETITOR_PRICING_BENCHMARKS.vercel.cpuUsdPerVcpuHour +
      totalGibH * COMPETITOR_PRICING_BENCHMARKS.vercel.ramUsdPerGibHour +
      gpuModalUsd,
  );
  const modalComputeUsd = roundUsd2(
    totalCpuH * COMPETITOR_PRICING_BENCHMARKS.modal.cpuUsdPerVcpuHour +
      totalGibH * COMPETITOR_PRICING_BENCHMARKS.modal.ramUsdPerGibHour +
      gpuModalUsd,
  );
  const e2bDaytonaComputeUsd = roundUsd2(
    totalCpuH * COMPETITOR_PRICING_BENCHMARKS.e2b.cpuUsdPerVcpuHour +
      totalGibH * COMPETITOR_PRICING_BENCHMARKS.e2b.ramUsdPerGibHour +
      gpuModalUsd,
  );
  const seats = Math.floor(nonNegative(teamSeats));
  const langsmithSeatCostUsd = roundUsd2(
    seats * COMPETITOR_PRICING_BENCHMARKS.langsmith.plusSeatUsdMonthly,
  );
  const vercelSeatCostUsd = roundUsd2(
    seats * COMPETITOR_PRICING_BENCHMARKS.vercel.seatUsdMonthly,
  );

  return {
    sandboxUsd: roundUsd(baseSandbox.totalUsd + snapshotUsd),
    gpuUsd,
    deploymentComputeUsd,
    stateLayerUsd,
    totalUsd,
    comparison: {
      vercelComputeUsd,
      modalComputeUsd,
      e2bDaytonaComputeUsd,
      langsmithSeatCostUsd,
      vercelSeatCostUsd,
      savingsVsVercelPct: savingsPct(omegaComputeUsd, vercelComputeUsd),
      savingsVsModalPct: savingsPct(omegaComputeUsd, modalComputeUsd),
      savingsVsE2bPct: savingsPct(omegaComputeUsd, e2bDaytonaComputeUsd),
    },
  };
}

// ── Monthly Spend Estimator (pure client-side math) ─────────────────────────

export const GATEWAY_LOG_MODES = Object.freeze([
  Object.freeze({ id: "off", label: "ZDR off", usdPerGb: 0, caption: "$0 · zero-data-retention passthrough" }),
  Object.freeze({ id: "raw", label: "Raw logs", usdPerGb: 0.5, caption: "$0.50 / GB raw gateway logs" }),
  Object.freeze({ id: "indexed", label: "Indexed", usdPerGb: 1.0, caption: "$1.00 / GB full Observe trace + eval index" }),
]);

export const MCP_MODES = Object.freeze([
  Object.freeze({ id: "byo", label: "BYO / custom", usdPer1k: 0.24, caption: "$0.24 / 1K calls" }),
  Object.freeze({ id: "managed", label: "Managed OAuth", usdPer1k: 1.5, caption: "$1.50 / 1K calls · $0 auth events" }),
]);

export const ESTIMATOR_ASSUMPTIONS = Object.freeze({
  gibPerVcpu: 2,
  mcpFreeCallsKTeamPlus: 100,
  memoryTextIngestUsdPer1MTokens: 1.5,
  enterpriseMonthlyFloorUsd: 2500,
});

export const ESTIMATOR_DEFAULTS = Object.freeze({
  vcpuHours: 150,
  gpuTierId: "none",
  gpuHours: 0,
  logMode: "raw",
  logGb: 4,
  mcpMode: "byo",
  mcpCallsK: 120,
  memoryIngestMTokens: 2,
});

function cents(value) {
  return roundUsd2(value);
}

/**
 * Estimate a month of eligible platform usage at Unified V2 list rates and
 * recommend the cheapest plan whose usage minimum covers it.
 *
 * - Compute: active vCPU-hours × $0.048 + (vCPU-hours × 2 GiB) × $0.015.
 *   Paused / hibernated / approval-wait time is $0 and is not entered here.
 * - GPU: active GPU-hours × tier rate (T4 $0.50 → B200 $6.49).
 * - Gateway logs: GB × $0 (ZDR off) / $0.50 (raw) / $1.00 (indexed).
 * - MCP: calls above the 100K/mo Team+ allowance × $0.24 (BYO) or $1.50
 *   (Managed OAuth) per 1K.
 * - Living Memory: managed text ingest at $1.50 / 1M tokens ($0 recalls).
 *
 * Minimums are floors that usage draws down 100% (never fees on top), so a
 * plan costs max(minimum, usage). Team wins until usage reaches Business's
 * minimum; Enterprise is suggested once usage reaches the $30K/yr floor.
 */
export function estimateMonthlySpend({
  vcpuHours = 0,
  gpuTierId = "none",
  gpuHours = 0,
  logMode = "off",
  logGb = 0,
  mcpMode = "byo",
  mcpCallsK = 0,
  memoryIngestMTokens = 0,
  annual = false,
} = {}) {
  const vcpuH = nonNegative(vcpuHours);
  const gibH = vcpuH * ESTIMATOR_ASSUMPTIONS.gibPerVcpu;
  const cpuUsd = cents(vcpuH * HOSTED_SANDBOX_RATES.cpuUsdPerVcpuHour);
  const ramUsd = cents(gibH * HOSTED_SANDBOX_RATES.ramUsdPerGibHour);
  const computeUsd = cents(cpuUsd + ramUsd);

  const gpuTier = SANDBOX_GPU_TIERS.find((g) => g.id === gpuTierId) || null;
  const gpuUsd = gpuTier ? cents(nonNegative(gpuHours) * gpuTier.usdPerGpuHour) : 0;

  const log = GATEWAY_LOG_MODES.find((m) => m.id === logMode) || GATEWAY_LOG_MODES[0];
  const logsUsd = cents(nonNegative(logGb) * log.usdPerGb);

  const mcp = MCP_MODES.find((m) => m.id === mcpMode) || MCP_MODES[0];
  const billableMcpK = Math.max(
    0,
    nonNegative(mcpCallsK) - ESTIMATOR_ASSUMPTIONS.mcpFreeCallsKTeamPlus,
  );
  const mcpUsd = cents(billableMcpK * mcp.usdPer1k);

  const memoryUsd = cents(
    nonNegative(memoryIngestMTokens) *
      ESTIMATOR_ASSUMPTIONS.memoryTextIngestUsdPer1MTokens,
  );

  const totalUsd = cents(computeUsd + gpuUsd + logsUsd + mcpUsd + memoryUsd);

  const teamMin = annual
    ? UNIFIED_PLANS.team.annualMonthlyEquivUsd
    : UNIFIED_PLANS.team.monthlyMinUsd;
  const businessMin = annual
    ? UNIFIED_PLANS.business.annualMonthlyEquivUsd
    : UNIFIED_PLANS.business.monthlyMinUsd;

  let recommendedPlanKey;
  let planMinimumUsd;
  if (totalUsd <= 0) {
    recommendedPlanKey = "developer";
    planMinimumUsd = 0;
  } else if (totalUsd >= ESTIMATOR_ASSUMPTIONS.enterpriseMonthlyFloorUsd) {
    recommendedPlanKey = "enterprise";
    planMinimumUsd = ESTIMATOR_ASSUMPTIONS.enterpriseMonthlyFloorUsd;
  } else if (totalUsd >= businessMin) {
    recommendedPlanKey = "business";
    planMinimumUsd = businessMin;
  } else {
    recommendedPlanKey = "team";
    planMinimumUsd = teamMin;
  }

  const billedUsd = cents(Math.max(planMinimumUsd, totalUsd));
  return {
    lines: { cpuUsd, ramUsd, computeUsd, gpuUsd, logsUsd, mcpUsd, memoryUsd },
    gibHours: gibH,
    billableMcpK,
    totalUsd,
    recommendedPlanKey,
    planMinimumUsd,
    billedUsd,
    coveredByMinimum: totalUsd <= planMinimumUsd,
    headroomUsd: cents(Math.max(0, planMinimumUsd - totalUsd)),
    overMinimumUsd: cents(Math.max(0, totalUsd - planMinimumUsd)),
  };
}

// ── Rate card tabs ──────────────────────────────────────────────────────────

export const RATE_CARD_TABS = Object.freeze([
  Object.freeze({ key: "sandboxes", label: "Sandboxes & GPUs" }),
  Object.freeze({ key: "gateway", label: "AI Gateway & MCP" }),
  Object.freeze({ key: "memory", label: "Agent memory" }),
  Object.freeze({ key: "observe", label: "Observe, Evals, Voice & Console" }),
]);

export const CONCURRENCY_LADDER = Object.freeze([
  Object.freeze({ key: "developer", name: "Developer", concurrent: "20", session: "1h", note: "1 GPU · 14d retention · $0 slot fee" }),
  Object.freeze({ key: "team", name: "Team", concurrent: "100 (burst 250)", session: "8h", note: "8 GPUs · $0 burst fee · optional +$200/mo Dedicated Warm Pool" }),
  Object.freeze({ key: "business", name: "Business", concurrent: "1,000 (burst 2,500)", session: "24h", note: "32 GPUs · $0 burst fee · optional +$200/mo Dedicated Warm Pool" }),
  Object.freeze({ key: "enterprise", name: "Enterprise", concurrent: "10,000+", session: "Unlimited", note: "Custom GPUs · Dedicated pool / BYOC" }),
]);

export const GATEWAY_RATE_ROWS = Object.freeze([
  Object.freeze({ label: "Model markup (BYOK & Managed)", rate: "0.0%", note: "Provider list price · outside the plan minimum" }),
  Object.freeze({ label: "Gateway routing", rate: "$0 / req", note: "Unlogged passthrough · 1-line base_url swap" }),
  Object.freeze({ label: "Log storage · ZDR off", rate: "$0", note: "Aggregate counters only" }),
  Object.freeze({ label: "Raw gateway logs", rate: "$0.50 / GB", note: "14d Dev · 30d Team · 90d Business" }),
  Object.freeze({ label: "Full Observe trace + eval index", rate: "$1.00 / GB", note: "Extended retention $0.20 / GB-mo" }),
  Object.freeze({ label: "Protect AI guardrails", rate: "$0.60 / 1K", note: "$0.40 / 1K above 10M/mo · rule/regex/JSON $0" }),
  Object.freeze({ label: "Semantic cache hits", rate: "$1.00 / 100K", note: "Exact & provider prompt cache $0" }),
  Object.freeze({ label: "Smart auto-router", rate: "$0.50 / 100K", note: "Routed decisions" }),
]);

export const MCP_RATE_ROWS = Object.freeze([
  Object.freeze({ label: "BYO / custom MCP calls", rate: "$0.24 / 1K", note: "Standard BYO MCP execution rate" }),
  Object.freeze({ label: "Managed OAuth connectors", rate: "$1.50 / 1K", note: "$0 auth events · transparent metered execution" }),
  Object.freeze({ label: "Webhook & event triggers", rate: "$0.15 / 1K", note: "50K free / mo" }),
  Object.freeze({ label: "Free tool calls", rate: "100K / mo", note: "Team+ (25K managed) · Developer 20K (5K managed)" }),
  Object.freeze({ label: "3rd-party paid tools", rate: "0% markup", note: "Upstream list price + $0.24 / 1K execution" }),
]);

export const MEMORY_RATE_ROWS = Object.freeze([
  Object.freeze({ label: "Memory recalls", rate: "$0.00", note: "Unlimited · 20 / 100 / 500 RPS by plan" }),
  Object.freeze({ label: "Active memory storage", rate: "$0.15 / GB-mo", note: "1 / 5 / 25 GB included" }),
  Object.freeze({ label: "Managed text extraction & graph", rate: "$1.50 / 1M", note: "Tokens · or $0.50 / 1K episodes" }),
  Object.freeze({ label: "Multimodal vault ingest", rate: "$3.00 / 1M", note: "PDF, image, audio, video tokens" }),
  Object.freeze({ label: "Memory consolidation", rate: "$0.50 / 1M", note: "Team+ · $0 on BYOK" }),
  Object.freeze({ label: "BYOK / direct writes", rate: "$0", note: "No platform fee" }),
  Object.freeze({ label: "Memory graph view", rate: "Free", note: "Every plan, including Developer" }),
]);

export const MEMORY_COMPETITOR_COLUMNS = Object.freeze(["Omega", "Mem0", "Zep", "Supermemory"]);

export const MEMORY_COMPETITOR_GRID = Object.freeze([
  Object.freeze({ label: "Recall / search", values: Object.freeze(["$0.00", "Metered per retrieval", "$0", "$5 / 1M searches"]) }),
  Object.freeze({ label: "Text ingest", values: Object.freeze(["$1.50 / 1M tokens", "Metered per add", "$25 / 10K credits (350 B)", "$5 / 1M tokens"]) }),
  Object.freeze({ label: "Multimodal ingest", values: Object.freeze(["$3.00 / 1M tokens", "Basic anchoring", "Text / JSON only", "$10 / 1M tokens"]) }),
  Object.freeze({ label: "Graph view", values: Object.freeze(["All plans", "$249/mo Pro", "Graph API", "No bi-temporal graph"]) }),
  Object.freeze({ label: "Consolidation", values: Object.freeze(["Team $29+", "$249/mo Pro", "Limited", "Limited"]) }),
  Object.freeze({ label: "Seat fee", values: Object.freeze(["$0 / seat", "Plan-gated", "Plan-gated", "3 seats on Pro"]) }),
]);

export const OBSERVE_RATE_ROWS = Object.freeze([
  Object.freeze({ label: "Observe ingest", rate: "$1.00 → $0.50 / GB", note: "$0.75 above 1 TB · $0.50 above 10 TB · 1 GB/mo free" }),
  Object.freeze({ label: "Extended trace retention", rate: "$0.20 / GB-mo", note: "Team 30→90d · Business 90d→1yr at $0.20" }),
  Object.freeze({ label: "Evals · code & rule checks", rate: "$0.50 / 1K", note: "Local SDK evals $0" }),
  Object.freeze({ label: "Evals · Judge & Turing Flash", rate: "$1.00 / 1K", note: "$0.75 / 1K above 1M/mo" }),
  Object.freeze({ label: "Error Feed", rate: "$20 / 1K traces", note: "Traces analyzed" }),
  Object.freeze({ label: "Voice simulation", rate: "$0.25 / $0.20 per min", note: "Dev & Team / Business · all AI included" }),
  Object.freeze({ label: "Real-call import scoring", rate: "$0.02 / min", note: "Per-second billing, 10s minimum" }),
  Object.freeze({ label: "Omega Console", rate: "Provider list", note: "$0 markup on managed & BYOK · $0 approval wait · no seat fee" }),
  Object.freeze({
    label: "Cloud Deployments",
    rate: "$0 / run",
    note: "Active compute only ($0 idle) · 100K/1M/10M free edge reqs/mo, then $0.40/1M · Warm 0.5c/1G ~$28/mo vs Mastra $100/mo · LangSmith $380/mo",
  }),
  Object.freeze({ label: "Managed Postgres · KV · Object", rate: "$0.096 / CU-h", note: "KV $0.15 / 100K · Object $0.02 / GB-mo · BYO $0" }),
]);
