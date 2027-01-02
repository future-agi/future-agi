/**
 * Pricing page constants — feature labels, icons, descriptions.
 *
 * Feature keys use camelCase (matching the backend→frontend middleware conversion).
 * Labels are user-facing display names.
 */

import { SANDBOX_COMPUTE_TIERS, sandboxRateText } from "./sandboxCompute";

// ── Plan Alias Map ──────────────────────────────────────────────────────

export const PLAN_ALIAS_MAP = Object.freeze({
  free: "developer",
  developer: "developer",
  payg: "team",
  startup: "team",
  team: "team",
  boost: "business",
  scale: "business",
  business: "business",
  business_security: "business",
  enterprise: "enterprise",
  custom: "enterprise",
});

// ── Feature Labels (camelCase key → display label) ──────────────────────

export const FEATURE_LABELS = {
  // Boolean features
  has_knowledge_base: "Knowledge Bases",
  has_review_workflow: "Review Workflow",
  has_agreement_metrics: "Agreement Metrics",
  has_required_labels: "Required Labels",
  has_audit_logs: "Audit Logs",
  has_voice_sim: "Voice Simulation",
  has_synthetic_data: "Synthetic Data Generation",
  has_agentic_eval: "Agentic Evaluation",
  has_optimization: "Optimization",
  has_project_rbac: "Project RBAC",
  has_custom_roles: "Custom Roles",
  has_data_masking: "Data Masking",
  has_oauth_sso: "OAuth SSO",
  has_saml_sso: "SAML SSO",
  // Numeric limits
  monitors: "Monitors & Alerts",
  alerts: "Alert Rules",
  queues: "Annotation Queues",
  shadow_experiments: "Shadow Experiments",
  automation_rules: "Automation Rules",
  knowledge_bases: "Knowledge Bases",
  max_concurrency: "Max Concurrency",
  gateway_email_alerts: "Gateway Email Alerts",
  gateway_webhooks: "Gateway Webhooks",
};

// ── Add-on Icons ────────────────────────────────────────────────────────

export const ADDON_ICONS = {
  boost: "solar:bolt-linear",
  scale: "solar:speedometer-middle-linear",
  enterprise: "solar:buildings-linear",
  security_pack: "solar:shield-check-linear",
  sandbox_burst: "solar:layers-linear",
};

// ── Security Pack contents ──────────────────────────────────────────────
// What the Security Pack turns on, in billing.yaml order. The plans reply
// sends these keys as the add-on's `included_features`; this list is the
// fallback when it does not.
export const SECURITY_PACK_FEATURE_KEYS = Object.freeze([
  "saml_sso",
  "hipaa_baa",
  "audit_logs",
  "data_masking",
  "custom_roles",
]);

// The reply can name these, but buying the pack turns none of them on, so no
// page says that it does.
export const SECURITY_PACK_NOT_BUILT = Object.freeze([
  "ip_allowlist",
  "zdr_attestation",
  "siem_export",
]);

export const SECURITY_PACK_FEATURE_LABELS = Object.freeze({
  saml_sso: "SAML SSO",
  hipaa_baa: "HIPAA BAA",
  audit_logs: "audit-log export",
  data_masking: "PII masking",
  custom_roles: "custom roles",
});
// ── Add-on purchase availability ────────────────────────────────────────

// Every key the billing API and the Plans page use for the Dedicated Warm Pool.
export const WARM_POOL_ADDON_KEYS = Object.freeze([
  "sandbox_burst",
  "dedicated_warm_pool",
  "concurrency_burst_pack",
  "warm_pools",
]);

export const WARM_POOL_UNAVAILABLE_REASON =
  "Dedicated Warm Pool reservations are temporarily unavailable. Elastic burst concurrency is included on your plan ($0 slot fee).";

export const ADDON_UNAVAILABLE_REASON =
  "This add-on is temporarily unavailable.";

export function isWarmPoolAddonKey(key) {
  return WARM_POOL_ADDON_KEYS.includes(key);
}

