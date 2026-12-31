import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import HostedSandboxesPricingSection from "../HostedSandboxesPricingSection";
import {
  buildCatalogUsageRateRows,
  buildPlatformSummaryRateRows,
} from "../PricingPage";
import { PLATFORM_RATE_CARD_ROWS } from "../constants";
import { HOSTED_SANDBOX_RATES, UNIFIED_PLANS } from "../hostedSandboxPricing";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const FRONTEND_SRC = path.resolve(HERE, "../../../..");

const CUSTOMER_FACING_PRICING_FILES = [
  "sections/settings/PricingV3/PricingPage.jsx",
  "sections/settings/PricingV3/constants.js",
  "sections/settings/PricingV3/hostedSandboxPricing.js",
  "sections/settings/PricingV3/HostedSandboxesPricingSection.jsx",
  "sections/settings/PricingV3/SalesPlanCard.jsx",
  "sections/settings/PricingV3/salesPlan.js",
  "sections/settings/PricingV3/pricingV2Catalog.js",
  "sections/settings/PricingV3/AddOnsSection.jsx",
  "sections/settings/BillingV2/BillingPage.jsx",
  "sections/omega/sandboxes/lib/pricing.js",
  "sections/omega/deployments/lib/scalingTracing.js",
];

function stripComments(source) {
  return source
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/(^|[^:\\])\/\/[^\n]*/g, "$1");
}

describe("Pricing copy & catalog single-source-of-truth CI guard", () => {
  it("forbids stale hardcoded Enterprise floors, RL $0 BYOK promises, and non-zero percentage markup copy across pricing surfaces", () => {
    const forbiddenPatterns = [
      { label: "hardcoded $30K/yr Enterprise floor", re: /\$30[Kk]\/yr/ },
      { label: "hardcoded $30,000/yr Enterprise floor", re: /\$30,000\/yr/ },
      {
        label: "RL $0 model fee on BYOK promise",
        re: /\$0\s+model\s+fee\s+on\s+byok/i,
      },
      {
        label: "non-zero percentage markup copy",
        re: /\b[1-9]\d*(?:\.\d+)?%\s*markup\b/i,
      },
      {
        label: "non-unit decimal pricing multiplier copy",
        re: /\b[1-9]\d*\.[1-9]\d*\s*[x×]\b/i,
      },
    ];

    for (const relPath of CUSTOMER_FACING_PRICING_FILES) {
      const fullPath = path.join(FRONTEND_SRC, relPath);
      const code = stripComments(fs.readFileSync(fullPath, "utf8"));
      for (const { label, re } of forbiddenPatterns) {
        expect(
          code,
          `${relPath} must not contain forbidden pricing copy (${label})`,
        ).not.toMatch(re);
      }
    }
  });

  it("ensures PricingPage rate card table is driven by catalog pricing helpers (not static-only rows)", () => {
    const pricingPageSource = stripComments(
      fs.readFileSync(
        path.join(FRONTEND_SRC, "sections/settings/PricingV3/PricingPage.jsx"),
        "utf8",
      ),
    );
    expect(pricingPageSource).not.toMatch(
      /\{\s*PLATFORM_RATE_CARD_ROWS\.map\s*\(/,
    );
    expect(pricingPageSource).toMatch(
      /buildPlatformSummaryRateRows\(\s*data\?\.pricing,/,
    );
    // shownPricing(data) is the reply's price list, with the catalog's price of
    // every gateway log storage mode.
    expect(pricingPageSource).toMatch(
      /buildCatalogUsageRateRows\(\s*shownPricing\(data\),/,
    );
    expect(pricingPageSource).toMatch(
      /buildUsageRateTable\(\s*shownPricing\(data\),/,
    );
  });

  it("keeps Enterprise tier Custom and RL row free of 0% / BYOK-free promises", () => {
    expect(UNIFIED_PLANS.enterprise.priceLabel).toBe("Custom");
    expect(UNIFIED_PLANS.enterprise.annualPriceLabel).toBe("Custom");

    const rlRow = PLATFORM_RATE_CARD_ROWS.find(
      (row) => row.key === "rl_environments",
    );
    expect(rlRow).toBeDefined();
    expect(rlRow.rule).not.toMatch(/0(\.0)?%|\$0\s*model|BYOK/i);

    expect(HOSTED_SANDBOX_RATES.egressFreeGbPerMonth).toEqual({
      developer: 1,
      team: 10,
      business: 100,
    });
  });

  it("propagates live catalog prices through buildCatalogUsageRateRows and HostedSandboxesPricingSection", () => {
    const customPricing = {
      sandbox_vcpu_hours: {
        display_name: "Sandbox Compute (vCPU-hours)",
        display_unit: "vcpu_hour",
        free_allowance: 25,
        tiers: [{ up_to: null, price_per_unit: 0.06 }],
      },
      sandbox_ram_gib_hours: {
        display_name: "Sandbox Memory (GiB-hours)",
        display_unit: "gib_hour",
        free_allowance: 50,
        tiers: [{ up_to: null, price_per_unit: 0.02 }],
      },
      sandbox_egress_gb: {
        display_name: "Sandbox Egress",
        display_unit: "gb",
        tiers: [{ up_to: null, price_per_unit: 0.14 }],
      },
    };

    const rows = buildCatalogUsageRateRows(customPricing);
    const paidRow = (key) =>
      rows.find((r) => r.key === key)?.rows.find((r) => !r.isFree);
    expect(paidRow("sandbox_vcpu_hours")?.price).toBe("$0.06 per vCPU-hour");
    expect(paidRow("sandbox_ram_gib_hours")?.price).toBe("$0.02 per GiB-hour");

    const summaryRows = buildPlatformSummaryRateRows(customPricing);
    expect(
      summaryRows.find((r) => r.key === "sandboxes_deployments")?.rate,
    ).toBe("$0.06/vCPU-hr + $0.02/GiB-hr");
    expect(
      summaryRows.find((r) => r.key === "rl_environments")?.rule,
    ).toContain("$0.06/vCPU-hr + $0.02/GiB-hr");

    render(
      <HostedSandboxesPricingSection
        pricing={customPricing}
        pricingV2={{
          plans: [
            {
              key: "team",
              sandbox_concurrency: 40,
              sandbox_elastic_concurrency: 90,
              max_session_hours: 12,
            },
          ],
        }}
      />,
    );
    const panel = screen.getByTestId("rate-tab-panel-sandboxes");
    expect(panel).toHaveTextContent(
      "$0.06 / vCPU-hr + $0.02 / GiB-hr = $0.20 / hr",
    );
    expect(panel).toHaveTextContent("$0.14 / GB");
    expect(panel).toHaveTextContent("40 (burst 90) concurrent");
    expect(panel).toHaveTextContent("12h max session");
  });
});
