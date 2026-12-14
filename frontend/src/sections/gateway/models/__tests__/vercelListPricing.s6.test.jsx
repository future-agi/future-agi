import fs from "node:fs";
import path from "node:path";
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import { catalogColumns } from "../catalog/columns";
import { buildCatalogRows } from "../catalogRows";
import { hasInclusivePrice, inclusivePriceRows } from "../inclusivePricing";
import { pricingColumns } from "../detail/pricingColumns";
import { perRequestPrices, pricingRows } from "../detail/modelFacts";
import CreditBalanceChip from "../../providers/ui/CreditBalanceChip";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { organization_role: "Owner" } }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/sections/gateway/utils/useCentralBillingCompat", () => ({
  useCentralBilling: () => ({
    creditsAvailable: true,
    credits: { available_usd: "42.50" },
  }),
}));

function walkSourceFiles(dir) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (
      entry.name === "__tests__" ||
      entry.name === "test-fixtures" ||
      entry.name === "__snapshots__"
    ) {
      continue;
    }
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...walkSourceFiles(full));
    } else if (
      /\.(js|jsx|ts|tsx)$/.test(entry.name) &&
      !/\.test\./.test(entry.name)
    ) {
      out.push(full);
    }
  }
  return out;
}

describe("provider list pricing and usage balance UI (S6)", () => {
  it("catalog input column shows provider list price per 1M", () => {
    const cols = catalogColumns();
    const inputCol = cols.find((c) => c.colId === "input");
    const outputCol = cols.find((c) => c.colId === "output");

    expect(inputCol?.headerName).toBe("Input / 1M (provider list price)");
    expect(outputCol?.headerName).toBe("Output / 1M (provider list price)");
    expect(inputCol?.headerTooltip).not.toMatch(/markup|margin|credits/i);
    expect(outputCol?.headerTooltip).not.toMatch(/markup|margin|credits/i);

    const tokenModel = {
      id: "openai/gpt-4o",
      name: "GPT-4o",
      vendor: "openai",
      state: "active",
      managed_allowed: true,
      endpoint_type: "chat",
      input_per_mtok: 2.5,
      output_per_mtok: 10,
      prices: { prompt: 0.0000025, completion: 0.00001 },
    };
    const requestModel = {
      id: "vendor/per-request",
      name: "Per Request",
      vendor: "vendor",
      state: "active",
      managed_allowed: true,
      endpoint_type: "chat",
      input_per_mtok: 0,
      output_per_mtok: 0,
      prices: { prompt: 0, completion: 0, request: 0.05 },
    };
    const routerModel = {
      id: "openrouter/auto",
      name: "Auto Router",
      vendor: "openrouter",
      state: "active",
      dynamic_price: true,
      inclusive_price: {
        contract: "openrouter-inclusive-r601-router-1",
        router_snapshot: "a".repeat(64),
      },
    };

    // Even if a legacy status carries markup_percent, the client never multiplies list prices.
    const rows = buildCatalogRows([tokenModel, requestModel], {
      providers: [],
      managedStatus: { available: true, enabled: true, markup_percent: 15 },
    });
    expect(rows[0].input).toBe(2.5);
    expect(rows[0].output).toBe(10);
    expect(rows[1].requestPrice).toBe(0.05);

    // Inclusive-router views stay hidden.
    expect(hasInclusivePrice(routerModel)).toBe(false);
    expect(inclusivePriceRows(routerModel)).toEqual([]);
  });

  it("model page shows one list price row", () => {
    const soldCols = pricingColumns(true);
    const ownCols = pricingColumns(false);

    expect(soldCols).toHaveLength(2);
    expect(soldCols.map((c) => c.field)).toEqual(["label", "provider"]);
    expect(soldCols.map((c) => c.headerName)).toEqual([
      "Per 1M tokens",
      "Provider list price",
    ]);
    expect(ownCols.map((c) => c.field)).toEqual(["label", "provider"]);

    const model = {
      id: "anthropic/claude-sonnet-4.5",
      state: "active",
      input_per_mtok: 3,
      output_per_mtok: 15,
      prices: {
        prompt: 0.000003,
        completion: 0.000015,
        cache_read: 0.0000003,
        web_search: 0.01,
      },
    };
    const rows = pricingRows(model, { sold: true, markupPercent: 15 });
    expect(rows).toEqual([
      { label: "Input", provider: 3, managed: 3 },
      { label: "Output", provider: 15, managed: 15 },
      { label: "Cached input", provider: 0.3, managed: 0.3 },
    ]);
    expect(perRequestPrices(model, { sold: true, markupPercent: 15 })).toEqual([
      { label: "Web search, per search", provider: 0.01, managed: 0.01 },
    ]);
  });

  it("no margin wording anywhere in gateway models", () => {
    const modelsRoot = path.resolve(
      path.dirname(new URL(import.meta.url).pathname),
      "..",
    );
    const files = walkSourceFiles(modelsRoot);
    expect(files.length).toBeGreaterThan(10);
    const forbidden = /\bmarkup\b|\bmargin\b|future agi price|provider\s*\+/i;
    const hits = [];
    for (const file of files) {
      const content = fs.readFileSync(file, "utf8");
      const match = content.match(forbidden);
      if (match) {
        hits.push(`${path.relative(modelsRoot, file)}: ${match[0]}`);
      }
    }
    expect(hits).toEqual([]);
  });

  it("balance chip says usage balance", () => {
    render(<CreditBalanceChip />);
    const chip = screen.getByRole("link", {
      name: "Usage balance $42.50, open Billing",
    });
    expect(chip).toBeInTheDocument();
    expect(chip).toHaveTextContent("Usage balance $42.50");
    expect(chip).not.toHaveTextContent(/credits/i);
  });
});