/**
 * Whether the billing API currently sells this add-on.
 *
 * The Dedicated Warm Pool fails closed: buying it must reserve warm capacity
 * for the org, so it can be bought only when the API sends
 * features.purchase_enabled === true. Other add-ons stay purchasable unless
 * the API sends purchase_enabled: false.
 */
export function isAddonPurchaseEnabled(addon) {
  const features = addon?.features || {};
  const flag = features.purchase_enabled ?? features.purchaseEnabled;
  if (isWarmPoolAddonKey(addon?.key)) return flag === true;
  return flag !== false;
}

export function addonUnavailableReason(key) {
  return isWarmPoolAddonKey(key)
    ? WARM_POOL_UNAVAILABLE_REASON
    : ADDON_UNAVAILABLE_REASON;
}

// ── Add-on Descriptions (incremental value over previous tier) ──────────

export const ADDON_DESCRIPTIONS = {
  boost: [
    "Knowledge bases",
    "Review workflows",
    "15 monitors & alerts",
    "90-day data retention",
  ],
  scale: [
    "Everything in Boost",
    "Unlimited resources",
    "Optimization",
    "1-year data retention",
  ],
  enterprise: [
    "Everything in Scale",
    "Data masking",
    "Dedicated support",
    "7-year data retention",
    "Custom pricing",
  ],
};

// ── Feature Groups (for the comparison matrix) ──────────────────────────
// Keys must be camelCase (matching middleware conversion).
// type: "bool" | "numeric" | "custom"

export function getFeatureGroups(formatCompact) {
  return [
    {
      name: "Observability",
      features: [
        { label: "Traces & Spans", allPlans: true },
        { label: "Dashboards", allPlans: true },
        { label: "Monitors & Alerts", key: "monitors", type: "numeric" },
        { label: "Alert Rules", key: "alerts", type: "numeric" },
      ],
    },
    {
      name: "Evaluations",
      features: [
        { label: "Heuristic Evals (BYOK)", allPlans: true },
        {
          label: "Turing Evals (Managed AI)",
          key: "free_ai_credits",
          type: "custom",
          format: (v) =>
            v > 0 ? `${formatCompact(v)} credits/mo` : "Pay per use",
        },
        { label: "Agentic Evaluation", key: "has_agentic_eval", type: "bool" },
      ],
    },
    {
      name: "Simulation",
      features: [
        { label: "Voice Simulation", key: "has_voice_sim", type: "bool" },
        {
          label: "Synthetic Data Generation",
          key: "has_synthetic_data",
          type: "bool",
        },
      ],
    },
    {
      name: "Advanced Features",
      features: [
        { label: "Knowledge Bases", key: "has_knowledge_base", type: "bool" },
        { label: "Review Workflow", key: "has_review_workflow", type: "bool" },
        {
          label: "Agreement Metrics",
          key: "has_agreement_metrics",
          type: "bool",
        },
        { label: "Required Labels", key: "has_required_labels", type: "bool" },
        { label: "Project RBAC", key: "has_project_rbac", type: "bool" },
        { label: "Custom Roles", key: "has_custom_roles", type: "bool" },
        { label: "Audit Logs", key: "has_audit_logs", type: "bool" },
        { label: "Data Masking", key: "has_data_masking", type: "bool" },
        { label: "Optimization", key: "has_optimization", type: "bool" },
        { label: "OAuth SSO", key: "has_oauth_sso", type: "bool" },
        { label: "SAML SSO", key: "has_saml_sso", type: "bool" },
      ],
    },
    {
      name: "Gateway",
      features: [
        {
          label: "Gateway Email Alerts",
          key: "gateway_email_alerts",
          type: "numeric",
        },
        { label: "Gateway Webhooks", key: "gateway_webhooks", type: "numeric" },
      ],
    },
    {
      name: "Limits & Rates",
      features: [
        { label: "Annotation Queues", key: "queues", type: "numeric" },
        {
          label: "Shadow Experiments",
          key: "shadow_experiments",
          type: "numeric",
        },
        {
          label: "Automation Rules",
          key: "automation_rules",
          type: "numeric",
        },
        { label: "Max Concurrency", key: "max_concurrency", type: "numeric" },
        {
          label: "API Rate Limit",
          key: "api_rate_rpm",
          type: "custom",
          format: (v) =>
            v === -1 ? "Unlimited" : `${formatCompact(v)} req/min`,
        },
      ],
    },
    {
      name: "Data Retention",
      features: [
        {
          label: "Trace Retention",
          key: "retention_traces_days",
          type: "custom",
          format: (v) =>
            v >= 365
              ? `${Math.round(v / 365)} year${v >= 730 ? "s" : ""}`
              : `${v} days`,
        },
        {
          label: "Gateway Log Retention",
          key: "retention_gateway_logs_days",
          type: "custom",
          format: (v) =>
            v >= 365
              ? `${Math.round(v / 365)} year${v >= 730 ? "s" : ""}`
              : `${v} days`,
        },
      ],
    },
  ];
}

