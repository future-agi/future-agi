import { describe, expect, it } from "vitest";
import { costLine, tabPrices } from "../hubFitCostLine";

const ALL_TABS = ["topics", "ask", "reports"];
// E38 for a billed project: credits per 1,000 units.
const PRICING = {
  billed: true,
  per_1k: {
    topics: { fast: 1.5, balanced: 2.25, thorough: 3 },
    ask: 59.4,
    reports: 1000,
  },
};
const CONFIG = { reading_model: "fast", reading_mode: "model" };

describe("the How they fit together cost line", () => {
  it("prices Topics at the model it reads with, then Ask and Insights", () => {
    expect(costLine(PRICING, CONFIG, ALL_TABS)).toBe(
      "Credits per 1,000 sessions: Topics ~1.5 · Ask ~59 · Insights ~1,000",
    );
    expect(
      costLine(PRICING, { ...CONFIG, reading_model: "thorough" }, ALL_TABS),
    ).toBe("Credits per 1,000 sessions: Topics ~3 · Ask ~59 · Insights ~1,000");
  });

  it("reads Fast when the settings name no model", () => {
    expect(tabPrices(PRICING, undefined, ALL_TABS)[0]).toEqual({
      tab: "topics",
      value: 1.5,
    });
  });

  it("says Topics costs nothing while it reads without a model", () => {
    expect(
      costLine(PRICING, { ...CONFIG, reading_mode: "basic" }, ALL_TABS),
    ).toBe("Credits per 1,000 sessions: Topics 0 · Ask ~59 · Insights ~1,000");
  });

  it("uses the project's own word for its units", () => {
    const config = { ...CONFIG, unit_label: { one: "call", many: "calls" } };
    expect(costLine(PRICING, config, ALL_TABS)).toMatch(
      /^Credits per 1,000 calls: /,
    );
  });

  it("leaves out a tab the project lacks or the server does not price", () => {
    const pricing = { ...PRICING, per_1k: { ...PRICING.per_1k, ask: null } };
    expect(costLine(pricing, CONFIG, ["ask", "reports"])).toBe(
      "Credits per 1,000 sessions: Insights ~1,000",
    );
  });

  it("says nothing where nothing is billed or priced", () => {
    expect(
      costLine({ ...PRICING, billed: false }, CONFIG, ALL_TABS),
    ).toBeNull();
    expect(costLine(undefined, CONFIG, ALL_TABS)).toBeNull();
    const unpriced = {
      billed: true,
      per_1k: { topics: {}, ask: null, reports: null },
    };
    expect(costLine(unpriced, CONFIG, ["ask", "reports"])).toBeNull();
  });
});
