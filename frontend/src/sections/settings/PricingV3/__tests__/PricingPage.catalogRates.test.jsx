import { describe, it, expect } from "vitest";
import {
  buildCatalogUsageRateRows,
  formatCatalogUnitPrice,
  resolveMatrixPlans,
} from "../PricingPage";
import { PLATFORM_RATE_CARD_ROWS } from "../constants";
import {
  formatInvoiceLineDescription,
} from "../../BillingV2/BillingPage";

describe("Billing & Pricing customer-facing safety", () => {
  it("never discloses any RL model multiplier or markup on BillingPage or PricingPage surfaces", () => {
    const label = formatInvoiceLineDescription({
      dimension: "rl_environment_model_usd",
    });
    expect(label).toBe("RL environment model credits");
    for (const forbidden of ["1.2", "×", "20%", "markup"]) {
      expect(label.toLowerCase()).not.toContain(forbidden);
    }

    // PricingPage rate-card builder excludes rl_environment_model_usd even if present in catalog
    const rows = buildCatalogUsageRateRows({
      rl_environment_model_usd: {
        display_name: "RL Environments (1.2× model usage)",
        display_unit: "usd",
        tiers: [{ up_to: null, price_per_unit: 1.2 }],
      },
      sandbox_vcpu_hours: {
        display_name: "Sandbox Compute (vCPU-hours)",
        display_unit: "vcpu_hour",
        free_allowance: 10,
        tiers: [{ up_to: null, price_per_unit: 0.048 }],
      },
    });

    expect(rows.some((r) => r.key.includes("rl_environment_model_usd"))).toBe(false);
    const serialized = JSON.stringify(
      rows.filter((r) => r.key.includes("rl") || r.surface.toLowerCase().includes("rl")),
    ).toLowerCase();
    for (const forbidden of ["1.2", "×", "20%", "markup"]) {
      expect(serialized).not.toContain(forbidden);
    }

    // Positive check: direct AI Gateway 0% markup row stays present
    const directRow = PLATFORM_RATE_CARD_ROWS.find((r) => r.key === "ai_gateway_direct");
    expect(directRow).toBeTruthy();
    expect(directRow.rate).toContain("0.0% markup");
  });

  it("preserves sub-cent precision, shows V2 free_allowance, and deduplicates Sandbox Compute rows", () => {
    expect(formatCatalogUnitPrice(0.048)).toBe("$0.048");
    expect(formatCatalogUnitPrice(0.015)).toBe("$0.015");
    expect(formatCatalogUnitPrice(0.0005)).toBe("$0.0005");
    expect(formatCatalogUnitPrice(0.00024)).toBe("$0.00024");
    expect(formatCatalogUnitPrice(0.0000004)).toBe("$0.0000004");
    expect(formatCatalogUnitPrice(0.0000005)).toBe("$0.0000005");
    expect(formatCatalogUnitPrice(0.0000015)).toBe("$0.0000015");
    expect(formatCatalogUnitPrice(0.5)).toBe("$0.50");
    expect(formatCatalogUnitPrice(1)).toBe("$1.00");
    expect(formatCatalogUnitPrice(-0.5)).toBe("-$0.50");

    const rows = buildCatalogUsageRateRows({
      sandbox_vcpu_hours: {
        display_name: "Sandbox Compute (vCPU-hours)",
        display_unit: "vcpu_hour",
        free_allowance: 10,
        free_pool: "sandbox_and_deployment_vcpu_hours",
        tiers: [{ up_to: null, price_per_unit: 0.048 }],
      },
      sandbox_ram_gib_hours: {
        display_name: "Sandbox Memory (GiB-hours)",
        display_unit: "gib_hour",
        free_allowance: 20,
        tiers: [{ up_to: null, price_per_unit: 0.015 }],
      },
      mcp_byo_calls: {
        display_name: "BYO MCP Calls",
        display_unit: "call",
        free_allowance: 20000,
        tiers: [{ up_to: null, price_per_unit: 0.00024 }],
      },
      deployment_edge_requests: {
        display_name: "Deployment Edge Requests",
        display_unit: "request",
        tiers: [{ up_to: null, price_per_unit: 0.0000004 }],
      },
      simulate_text_tokens: {
        display_name: "Text Simulation Tokens",
        display_unit: "token",
        tiers: [
          { up_to: 1000000, price_per_unit: 0.000002 },
          { up_to: null, price_per_unit: 0.0000015 },
        ],
      },
    });

    const cpuRow = rows.find((r) => r.key === "catalog-sandbox_vcpu_hours");
    expect(cpuRow.rate).toBe("$0.048 / vcpu_hour");
    expect(cpuRow.allowance).toContain("First 10 vcpu_hour free");

    const ramRow = rows.find((r) => r.key === "catalog-sandbox_ram_gib_hours");
    expect(ramRow.rate).toBe("$0.015 / gib_hour");
    expect(ramRow.allowance).toContain("First 20 gib_hour free");

    const mcpRow = rows.find((r) => r.key === "catalog-mcp_byo_calls");
    expect(mcpRow.rate).toBe("$0.00024 / call");
    expect(mcpRow.allowance).toContain("First 20K call free");

    const edgeRow = rows.find((r) => r.key === "catalog-deployment_edge_requests");
    expect(edgeRow.rate).toBe("$0.0000004 / request");

    const simTextRow = rows.find((r) => r.key === "catalog-simulate_text_tokens");
    expect(simTextRow.rate).toBe("From $0.0000015 / token");

    // Static "Sandboxes & Deployments (CPU / RAM)" row must not be duplicated
    expect(rows.some((r) => r.key === "sandboxes_deployments")).toBe(false);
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