// Comparison rows for the Developer / Team / Business / Enterprise plans.
// Limits read the keys the plans reply sends for each V2 plan (or the
// pricing_v2 catalog entry). What billing.yaml turns on for every plan is named
// in V2_INCLUDED_ALL_PLANS_SUMMARY instead of a row of identical checks each.
const formatV2Count = (v) =>
  v === -1 ? "Unlimited" : v.toLocaleString("en-US");
const formatV2Custom = (v) => (v === -1 ? "Custom" : v.toLocaleString("en-US"));
const formatV2Days = (days) =>
  days >= 365 && days % 365 === 0
    ? `${days / 365} year${days >= 730 ? "s" : ""}`
    : `${days} days`;

export const V2_INCLUDED_ALL_PLANS_SUMMARY =
  "Every plan includes Traces & dashboards, Datasets, Evaluations & Agentic Evaluation, Text & Voice Simulation, Synthetic Data Generation, Knowledge Bases, Review Workflow, Optimization, Monitors & alerts, Project RBAC, and OAuth SSO.";

export function getV2FeatureGroups() {
  return [
    {
      name: "Plan limits",
      features: [
        {
          label: "Workspaces",
          key: "workspaces",
          type: "v2",
          format: (v) => formatV2Count(v),
        },
        {
          label: "Concurrent sandboxes",
          key: "sandbox_concurrency",
          type: "v2",
          format: (v, plan) => {
            const burst = plan.sandbox_elastic_concurrency;
            return typeof burst === "number" && burst > v
              ? `${formatV2Count(v)} (burst ${formatV2Count(burst)})`
              : formatV2Count(v);
          },
        },
        {
          label: "Concurrent simulation jobs",
          key: "max_hosted_sandbox_jobs",
          type: "v2",
          optional: true,
          format: (v) => formatV2Custom(v),
        },
        {
          label: "Concurrent GPUs",
          key: "gpu_concurrency",
          type: "v2",
          format: (v) => formatV2Custom(v),
        },
        {
          label: "Max session length",
          key: "max_session_hours",
          type: "v2",
          format: (v) => (v === -1 ? "Unlimited" : `${v} h`),
        },
        {
          label: "AI Gateway rate limit",
          key: "gateway_rpm",
          type: "v2",
          format: (v) => (v === -1 ? "Custom" : `${formatV2Count(v)} RPM`),
        },
        {
          label: "MCP servers",
          key: "mcp_servers_limit",
          type: "v2",
          format: (v) => formatV2Count(v),
        },
        // The next six are checked when one is created. Team and Business do
        // not raise them, so each plan shows its number, not a tick.
        ...[
          ["Monitors & alerts", "monitors"],
          ["Annotation queues", "queues"],
          ["Automation rules", "automation_rules"],
          ["Shadow experiments", "shadow_experiments"],
          ["Gateway webhooks", "gateway_webhooks"],
          ["Gateway email alerts", "gateway_email_alerts"],
        ].map(([label, key]) => ({
          label,
          key,
          type: "v2",
          format: formatV2Count,
        })),
        {
          label: "Included retention",
          key: "retention_included_days",
          type: "v2",
          format: (v, plan) =>
            `${formatV2Days(v)}${plan.retention_contract ? "+" : ""}`,
        },
      ],
    },
    {
      name: "Security Pack",
      features: [
        { label: "SAML SSO", key: "has_saml_sso", type: "securityPack" },
        { label: "HIPAA BAA", key: "has_hipaa_baa", type: "securityPack" },
        { label: "Audit Logs", key: "has_audit_logs", type: "securityPack" },
        {
          label: "Data Masking",
          key: "has_data_masking",
          type: "securityPack",
        },
        {
          label: "Custom Roles",
          key: "has_custom_roles",
          type: "securityPack",
        },
      ],
    },
  ];
}

