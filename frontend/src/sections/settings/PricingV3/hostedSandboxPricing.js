/**
 * Unified Master Pricing V2 — Single Source of Truth across Future AGI & Omega.
 *
 * - Single 4-plan $0/seat ladder: Developer ($0), Team ($29/mo min, $26/mo yr),
 *   Business ($150/mo min, $135/mo yr, optional $250/mo Security Pack),
 *   Enterprise (Custom).
 * - One-time credits only: 10 credits ($10) at signup + 10 ($10) on card verify
 *   (1 credit = $1; zero recurring monthly credit grants).
 * - Active-only Standard and Performance sandboxes (separate deployment rates;
 *   $0 paused/hibernated/approval-wait) + 9 GPU tiers (T4 $0.50 -> B200 $6.49).
 * - AI Gateway 0.0% model markup + optional Log Storage toggle + Managed MCP.
 * - Living Memory: $0.00 Zero-Vector Recalls, $0.15/GB-mo, $1.50/1M ingest.
 */

import {
  resolveOneTimeCreditTerms,
  resolvePlanIntervalQuote,
} from "./pricingV2Catalog";

import {
  COMPUTE_DIMENSIONS,
  SANDBOX_COMPUTE_TIERS,
  sandboxComputeTier,
} from "./sandboxCompute";

export { SANDBOX_COMPUTE_TIERS };

