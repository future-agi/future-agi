/**
 * Plans page constants — plan aliases, plan rank and the "Compare plans" matrix.
 *
 * Four plans: Developer (free), Team ($29/mo), Business ($150/mo), Enterprise
 * (custom annual contract). Comparison rows are plain English and only list
 * capabilities that actually differ between plans.
 */

export const PLAN_ALIAS_MAP = Object.freeze({
  free: "developer",
  developer: "developer",
  payg: "team",
  team: "team",
  business: "business",
  business_security: "business",
  enterprise: "enterprise",
});

export const PLAN_RANK = Object.freeze({
  developer: 0,
  team: 1,
  business: 2,
  enterprise: 3,
});

export const UNIFIED_COMPARISON_GROUPS = Object.freeze([
  Object.freeze({
    name: "Plan & usage",
    rows: Object.freeze([
      Object.freeze({
        label: "Included usage",
        values: Object.freeze([
          "Free allowances",
          "$29/mo",
          "$150/mo",
          "Custom",
        ]),
      }),
      Object.freeze({
        label: "One-time starter credits",
        values: Object.freeze([
          "$10 + $10 with a card",
          "$10 + $10 with a card",
          "$10 + $10 with a card",
          "Set by contract",
        ]),
      }),
      Object.freeze({
        label: "Default spend limit (editable)",
        values: Object.freeze([
          "Credits only",
          "$87/mo",
          "$450/mo",
          "Set by contract",
        ]),
      }),
      Object.freeze({
        label: "Workspaces",
        values: Object.freeze(["1", "3", "10", "Unlimited"]),
      }),
    ]),
  }),
  Object.freeze({
    name: "Sandboxes, GPUs & deployments",
    rows: Object.freeze([
      Object.freeze({
        label: "Sandboxes at once",
        values: Object.freeze([
          "20",
          "100 (burst 250)",
          "1,000 (burst 2,500)",
          "10,000+",
        ]),
      }),
      Object.freeze({
        label: "Longest session",
        values: Object.freeze(["1 hour", "8 hours", "24 hours", "Unlimited"]),
      }),
      Object.freeze({
        label: "GPUs at once",
        values: Object.freeze(["1", "8", "32", "Custom"]),
      }),
      Object.freeze({
        label: "Dedicated Warm Pool (50 always-warm <100ms microVMs)",
        values: Object.freeze(["—", "+$200/mo", "+$200/mo", "Custom"]),
      }),
      Object.freeze({
        label: "Cloud deployments",
        values: Object.freeze([
          "Sandboxes only",
          "Included",
          "Included, multi-region",
          "VPC, BYOC or self-hosted",
        ]),
      }),
    ]),
  }),
  Object.freeze({
    name: "AI Gateway & MCP",
    rows: Object.freeze([
      Object.freeze({
        label: "Gateway rate limit",
        values: Object.freeze([
          "500 requests/min",
          "2,500 requests/min",
          "10,000 requests/min",
          "Custom, with private networking",
        ]),
      }),
      Object.freeze({
        label: "MCP servers · free tool calls",
        values: Object.freeze([
          "5 · 20K/mo",
          "25 · 100K/mo",
          "Unlimited · 100K/mo",
          "Unlimited, private registry",
        ]),
      }),
    ]),
  }),
  Object.freeze({
    name: "Agent memory",
    rows: Object.freeze([
      Object.freeze({
        label: "Included memory storage",
        values: Object.freeze(["1 GB", "5 GB", "25 GB", "Custom"]),
      }),
      Object.freeze({
        label: "Memory consolidation & access controls",
        values: Object.freeze([
          "—",
          "Automatic consolidation",
          "+ Access controls",
          "+ Your own keys, air-gapped",
        ]),
      }),
    ]),
  }),
  Object.freeze({
    name: "Observability, voice & security",
    rows: Object.freeze([
      Object.freeze({
        label: "Trace history",
        values: Object.freeze([
          "14 days",
          "30 days (up to 90)",
          "90 days (up to 1 year)",
          "1 year+",
        ]),
      }),
      Object.freeze({
        label: "Voice simulation",
        values: Object.freeze([
          "$0.25/min",
          "$0.25/min",
          "$0.20/min",
          "Contract rate",
        ]),
      }),
      Object.freeze({
        label: "Security Pack (SSO, SCIM, HIPAA, audit export)",
        values: Object.freeze(["—", "—", "+$250/mo", "Included"]),
      }),
      Object.freeze({
        label: "Support",
        values: Object.freeze([
          "Community",
          "Email",
          "Priority, next business day",
          "Dedicated, with 99.95% SLA",
        ]),
      }),
    ]),
  }),
]);