// Keys to skip when building the dialog feature list
export const SKIP_FEATURE_PREFIXES = ["free", "retention", "api", "ingestion"];

// Canonical in-app rate card rows (Pricing V2)
export const PLATFORM_RATE_CARD_ROWS = Object.freeze([
  Object.freeze({
    key: "sandbox_standard",
    surface: "Standard sandboxes (default)",
    rate: sandboxRateText(SANDBOX_COMPUTE_TIERS.standard),
    allowance:
      "10 vCPU-hr + 20 GiB-hr free across both tiers and deployments, monthly on Team and Business, once on Developer",
    rule: "Billed per active second · paused, hibernated & approval-wait = $0",
  }),
  Object.freeze({
    key: "sandbox_performance",
    surface: "Performance sandboxes (dedicated)",
    rate: sandboxRateText(SANDBOX_COMPUTE_TIERS.performance),
    allowance: "Shares the Standard compute allowance",
    rule: "Billed per active second · paused, hibernated & approval-wait = $0",
  }),
  Object.freeze({
    key: "deployments",
    surface: "Deployments (CPU / RAM)",
    rate: "$0.03/vCPU-hr + $0.008/GiB-hr",
    allowance: "Shares the sandbox compute allowance",
    rule: "Active compute only · $0 idle",
  }),
  Object.freeze({
    key: "ai_gateway_direct",
    surface: "AI Gateway (Direct Model Usage)",
    rate: "0.0% markup (1.0×)",
    allowance: "$0 / req unlogged proxy",
    rule: "Provider direct rate on BYOK & Managed AI Gateway calls · outside monthly minimum",
  }),
  Object.freeze({
    key: "rl_environments",
    surface: "RL Environments & Simulate",
    rate: "Active sandbox compute + model credits + Evals",
    allowance:
      "Text simulation is also priced per token, voice has no extra fee",
    rule: `Active sandbox time (${sandboxRateText(SANDBOX_COMPUTE_TIERS.standard)}) + model credits + Evals · real-call scoring $0.02/min`,
  }),
  Object.freeze({
    key: "evals",
    surface: "Hosted Evals (Checks & Judges)",
    rate: "$0.50 / 1K code checks · $1.00 / 1K judge runs",
    allowance: "Local OSS SDK evals $0",
    rule: "Judge runs drop to $0.75 / 1K above 1M/mo · deterministic code checks counted per run",
  }),
]);

// Canonical deployment production tier limits aligned 1:1 with EE PRODUCTION_TIER_LIMITS (OME-1607)
export const DEPLOYMENT_TIER_LIMITS = Object.freeze({
  developer: Object.freeze({
    tier: "developer",
    label: "Developer",
    maxConcurrentRuns: 20,
    maxRunDurationHours: 1,
    minReplicas: 0,
    maxReplicas: 2,
    haMultiAz: false,
  }),
  team: Object.freeze({
    tier: "team",
    label: "Team",
    maxConcurrentRuns: 100,
    maxRunDurationHours: 8,
    minReplicas: 0,
    maxReplicas: 10,
    haMultiAz: false,
  }),
  business: Object.freeze({
    tier: "business",
    label: "Business",
    maxConcurrentRuns: 1000,
    maxRunDurationHours: 24,
    minReplicas: 1,
    maxReplicas: 50,
    haMultiAz: true,
  }),
  enterprise: Object.freeze({
    tier: "enterprise",
    label: "Enterprise",
    maxConcurrentRuns: 10000,
    maxRunDurationHours: "unlimited",
    minReplicas: 2,
    maxReplicas: "unlimited",
    haMultiAz: true,
  }),
});
