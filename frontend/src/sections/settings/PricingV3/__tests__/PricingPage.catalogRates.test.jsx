import { describe, it, expect } from "vitest";
import {
  buildCatalogUsageRateRows,
  buildPlatformSummaryRateRows,
  formatCatalogUnitPrice,
  resolveMatrixPlans,
} from "../PricingPage";
import {
  annualPlanSavings,
  annualSavingsLabel,
  securityPackFeatureLabels,
} from "../pricingV2Catalog";
import { PLATFORM_RATE_CARD_ROWS } from "../constants";
import {
  formatInvoiceLineDescription,
} from "../../BillingV2/BillingPage";

// A unit price and label a catalog entry could carry for usage the pages bill
// only in credits, such as RL Environments; neither may reach them.
const CATALOG_UNIT_PRICE = 9.87;
const CATALOG_UNIT_PRICE_TEXT = String(CATALOG_UNIT_PRICE);
const CATALOG_LABEL_MARKER = "catalog-only label";

describe("Billing & Pricing customer-facing safety", () => {
  it("shows RL Environments usage on BillingPage and PricingPage only as credits", () => {
    const label = formatInvoiceLineDescription({
      dimension: "rl_environment_model_usd",
    });
    expect(label).toBe("RL Environments");
    for (const forbidden of [CATALOG_UNIT_PRICE_TEXT, "×", CATALOG_LABEL_MARKER]) {
      expect(label.toLowerCase()).not.toContain(forbidden);
    }

    // PricingPage rate-card builder excludes rl_environment_model_usd even if present in catalog
    const rows = buildCatalogUsageRateRows({
      rl_environment_model_usd: {
        display_name: `RL Environments (${CATALOG_LABEL_MARKER} ${CATALOG_UNIT_PRICE_TEXT})`,
        display_unit: "usd",
        tiers: [{ up_to: null, price_per_unit: CATALOG_UNIT_PRICE }],
      },
      sandbox_vcpu_hours: {
        display_name: "Sandbox Compute (vCPU-hours)",
        display_unit: "vcpu_hour",
        free_allowance: 10,
        tiers: [{ up_to: null, price_per_unit: 0.0014 }],
      },
    });

    expect(rows.some((r) => r.key.includes("rl_environment_model_usd"))).toBe(false);
    const serialized = JSON.stringify(
      rows.filter((r) => r.key.includes("rl") || r.name.toLowerCase().includes("rl")),
    ).toLowerCase();
    for (const forbidden of [CATALOG_UNIT_PRICE_TEXT, "×", CATALOG_LABEL_MARKER]) {
      expect(serialized).not.toContain(forbidden);
    }

    // Positive check: direct AI Gateway 0% markup row stays present
    const directRow = PLATFORM_RATE_CARD_ROWS.find((r) => r.key === "ai_gateway_direct");
    expect(directRow).toBeTruthy();
    expect(directRow.rate).toContain("0.0% markup");
  });

  it("preserves sub-cent precision, shows V2 free_allowance, and deduplicates Sandbox Compute rows", () => {
    expect(formatCatalogUnitPrice(0.03)).toBe("$0.03");
    expect(formatCatalogUnitPrice(0.008)).toBe("$0.008");
    expect(formatCatalogUnitPrice(0.075)).toBe("$0.075");
    expect(formatCatalogUnitPrice(0.0005)).toBe("$0.0005");
    expect(formatCatalogUnitPrice(0.00024)).toBe("$0.00024");
    expect(formatCatalogUnitPrice(0.5)).toBe("$0.50");
    expect(formatCatalogUnitPrice(1)).toBe("$1.00");

    const rows = buildCatalogUsageRateRows({
      sandbox_vcpu_hours: {
        display_name: "Sandbox Compute (vCPU-hours)",
        display_unit: "vcpu_hour",
        free_allowance: 10,
        free_pool: "sandbox_and_deployment_vcpu_hours",
        tiers: [{ up_to: null, price_per_unit: 0.0014 }],
      },
      sandbox_ram_gib_hours: {
        display_name: "Sandbox Memory (GiB-hours)",
        display_unit: "gib_hour",
        free_allowance: 20,
        tiers: [{ up_to: null, price_per_unit: 0.0011 }],
      },
      mcp_byo_calls: {
        display_name: "BYO MCP Calls",
        display_unit: "call",
        free_allowance: 20000,
        tiers: [{ up_to: null, price_per_unit: 0.00024 }],
      },
    });

    const tiers = (key) =>
      rows
        .find((r) => r.key === key)
        .rows.map((r) => [r.range, r.isFree ? "Free" : r.price]);
    const cpu = tiers("sandbox_vcpu_hours");
    expect(cpu[0][0]).toBe(
      "First 10 vCPU-hours, shared by sandbox and deployment compute",
    );
    expect(cpu[0][1]).toBe("Free");
    expect(cpu[1][1]).toBe("$0.0014 per vCPU-hour");
    expect(tiers("sandbox_ram_gib_hours")).toEqual([
      ["First 20 GiB-hours", "Free"],
      ["Above the free allowance", "$0.0011 per GiB-hour"],
    ]);
    expect(tiers("mcp_byo_calls")).toEqual([
      ["First 20,000 calls", "Free"],
      ["Above the free allowance", "$0.24 per 1K calls"],
    ]);

    // Standard meters replace only the Standard summary row.
    expect(rows.some((r) => r.key === "sandbox_standard")).toBe(false);
    expect(tiers("sandbox_performance")[0][1]).toBe("$0.0045/vCPU-hr + $0.0020/GiB-hr");
    expect(tiers("deployments")[0][1]).toBe("$0.03/vCPU-hr + $0.008/GiB-hr");
  });

  it("takes the rates in its sentences from the price list", () => {
    // Invented prices.
    const flat = (price) => ({
      tiers: [{ up_to: null, price_per_unit: price }],
    });
    const pricing = {
      sandbox_vcpu_hours: flat(0.7),
      sandbox_ram_gib_hours: flat(0.3),
      sandbox_perf_vcpu_hours: flat(0.8),
      sandbox_perf_ram_gib_hours: flat(0.4),
      deployment_vcpu_hours: flat(0.03),
      deployment_ram_gib_hours: flat(0.008),
      real_call_scoring_minutes: flat(0.9),
    };
    const row = (rows, key) => rows.find((r) => r.key === key);

    const summary = buildPlatformSummaryRateRows(pricing);
    expect(row(summary, "sandbox_performance").rate).toBe("$0.80/vCPU-hr + $0.40/GiB-hr");
    expect(row(summary, "deployments").rate).toBe("$0.03/vCPU-hr + $0.008/GiB-hr");
    const rlRule =
      "Active sandbox time ($0.70/vCPU-hr + $0.30/GiB-hr) + model credits + Evals · real-call scoring $0.90/min";
    expect(
      row(buildPlatformSummaryRateRows(pricing), "rl_environments").rule,
    ).toBe(rlRule);
    expect(
      row(buildCatalogUsageRateRows(pricing), "rl_environments").rows[0].range,
    ).toContain(rlRule);
    // The list of all rates names this one in a row of its own.
    const gatewayRate = () =>
      row(buildPlatformSummaryRateRows(pricing), "ai_gateway_direct").rate;
    expect(gatewayRate()).toBe("0.0% markup (1.0×)");
    pricing.model_passthrough_usd = flat(1.025);
    expect(gatewayRate()).toBe("2.5% markup (1.025×)");
    delete pricing.real_call_scoring_minutes;
    expect(
      row(buildPlatformSummaryRateRows(pricing), "rl_environments").rule,
    ).not.toContain("real-call");
  });

  it("never rounds sub-micro catalog rates to $0.00 or up a digit", () => {
    // billing.yaml per-unit rates: deployment edge requests, memory dreaming,
    // memory extraction and KV commands.
    expect(formatCatalogUnitPrice(0.00000025)).toBe("$0.00000025");
    expect(formatCatalogUnitPrice(0.0000005)).toBe("$0.0000005");
    expect(formatCatalogUnitPrice(0.0000008)).toBe("$0.0000008");
    expect(formatCatalogUnitPrice(0.0000015)).toBe("$0.0000015");
    expect(formatCatalogUnitPrice(0.00000039)).toBe("$0.00000039");
    expect(formatCatalogUnitPrice(0.00000125)).toBe("$0.00000125");
    expect(formatCatalogUnitPrice(0.1)).toBe("$0.10");

    const rows = buildCatalogUsageRateRows({
      deployment_edge_requests: {
        display_name: "Deployment Edge Requests",
        display_unit: "request",
        free_allowance: 100000,
        tiers: [{ up_to: null, price_per_unit: 0.00000025 }],
      },
      memory_extraction_tokens: {
        display_name: "Memory Extraction Tokens",
        display_unit: "token",
        tiers: [{ up_to: null, price_per_unit: 0.0000015 }],
      },
      mcp_byo_calls: {
        display_name: "BYO MCP Calls",
        display_unit: "call",
        tiers: [{ up_to: null, price_per_unit: 0.00024 }],
      },
    });
    const rate = (key) => rows.find((r) => r.key === key).rows.at(-1).price;
    expect(rate("deployment_edge_requests")).toBe(
      "$0.25 per 1M requests",
    );
    expect(rate("memory_extraction_tokens")).toBe(
      "$1.50 per 1M tokens",
    );
    // Sub-mill rates read per 1K, matching public docs.
    expect(rate("mcp_byo_calls")).toBe("$0.24 per 1K calls");
  });

  it("derives the annual saving from the catalog's own monthly and annual plan prices", () => {
    const plans = [
      { key: "developer", rank: 0, self_serve: true, monthly_usd: 0, annual_usd: 0 },
      { key: "team", display_name: "Team", rank: 1, self_serve: true, monthly_usd: 29, annual_usd: 312 },
      { key: "business", display_name: "Business", rank: 2, self_serve: true, monthly_usd: 150, annual_usd: 1620 },
      { key: "enterprise", rank: 3, self_serve: false, monthly_usd: null, annual_usd: null },
    ];
    const savings = annualPlanSavings({ plans });
    expect(savings.map((s) => s.key)).toEqual(["team", "business"]);
    expect(savings[0].percent).toBeCloseTo(10.34, 2);
    expect(savings[1].percent).toBeCloseTo(10, 5);
    expect(annualSavingsLabel(savings)).toBe("Save ~10%");

    // A keyed object (older replies) reads the same.
    const keyed = Object.fromEntries(plans.map((p) => [p.key, p]));
    expect(annualSavingsLabel(annualPlanSavings({ plans: keyed }))).toBe(
      "Save ~10%",
    );
    // Different savings show the range; no catalog shows nothing.
    expect(
      annualSavingsLabel([
        { percent: 10.3 },
        { percent: 15.2 },
      ]),
    ).toBe("Save 10\u201315%");
    expect(annualSavingsLabel(annualPlanSavings(undefined))).toBeNull();
    expect(annualSavingsLabel(annualPlanSavings({ plans: [] }))).toBeNull();
  });

  it("lists the Security Pack contents from the add-on, the catalog, then billing.yaml", () => {
    const all = [
      "SAML SSO",
      "HIPAA BAA",
      "audit-log export",
      "PII masking",
      "custom roles",
    ];
    expect(securityPackFeatureLabels(undefined, undefined)).toEqual(all);
    // Named by the server, but not turned on by buying the pack.
    expect(
      securityPackFeatureLabels(
        { features: { included_features: ["saml_sso", "ip_allowlist"] } },
        undefined,
      ),
    ).toEqual(["SAML SSO"]);
    expect(
      securityPackFeatureLabels(
        { features: { included_features: ["saml_sso", "hipaa_baa"] } },
        undefined,
      ),
    ).toEqual(["SAML SSO", "HIPAA BAA"]);
    expect(
      securityPackFeatureLabels(
        { features: { purchase_enabled: true } },
        { addons: [{ key: "security_pack", features: ["zdr_attestation", "byo_kms"] }] },
      ),
    ).toEqual(["byo kms"]);
  });

  it("keeps all legacy columns in resolveMatrixPlans when enterprise is present without V2 keys", () => {
    const legacyCols = resolveMatrixPlans({
      free: { display_name: "Free" },
      payg: { display_name: "PAYG" },
      boost: { display_name: "+Boost" },
      scale: { display_name: "+Scale" },
      enterprise: { display_name: "Enterprise" },
    });
    expect(legacyCols.map((c) => c.key)).toEqual([
      "free",
      "payg",
      "boost",
      "scale",
      "enterprise",
    ]);

    const v2Cols = resolveMatrixPlans({
      developer: { display_name: "Developer", platform_fee_monthly: 0 },
      team: { display_name: "Team", platform_fee_monthly: 29 },
      business: { display_name: "Business", platform_fee_monthly: 150 },
      enterprise: { display_name: "Enterprise", platform_fee_monthly: null },
    });
    expect(v2Cols.map((c) => c.key)).toEqual([
      "developer",
      "team",
      "business",
      "enterprise",
    ]);
  });
});