export const HOSTED_SANDBOX_RATES = Object.freeze({
  ...SANDBOX_COMPUTE_TIERS.standard,
  egressUsdPerGb: 0.09,
  egressPremiumUsdPerGb: 0.16,
  egressFreeGbDev: 1,
  egressFreeGbTeam: 10,
  egressFreeGbBusiness: 100,
  egressFreeGbPerMonth: Object.freeze({
    developer: 1,
    team: 10,
    business: 100,
  }),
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

export const UNIFIED_PLANS = Object.freeze({
  developer: Object.freeze({
    key: "developer",
    name: "Developer",
    tagline:
      "Build and ship with core Observe, Evals, Sandboxes, Memory, and AI Gateway.",
    monthlyMinUsd: 0,
    annualMonthlyEquivUsd: 0,
    annualTotalUsd: 0,
    priceLabel: "$0",
    annualPriceLabel: "$0",
    billingNote:
      "Free allowances + 10 one-time signup credits ($10) + 10 on card verify ($10) for Observe, Evals, Sandboxes, Deployments, Memory, AI Gateway, and RL Environments. No expiration date; no monthly recurring credits.",
    defaultHardCapUsd: 0,
    defaultHardCapLabel: "Credits & allowances only (no surprise charges)",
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
    cardSummary:
      "$10 at signup + $10 on card verify for Observe, Evals, Sandboxes, Deployments, Memory, AI Gateway, and RL Environments. One-time credits with no expiration date and no monthly reset.",
    cardFeatures: Object.freeze([
      "1 workspace",
      "20 sandboxes, 1 GPU, 1 h sessions",
      "14-day trace history",
      "Community support",
    ]),
    highlights: Object.freeze([
      "10 one-time signup credits ($10) + 10 on card verify (all platform products, no expiry)",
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
    tagline:
      "Full platform for growing AI teams. Minimum is 100% applied to eligible usage.",
    monthlyMinUsd: 29,
    annualMonthlyEquivUsd: 26,
    annualTotalUsd: 312,
    priceLabel: "$29/mo min",
    annualPriceLabel: "$26/mo min",
    billingNote:
      "$29/mo usage minimum ($312/yr annual, ~10% off) — 100% applied to eligible usage.",
    defaultHardCapUsd: 87,
    defaultHardCapLabel:
      "$87/mo default editable hard cap (3× $29/mo monthly minimum)",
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
    tagline:
      "High-concurrency production fleets, governance, and optional Security Pack.",
    monthlyMinUsd: 150,
    annualMonthlyEquivUsd: 135,
    annualTotalUsd: 1620,
    priceLabel: "$150/mo min",
    annualPriceLabel: "$135/mo min",
    billingNote:
      "$150/mo usage minimum ($1,620/yr annual, 10% off) — optional +$250/mo Security Pack.",
    defaultHardCapUsd: 450,
    defaultHardCapLabel:
      "$450/mo default editable hard cap (3× $150/mo monthly minimum)",
    workspacesLabel: "10 workspaces",
    concurrencyLabel:
      "1,000 concurrent sandboxes (burst to 2,500 · $0 slot fee)",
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
      "Text & Voice Simulation (sandbox compute + model credits) · 90d retention",
      "Optional +$250/mo Security Pack (SAML SSO, HIPAA BAA, PII masking, audit export)",
    ]),
  }),
  enterprise: Object.freeze({
    key: "enterprise",
    name: "Enterprise",
    tagline:
      "Dedicated capacity, PrivateLink / VPC / BYOC, self-hosted EE, and custom SLA.",
    monthlyMinUsd: 2500,
    annualMonthlyEquivUsd: 2500,
    annualTotalUsd: 30000,
    priceLabel: "Custom",
    annualPriceLabel: "Custom",
    billingNote:
      "Custom annual contract (AWS/GCP Marketplace eligible). Security Pack + SLA included.",
    defaultHardCapUsd: 0,
    defaultHardCapLabel: "Contract cap + custom alerts",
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
export function resolveCatalogPlans(pricingV2, { interval = "monthly" } = {}) {
  const livePlans = Array.isArray(pricingV2?.plans) ? pricingV2.plans : null;
  const requestedAnnual = interval === "annual" || interval === true;
  if (
    (!livePlans || livePlans.length === 0) &&
    !requestedAnnual &&
    !pricingV2?.one_time_credits
  ) {
    return { plansByKey: UNIFIED_PLANS, planList: UNIFIED_PLAN_LIST };
  }

  const byKey = {};
  (livePlans || []).forEach((entry) => {
    if (entry && typeof entry.key === "string") {
      byKey[entry.key] = entry;
    }
  });

  const formatUsdInt = (n) => `$${Number(n).toLocaleString("en-US")}`;
  const formatCount = (n) => Number(n).toLocaleString("en-US");
  const creditTerms = resolveOneTimeCreditTerms(pricingV2);

  const merged = {};
  UNIFIED_PLAN_LIST.forEach((base) => {
    const live = byKey[base.key] || null;
    const monthlyMinUsd =
      live?.monthly_usd != null ? Number(live.monthly_usd) : base.monthlyMinUsd;
    const annualTotalUsd =
      live?.annual_usd != null ? Number(live.annual_usd) : base.annualTotalUsd;
    const annualMonthlyEquivUsd =
      live?.annual_monthly_equivalent_usd != null
        ? Number(live.annual_monthly_equivalent_usd)
        : live?.annual_usd != null
          ? Math.round(Number(live.annual_usd) / 12)
          : base.annualMonthlyEquivUsd;
    const defaultHardCapUsd =
      live?.default_hard_cap_usd != null
        ? Number(live.default_hard_cap_usd)
        : base.defaultHardCapUsd;
    const quote = resolvePlanIntervalQuote(
      {
        monthlyMinUsd,
        annualTotalUsd,
        annualMonthlyEquivUsd,
        defaultHardCapUsd,
      },
      interval,
    );
    const maxConcurrentSandboxes =
      live?.sandbox_concurrency != null
        ? Number(live.sandbox_concurrency)
        : base.maxConcurrentSandboxes;
    const burstConcurrentSandboxes =
      live?.sandbox_elastic_concurrency != null
        ? Number(live.sandbox_elastic_concurrency)
        : base.burstConcurrentSandboxes;
    const maxConcurrentGpus =
      live?.gpu_concurrency != null
        ? Number(live.gpu_concurrency)
        : base.maxConcurrentGpus;
    const maxSessionHours =
      live?.max_session_hours != null
        ? Number(live.max_session_hours)
        : base.maxSessionHours;
    const traceRetentionDays =
      live?.retention?.included_days != null
        ? Number(live.retention.included_days)
        : base.traceRetentionDays;
    const workspaces =
      live?.workspaces != null ? Number(live.workspaces) : null;

    let cardSummary = base.cardSummary;
    let billingNote = base.billingNote;
    let defaultHardCapLabel = base.defaultHardCapLabel;
    let activePriceLabel = quote.isAnnual
      ? base.annualPriceLabel
      : base.priceLabel;

    if (base.key === "developer") {
      cardSummary = `${formatUsdInt(creditTerms.signupUsd)} at signup + ${formatUsdInt(creditTerms.cardVerifiedUsd)} on card verify for ${creditTerms.productScopeLabel}. ${creditTerms.expiryLabel}`;
      billingNote = `Free allowances + ${creditTerms.signupUsd} one-time signup credits (${formatUsdInt(creditTerms.signupUsd)}) + ${creditTerms.cardVerifiedUsd} on card verify (${formatUsdInt(creditTerms.cardVerifiedUsd)}) for ${creditTerms.productScopeLabel}. ${creditTerms.expiryLabel}`;
    } else if (base.key === "team" || base.key === "business") {
      const includedUsd = quote.isAnnual
        ? quote.effectiveMonthlyMinUsd
        : live?.usage_minimum_usd != null
          ? Number(live.usage_minimum_usd)
          : quote.monthlyMinUsd;
      activePriceLabel = `${formatUsdInt(quote.effectiveMonthlyMinUsd)}/mo min`;
      cardSummary = quote.isAnnual
        ? `Includes ${formatUsdInt(includedUsd)}/mo of usage (${formatUsdInt(quote.annualTotalUsd)}/yr). Unlimited members.`
        : `Includes ${formatUsdInt(includedUsd)} of usage. Unlimited members.`;
      billingNote = quote.isAnnual
        ? `${formatUsdInt(quote.effectiveMonthlyMinUsd)}/mo usage minimum billed yearly (${formatUsdInt(quote.annualTotalUsd)}/yr) — 100% applied to eligible usage.`
        : `${formatUsdInt(quote.monthlyMinUsd)}/mo usage minimum (${formatUsdInt(quote.annualTotalUsd)}/yr annual) — 100% applied to eligible usage.`;
      if (quote.defaultHardCapUsd > 0) {
        const capBasis =
          quote.capMultiplier != null
            ? ` (${quote.capMultiplier}× ${formatUsdInt(quote.monthlyMinUsd)}/mo monthly minimum)`
            : "";
        defaultHardCapLabel = `${formatUsdInt(quote.defaultHardCapUsd)}/mo default editable hard cap${capBasis}`;
      }
    }

    let cardFeatures = base.cardFeatures;
    if (
      live &&
      (base.key === "developer" ||
        base.key === "team" ||
        base.key === "business")
    ) {
      const wsBullet =
        workspaces == null
          ? base.cardFeatures[0]
          : workspaces < 0
            ? "Unlimited workspaces"
            : `${formatCount(workspaces)} ${workspaces === 1 ? "workspace" : "workspaces"}`;
      const burstPart =
        burstConcurrentSandboxes &&
        burstConcurrentSandboxes > maxConcurrentSandboxes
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
      name: live?.display_name || base.name,
      monthlyMinUsd,
      annualTotalUsd,
      annualMonthlyEquivUsd,
      defaultHardCapUsd,
      effectiveMonthlyMinUsd: quote.effectiveMonthlyMinUsd,
      activeInterval: quote.interval,
      activePriceLabel,
      billingNote,
      defaultHardCapLabel,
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

export function buildPlanWalletSummary(
  plansByKey = UNIFIED_PLANS,
  { interval = "monthly" } = {},
) {
  const formatUsdInt = (n) => `$${Number(n).toLocaleString("en-US")}`;
  const team = resolvePlanIntervalQuote(
    plansByKey?.team || UNIFIED_PLANS.team,
    interval,
  );
  const business = resolvePlanIntervalQuote(
    plansByKey?.business || UNIFIED_PLANS.business,
    interval,
  );
  const teamText = team.isAnnual
    ? `Team (${formatUsdInt(team.effectiveMonthlyMinUsd)}/mo billed yearly, ${formatUsdInt(team.annualTotalUsd)}/yr)`
    : `Team (${formatUsdInt(team.effectiveMonthlyMinUsd)}/mo)`;
  const businessText = business.isAnnual
    ? `Business (${formatUsdInt(business.effectiveMonthlyMinUsd)}/mo billed yearly, ${formatUsdInt(business.annualTotalUsd)}/yr)`
    : `Business (${formatUsdInt(business.effectiveMonthlyMinUsd)}/mo)`;
  const capSummary =
    team.defaultHardCapUsd > 0 && business.defaultHardCapUsd > 0
      ? ` Default editable hard spend caps are ${formatUsdInt(team.defaultHardCapUsd)}/mo on Team and ${formatUsdInt(business.defaultHardCapUsd)}/mo on Business (3× each plan's monthly minimum).`
      : "";
  return `One unified credit wallet (1 credit = $1 USD) across Future AGI & Omega surfaces. Eligible usage draws directly from your ${teamText} or ${businessText} minimum; AI Gateway 0%-markup model credits sit outside the minimum.${capSummary}`;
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

export function formatComputeRate(value) {
  return value.toFixed(4).replace(/(\.\d{2})00$/, "$1");
}

export function sandboxComputeDimensions(tiers) {
  return tiers.flatMap((tier) => [
    Object.freeze({
      key: `${tier.id}_cpu`,
      label: `${tier.label} sandbox CPU`,
      rateDisplay: `$${formatComputeRate(tier.cpuUsdPerVcpuHour)} / vCPU-hour`,
      perSecondDisplay: `$${tier.cpuUsdPerVcpuSecond.toFixed(8)} / vCPU-s`,
      allowanceDisplay: "Active seconds only · $0 paused or waiting for approval",
    }),
    Object.freeze({
      key: `${tier.id}_ram`,
      label: `${tier.label} sandbox RAM`,
      rateDisplay: `$${formatComputeRate(tier.ramUsdPerGibHour)} / GiB-hour`,
      perSecondDisplay: `$${tier.ramUsdPerGibSecond.toFixed(8)} / GiB-s`,
      allowanceDisplay: "Shared compute allowance with deployments",
    }),
  ]);
}

export const SANDBOX_DATA_DIMENSIONS = Object.freeze([
  Object.freeze({
    key: "egress",
    label: "Outbound Egress",
    rateDisplay: "$0.09 / GB ($0.16 premium)",
    perSecondDisplay: null,
    allowanceDisplay: "1 GB Dev · 10 GB Team · 100 GB Business / mo free",
  }),
  Object.freeze({
    key: "storage",
    label: "Persistent Volumes & Kept Files",
    rateDisplay: "$0.10 / GB-mo Vol · $0.10 / GB-mo Kept Files",
    perSecondDisplay: null,
    allowanceDisplay:
      "First 5 GB volumes + 1 GB Kept Files (datasets/KB/prompts) free",
  }),
]);

export const HOSTED_SANDBOX_DIMENSIONS = Object.freeze([
  ...sandboxComputeDimensions(Object.values(SANDBOX_COMPUTE_TIERS)),
  ...SANDBOX_DATA_DIMENSIONS,
]);

export const HOSTED_SANDBOX_EXTRA_DIMENSIONS = Object.freeze([
  Object.freeze({
    key: "snapshot",
    label: "Cold Snapshots & Checkpoints",
    rateDisplay: "$0.03 / GB-month",
    perSecondDisplay: null,
    allowanceDisplay: "First 5 GB free · $0 snapshot creation fee",
  }),
  Object.freeze({
    key: "idle",
    label: "Paused / Hibernated / Approval-Wait",
    rateDisplay: "$0.00 / hour",
    perSecondDisplay: "$0.000000 / s",
    allowanceDisplay:
      "Auto-hibernate stops CPU, RAM & GPU billing immediately; infra errors bill $0.00",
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
  deploymentCpuUsdPerVcpuHour: 0.03,
  deploymentRamUsdPerGibHour: 0.008,
  deploymentRunSurchargeUsd: 0,
  seatPriceUsdMonthly: 0,
  managedMemoryUsdPerGbMonth: 0.15,
  managedMemoryFreeGbPerMonth: 1,
  managedMemoryRecallUsd: 0,
  managedMemoryTextIngestPer1MTokens: 1.5,
  managedMemoryMultimodalIngestPer1MTokens: 3.0,
  managedMemoryDreamingPer1MTokens: 0.5,
  managedPostgresComputeUsdPerCuHour: 0.075,
  managedPostgresFreeCuHoursPerMonth: 50,
  managedPostgresStorageUsdPerGbMonth: 0.15,
  managedPostgresFreeStorageGb: 1,
  managedKvUsdPer100kCommands: 0.08,
  managedKvFreeCommandsPerMonth: 500_000,
  managedKvStorageUsdPerGbMonth: 0.12,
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
});

export const DEPLOYMENT_STATE_DIMENSIONS = Object.freeze([
  Object.freeze({
    key: "gateway_core",
    label: "AI Gateway (0% Model Markup & Optional Logs)",
    rateDisplay:
      "0.0% markup · $0/req unlogged · Logs: $0.50/GB raw / $1.00/GB indexed",
    allowanceDisplay:
      "Log Storage toggle OFF = $0 ZDR · Protect AI $0.60/1K · Semantic Cache $1/100K · Auto-Router $0.50/100K",
  }),
  Object.freeze({
    key: "mcp_connectors",
    label: "Connectors & Managed MCP",
    rateDisplay:
      "$0.24 / 1K BYO MCP · $1.50 / 1K Managed OAuth · $0.15 / 1K triggers",
    allowanceDisplay:
      "20K free calls/mo Dev (100K Team+) · $0 auth event fee · 0% markup on 3rd-party paid tools",
  }),
  Object.freeze({
    key: "living_memory",
    label: "Agent memory",
    rateDisplay:
      "$0.00 recalls · $0.15 / GB-mo · $1.50 / 1M text · $3.00 / 1M multimodal",
    allowanceDisplay:
      "1 / 5 / 25 GB included · $0 BYOK writes · consolidation $0.50/1M ($0 BYOK) · memory graph view free on all plans",
  }),
  Object.freeze({
    key: "observe_evals",
    label: "Observe & Evaluations",
    rateDisplay:
      "Observe $1.00 → $0.50 / GB · Checks $0.50 / 1K · Judge $1.00 → $0.75 / 1K",
    allowanceDisplay:
      "1 GB/mo free Observe (no per-event tariff) · Local SDK evals $0 · Error Feed $20/1K traces",
  }),
  Object.freeze({
    key: "simulate_voice",
    label: "Simulate (Text & Voice)",
    rateDisplay: "Active sandbox compute + model credits + Evals",
    allowanceDisplay:
      "Uniform simulation pricing across text, voice & RL environments · Real-call import scoring $0.02/min",
  }),
  Object.freeze({
    key: "omega_console",
    label: "Omega Console & Cloud Deployments",
    rateDisplay:
      "Console: model at provider list ($0 BYOK) + active compute · Deploy: $0/run",
    allowanceDisplay:
      "$0/seat · $0 idle · 100K/1M/10M free edge reqs/mo then $0.25/1M · Warm 0.5c/1G ~$17/mo vs Mastra $100/mo · LangSmith $380/mo",
  }),
  Object.freeze({
    key: "managed_postgres",
    label: "Managed PostgreSQL, Redis/KV & Object Store",
    rateDisplay:
      "PG $0.075/CU-h + $0.15/GB · KV $0.08/100K + $0.12/GB · Object $0.02/GB",
    allowanceDisplay:
      "50 CU-h + 1 GB PG, 500K + 256 MB KV, 5 GB Object free · $0 for BYO databases",
  }),
]);

export const HOSTED_SANDBOX_COPY = Object.freeze({
  sectionTitle: "Active-Only Sandboxes, GPUs & Full-Stack Platform Rates",
  sectionDescription:
    "One unified credit wallet (1 credit = $1 USD) across Future AGI & Omega surfaces. Eligible usage draws directly from your Team ($29/mo) or Business ($150/mo) minimum; AI Gateway 0%-markup model credits sit outside the minimum.",
  plansHeading: "Unified platform plans",
  ratesHeading: "Active-only sandbox & storage rates",
  gpuHeading: "On-demand GPU rates (9 tiers · T4 to B200)",
  deploymentsHeading:
    "AI Gateway, MCP, Living Memory, Observe, Evals, Voice & Console",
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

/**
 * Monthly free outbound egress allowance (GB) for the given Unified V2 plan.
 */
export function getEgressFreeGbForPlan(plan = "developer") {
  const key =
    typeof plan === "string" ? plan.trim().toLowerCase() : "developer";
  if (key === "business" || key === "enterprise") {
    return HOSTED_SANDBOX_RATES.egressFreeGbPerMonth.business;
  }
  if (key === "team") {
    return HOSTED_SANDBOX_RATES.egressFreeGbPerMonth.team;
  }
  return HOSTED_SANDBOX_RATES.egressFreeGbPerMonth.developer;
}

// Mixed usage is keyed by catalog dimension. Single-tier estimates use the
// same path, with the selected sandbox tier as the only populated dimension pair.
function monthlyComputeCost(usage) {
  let freeCpu = 10;
  let freeRam = 20;
  let cpuUsd = 0;
  let ramUsd = 0;
  let gibHours = 0;

  // Catalog order determines which rates apply after each pool runs out.
  for (const key of ["sandbox_standard", "sandbox_performance", "deployments"]) {
    const [cpuKey, ramKey] = COMPUTE_DIMENSIONS[key];
    const cpu = nonNegative(usage[cpuKey]);
    const ram = nonNegative(usage[ramKey]);
    const rates = COMPUTE_RATES[key];
    cpuUsd += Math.max(0, cpu - freeCpu) * rates.cpuUsdPerVcpuHour;
    ramUsd += Math.max(0, ram - freeRam) * rates.ramUsdPerGibHour;
    freeCpu = Math.max(0, freeCpu - cpu);
    freeRam = Math.max(0, freeRam - ram);
    gibHours += ram;
  }
  return { cpuUsd: roundUsd(cpuUsd), ramUsd: roundUsd(ramUsd), gibHours };
}

const COMPUTE_RATES = {
  sandbox_standard: SANDBOX_COMPUTE_TIERS.standard,
  sandbox_performance: SANDBOX_COMPUTE_TIERS.performance,
  deployments: {
    cpuUsdPerVcpuHour: DEPLOYMENT_AND_STATE_RATES.deploymentCpuUsdPerVcpuHour,
    ramUsdPerGibHour: DEPLOYMENT_AND_STATE_RATES.deploymentRamUsdPerGibHour,
  },
};

function singleTierUsage(computeTier, vcpuHours, gibHours) {
  const tier = sandboxComputeTier(computeTier);
  const [cpu, ram] = COMPUTE_DIMENSIONS[`sandbox_${tier.id}`];
  return { [cpu]: vcpuHours, [ram]: gibHours };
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
  computeTier = "standard",
  computeUsage = singleTierUsage(computeTier, vcpuHours, gibHours),
} = {}) {
  const { cpuUsd, ramUsd } = monthlyComputeCost(computeUsage);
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
export function estimateSandboxSizeHourlyUsd(cpus, memoryMb, computeTier = "standard") {
  const rates = sandboxComputeTier(computeTier);
  const gib = nonNegative(memoryMb) / 1024;
  return roundUsd(
    nonNegative(cpus) * rates.cpuUsdPerVcpuHour +
      gib * rates.ramUsdPerGibHour,
  );
}

// ── Monthly Spend Estimator (pure client-side math) ─────────────────────────

export const GATEWAY_LOG_MODES = Object.freeze([
  Object.freeze({
    id: "off",
    label: "ZDR off",
    usdPerGb: 0,
    caption: "$0 · zero-data-retention passthrough",
  }),
  Object.freeze({
    id: "raw",
    label: "Raw logs",
    usdPerGb: 0.5,
    caption: "$0.50 / GB raw gateway logs",
  }),
  Object.freeze({
    id: "indexed",
    label: "Indexed",
    usdPerGb: 1.0,
    caption: "$1.00 / GB full Observe trace + eval index",
  }),
]);

export const MCP_MODES = Object.freeze([
  Object.freeze({
    id: "byo",
    label: "BYO / custom",
    usdPer1k: 0.24,
    caption: "$0.24 / 1K calls",
  }),
  Object.freeze({
    id: "managed",
    label: "Managed OAuth",
    usdPer1k: 1.5,
    caption: "$1.50 / 1K calls · $0 auth events",
  }),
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
 * - Compute: active vCPU-hours plus 2 GiB per vCPU at the selected tier.
 *   Paused / hibernated / approval-wait time is $0 and is not entered here.
 * - GPU: active GPU-hours × tier rate (T4 $0.50 → B200 $6.49).
 * - Gateway logs: GB × $0 (ZDR off) / $0.50 (raw) / $1.00 (indexed).
 * - MCP: calls above the 100K/mo Team+ allowance × $0.24 (BYO) or $1.50
 *   (Managed OAuth) per 1K.
 * - Living Memory: managed text ingest at $1.50 / 1M tokens ($0 recalls).
 *
 * Minimums are floors that usage draws down 100% (never fees on top), so a
 * plan costs max(minimum, usage). Team wins until usage reaches Business's
 * minimum; Enterprise (Custom) is suggested once usage reaches $2,500/mo.
 */
export function estimateMonthlySpend({
  computeTier = "standard",
  vcpuHours = 0,
  computeUsage = singleTierUsage(
    computeTier,
    vcpuHours,
    nonNegative(vcpuHours) * ESTIMATOR_ASSUMPTIONS.gibPerVcpu,
  ),
  gpuTierId = "none",
  gpuHours = 0,
  logMode = "off",
  logGb = 0,
  mcpMode = "byo",
  mcpCallsK = 0,
  memoryIngestMTokens = 0,
  annual = false,
} = {}) {
  const { cpuUsd, ramUsd, gibHours } = monthlyComputeCost(computeUsage);
  const computeUsd = cents(cpuUsd + ramUsd);

  const gpuTier = SANDBOX_GPU_TIERS.find((g) => g.id === gpuTierId) || null;
  const gpuUsd = gpuTier
    ? cents(nonNegative(gpuHours) * gpuTier.usdPerGpuHour)
    : 0;

  const log =
    GATEWAY_LOG_MODES.find((m) => m.id === logMode) || GATEWAY_LOG_MODES[0];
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
    gibHours,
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
  Object.freeze({
    key: "developer",
    name: "Developer",
    concurrent: "20",
    session: "1h",
    note: "1 GPU · 14d retention · $0 slot fee",
  }),
  Object.freeze({
    key: "team",
    name: "Team",
    concurrent: "100 (burst 250)",
    session: "8h",
    note: "8 GPUs · $0 burst fee · optional +$200/mo Dedicated Warm Pool",
  }),
  Object.freeze({
    key: "business",
    name: "Business",
    concurrent: "1,000 (burst 2,500)",
    session: "24h",
    note: "32 GPUs · $0 burst fee · optional +$200/mo Dedicated Warm Pool",
  }),
  Object.freeze({
    key: "enterprise",
    name: "Enterprise",
    concurrent: "10,000+",
    session: "Unlimited",
    note: "Custom GPUs · Dedicated pool / BYOC",
  }),
]);

export const GATEWAY_RATE_ROWS = Object.freeze([
  Object.freeze({
    label: "Model markup (BYOK & Managed)",
    rate: "0.0%",
    note: "Provider list price · outside the plan minimum",
  }),
  Object.freeze({
    label: "Gateway routing",
    rate: "$0 / req",
    note: "Unlogged passthrough · 1-line base_url swap",
  }),
  Object.freeze({
    label: "Log storage · ZDR off",
    rate: "$0",
    note: "Aggregate counters only",
  }),
  Object.freeze({
    label: "Raw gateway logs",
    rate: "$0.50 / GB",
    note: "14d Dev · 30d Team · 90d Business",
  }),
  Object.freeze({
    label: "Full Observe trace + eval index",
    rate: "$1.00 / GB",
    note: "Extended retention $0.20 / GB-mo",
  }),
  Object.freeze({
    label: "Protect AI guardrails",
    rate: "$0.60 / 1K",
    note: "$0.40 / 1K above 10M/mo · rule/regex/JSON $0",
  }),
  Object.freeze({
    label: "Semantic cache hits",
    rate: "$1.00 / 100K",
    note: "Exact & provider prompt cache $0",
  }),
  Object.freeze({
    label: "Smart auto-router",
    rate: "$0.50 / 100K",
    note: "Routed decisions",
  }),
]);

export const MCP_RATE_ROWS = Object.freeze([
  Object.freeze({
    label: "BYO / custom MCP calls",
    rate: "$0.24 / 1K",
    note: "Standard BYO MCP execution rate",
  }),
  Object.freeze({
    label: "Managed OAuth connectors",
    rate: "$1.50 / 1K",
    note: "$0 auth events · transparent metered execution",
  }),
  Object.freeze({
    label: "Webhook & event triggers",
    rate: "$0.15 / 1K",
    note: "50K free / mo",
  }),
  Object.freeze({
    label: "Free tool calls",
    rate: "100K / mo",
    note: "Team+ (25K managed) · Developer 20K (5K managed)",
  }),
  Object.freeze({
    label: "3rd-party paid tools",
    rate: "0% markup",
    note: "Upstream list price + $0.24 / 1K execution",
  }),
]);

export const MEMORY_RATE_ROWS = Object.freeze([
  Object.freeze({
    label: "Memory recalls",
    rate: "$0.00",
    note: "Unlimited · 20 / 100 / 500 RPS by plan",
  }),
  Object.freeze({
    label: "Active memory storage",
    rate: "$0.15 / GB-mo",
    note: "1 / 5 / 25 GB included",
  }),
  Object.freeze({
    label: "Managed text extraction & graph",
    rate: "$1.50 / 1M",
    note: "Tokens · or $0.50 / 1K episodes",
  }),
  Object.freeze({
    label: "Multimodal vault ingest",
    rate: "$3.00 / 1M",
    note: "PDF, image, audio, video tokens",
  }),
  Object.freeze({
    label: "Memory consolidation",
    rate: "$0.50 / 1M",
    note: "Team+ · $0 on BYOK",
  }),
  Object.freeze({
    label: "BYOK / direct writes",
    rate: "$0",
    note: "No platform fee",
  }),
  Object.freeze({
    label: "Memory graph view",
    rate: "Free",
    note: "Every plan, including Developer",
  }),
]);

export const MEMORY_COMPETITOR_COLUMNS = Object.freeze([
  "Omega",
  "Mem0",
  "Zep",
  "Supermemory",
]);

export const MEMORY_COMPETITOR_GRID = Object.freeze([
  Object.freeze({
    label: "Recall / search",
    values: Object.freeze([
      "$0.00",
      "Metered per retrieval",
      "$0",
      "$5 / 1M searches",
    ]),
  }),
  Object.freeze({
    label: "Text ingest",
    values: Object.freeze([
      "$1.50 / 1M tokens",
      "Metered per add",
      "$25 / 10K credits (350 B)",
      "$5 / 1M tokens",
    ]),
  }),
  Object.freeze({
    label: "Multimodal ingest",
    values: Object.freeze([
      "$3.00 / 1M tokens",
      "Basic anchoring",
      "Text / JSON only",
      "$10 / 1M tokens",
    ]),
  }),
  Object.freeze({
    label: "Graph view",
    values: Object.freeze([
      "All plans",
      "$249/mo Pro",
      "Graph API",
      "No bi-temporal graph",
    ]),
  }),
  Object.freeze({
    label: "Consolidation",
    values: Object.freeze(["Team $29+", "$249/mo Pro", "Limited", "Limited"]),
  }),
  Object.freeze({
    label: "Seat fee",
    values: Object.freeze([
      "$0 / seat",
      "Plan-gated",
      "Plan-gated",
      "3 seats on Pro",
    ]),
  }),
]);

export const OBSERVE_RATE_ROWS = Object.freeze([
  Object.freeze({
    label: "Observe ingest",
    rate: "$1.00 → $0.50 / GB",
    note: "$0.75 above 1 TB · $0.50 above 10 TB · 1 GB/mo free",
  }),
  Object.freeze({
    label: "Extended trace retention",
    rate: "$0.20 / GB-mo",
    note: "Team 30→90d · Business 90d→1yr at $0.20",
  }),
  Object.freeze({
    label: "Evals · code & rule checks",
    rate: "$0.50 / 1K",
    note: "Local SDK evals $0",
  }),
  Object.freeze({
    label: "Evals · Judge & Turing Flash",
    rate: "$1.00 / 1K",
    note: "$0.75 / 1K above 1M/mo",
  }),
  Object.freeze({
    label: "Error Feed",
    rate: "$20 / 1K traces",
    note: "Traces analyzed",
  }),
  Object.freeze({
    label: "Simulation (Text & Voice)",
    rate: "Sandbox + model credits",
    note: "Active Standard sandbox compute ($0.0014/vCPU-hr + $0.0011/GiB-hr) + model credits + Evals",
  }),
  Object.freeze({
    label: "Real-call import scoring",
    rate: "$0.02 / min",
    note: "Per-second billing, 10s minimum",
  }),
  Object.freeze({
    label: "Omega Console",
    rate: "Provider list",
    note: "$0 markup on managed & BYOK · $0 approval wait · no seat fee",
  }),
  Object.freeze({
    label: "Cloud Deployments",
    rate: "$0 / run",
    note: "Active compute only ($0 idle) · 100K/1M/10M free edge reqs/mo, then $0.25/1M · Warm 0.5c/1G ~$17/mo vs Mastra $100/mo · LangSmith $380/mo",
  }),
  Object.freeze({
    label: "Managed Postgres · KV · Object",
    rate: "$0.075 / CU-h",
    note: "KV $0.08 / 100K · Object $0.02 / GB-mo · BYO $0",
  }),
]);
