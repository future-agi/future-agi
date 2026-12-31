import { describe, expect, it } from "vitest";
import {
  formatInvoiceLineDescription,
  invoiceQuantityText,
  invoiceRateTexts,
  linesFromBreakdown,
  linesFromDetail,
} from "../invoiceLines";

const usage = (dimension, unit, quantity, amount, more = {}) => ({
  line_type: "usage",
  dimension,
  description: `${dimension}: ${quantity} ${unit} (2026-12)`,
  unit,
  quantity: String(quantity),
  unit_price: "0.0000",
  amount: String(amount),
  ...more,
});
const sum = (lines) =>
  Math.round(lines.reduce((all, l) => all + Number(l.amount) * 100, 0)) / 100;

describe("the rate of a charged line", () => {
  // Their price is below four decimals, so it is stored as 0.
  it.each([
    [
      "memory_extraction_tokens",
      "token",
      1_000_000,
      1.5,
      "$1.50 per 1M tokens",
    ],
    ["memory_vault_tokens", "token", 5_000_000, 15, "$3.00 per 1M tokens"],
    ["memory_dreaming_tokens", "token", 2_000_000, 1, "$0.50 per 1M tokens"],
    ["simulate_text_tokens", "token", 1_000_000, 2, "$2.00 per 1M tokens"],
    ["kv_commands", "command", 2_000_000, 3, "$1.50 per 1M commands"],
    [
      "deployment_edge_requests",
      "request",
      5_000_000,
      2,
      "$0.40 per 1M requests",
    ],
    ["gateway_cache_hits", "hit", 100_000, 1, "$1.00 per 100K hits"],
  ])("is known for %s", (dimension, unit, quantity, amount, rate) => {
    const line = usage(dimension, unit, quantity, amount);
    expect(invoiceRateTexts(line)).toEqual([`${rate} on average`]);
    const exact = {
      ...line,
      tier_breakdown: [
        {
          rate: `$${(amount / quantity).toFixed(10)}`,
          usage: quantity,
          cost: amount,
        },
      ],
    };
    expect(invoiceRateTexts(exact)).toEqual([rate]);
    expect(invoiceQuantityText(line)).not.toContain("_");
  });

  it("names every price of a tiered meter, and not the free part", () => {
    expect(
      invoiceRateTexts(
        usage("observe_ingest_gb", "gb", 2000, 1800, {
          tier_breakdown: [
            { rate: "$0.00", usage: 1, cost: 0 },
            { rate: "$1.00", usage: 1024, cost: 1024 },
            { rate: "$0.75", usage: 975, cost: 731.25 },
          ],
        }),
      ),
    ).toEqual(["$1.00 per GB", "$0.75 per GB"]);
  });

  it("is the price, not an average, for a single unit", () => {
    expect(
      invoiceRateTexts({ unit: "item", quantity: 1, amount: -20.07 }),
    ).toEqual(["$20.07 per item"]);
  });

  it("does not show a rounded price as the price", () => {
    const line = usage("mcp_byo_calls", "call", 100_000, 24, {
      unit_price: "0.0002",
    });
    expect(invoiceRateTexts(line)).toEqual(["$0.24 per 1K calls on average"]);
  });

  it("has no price per dollar", () => {
    expect(
      invoiceRateTexts(
        usage("model_passthrough_usd", "usd", 57.21, 57.21, {
          unit_price: "1.0000",
        }),
      ),
    ).toEqual(["Billed at upstream cost (0% markup)"]);
    expect(invoiceQuantityText({ quantity: "57.2100", unit: "usd" })).toBe(
      "$57.21",
    );
  });
});

describe("the name of a line", () => {
  const item = { description: "Sandbox Compute: 1,234.50 vcpu_hour (2026-12)" };
  it("leaves the quantity to its own column", () => {
    expect(formatInvoiceLineDescription(item, { withQuantity: false })).toBe(
      "Sandbox Compute",
    );
  });
  it("has no raw unit where there is no such column", () => {
    expect(formatInvoiceLineDescription(item)).toBe(
      "Sandbox Compute: 1,234.50 vCPU-hours (2026-12)",
    );
    expect(
      formatInvoiceLineDescription({
        description: "Storage: 75.0 GB (2026-11)",
      }),
    ).toBe("Storage: 75.0 GB (2026-11)");
  });
});

describe("an opened invoice adds up", () => {
  const items = [usage("eval_code_checks", "run", 80_000, 40)];

  it("with the credits that only the figures name", () => {
    const detail = {
      line_items: items,
      invoice: { credits_applied: 15, total: 25 },
    };
    const { extra, isComplete } = linesFromDetail(25, detail);
    expect(isComplete).toBe(true);
    expect(extra).toEqual([{ label: "Credits applied", amount: -15 }]);
  });

  it("with plan, add-ons and credits by name", () => {
    const { extra, isComplete } = linesFromDetail(325, {
      line_items: items,
      invoice: {
        platform_fee: 300,
        unconsumed_minimum_usd: 50,
        addon_fees_usd: 250,
        credits_applied: 15,
        tax: 0,
      },
    });
    expect(isComplete).toBe(true);
    expect(extra.map((one) => one.label)).toEqual([
      "Rest of the monthly commitment",
      "Add-on fees",
      "Credits applied",
    ]);
    expect(sum([...items, ...extra])).toBe(325);
  });

  it("without repeating a fee that has a line", () => {
    const line_items = [
      ...items,
      { line_type: "platform_fee", description: "Team plan", amount: 29 },
    ];
    expect(
      linesFromDetail(69, { line_items, invoice: { platform_fee: 29 } }).extra,
    ).toEqual([]);
  });

  const breakdown = {
    groups: {
      plan: [{ name: "Team", amount_usd: 29 }],
      addons: [{ name: "Security Pack", amount_usd: 250 }],
      usage: [{ description: "Usage", amount_usd: "40.00" }],
      credits: [{ description: "Plan minimum credit", amount_usd: -29 }],
    },
    tax_usd: 0,
  };

  it("from the payment provider's invoice, with our usage lines in the place of its one", () => {
    const shown = linesFromBreakdown(290, breakdown, items);
    expect(shown.items).toEqual(items);
    expect(shown.meteredUsage).toEqual([]);
    expect(shown.extra.map((one) => one.label)).toEqual([
      "Team",
      "Security Pack",
      "Plan minimum credit",
    ]);
    expect(sum([...shown.items, ...shown.extra])).toBe(290);
  });

  it("and keeps other usage apart, in no sum", () => {
    const less = {
      ...breakdown,
      groups: {
        ...breakdown.groups,
        usage: [{ description: "Usage", amount_usd: 11 }],
      },
    };
    const shown = linesFromBreakdown(261, less, items);
    expect(shown.items).toEqual([]);
    expect(shown.meteredUsage).toEqual(items);
    expect(sum(shown.extra)).toBe(261);
  });
});
