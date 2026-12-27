import { describe, expect, it } from "vitest";
import {
  formatCost,
  formatCostTick,
  isCostPending,
  isEstimatedCost,
  isUnpriced,
  unknownCostText,
} from "./formatters";

describe("isUnpriced", () => {
  it.each([null, undefined, "", 0, "0", "0.000000"])(
    "marks an explicitly tagged empty or zero cost (%s) as unpriced",
    (cost) => {
      expect(isUnpriced({ cost, metadata: { cost_source: "unpriced" } })).toBe(
        true,
      );
    },
  );

  it.each(["0.002000", "-0.5", "not-a-number", Infinity, NaN])(
    "keeps a tagged nonzero or invalid cost (%s) on the normal display path",
    (cost) => {
      expect(isUnpriced({ cost, metadata: { cost_source: "unpriced" } })).toBe(
        false,
      );
    },
  );

  it.each([
    null,
    {},
    { cost_source: "org_custom" },
    { cost_source: "litellm" },
  ])(
    "does not infer an unpriced request from zero cost alone (%j)",
    (metadata) => {
      expect(isUnpriced({ cost: "0", metadata })).toBe(false);
    },
  );

  it("handles a missing log", () => {
    expect(isUnpriced(null)).toBe(false);
    expect(isUnpriced(undefined)).toBe(false);
  });
});

describe("a cost that is not known yet", () => {
  const unpriced = { cost: "0.000000", metadata: { cost_source: "unpriced" } };
  const marked = (cost_pending) => ({
    ...unpriced,
    metadata: { ...unpriced.metadata, cost_pending },
  });

  it("is not a price that was not found", () => {
    expect(isCostPending(marked(true))).toBe(true);
    expect(unknownCostText(marked(true))).toBe("Cost not known yet");
  });

  it.each([undefined, null, false, "true", 1])(
    "needs a real true, not %s",
    (mark) => {
      expect(isCostPending(marked(mark))).toBe(false);
      expect(unknownCostText(marked(mark))).toBe("No price found");
    },
  );

  it("is no estimate, whatever cost the row has", () => {
    const row = (metadata) => ({
      cost: "0.0021",
      metadata: { cost_source: "unpriced", ...metadata },
    });
    expect(isEstimatedCost(row({ cost_pending: true }))).toBe(false);
    expect(isEstimatedCost(row())).toBe(true);
  });

  it("says nothing about a known cost or a missing log", () => {
    const priced = { cost: "0.5", metadata: { cost_source: "catalog" } };
    expect(unknownCostText(priced)).toBeNull();
    expect(unknownCostText(undefined)).toBeNull();
    expect(isCostPending({ metadata: null })).toBe(false);
  });
});

describe("formatCost", () => {
  it("distinguishes unknown spend from an explicitly reported zero", () => {
    expect(formatCost(null)).toBe("—");
    expect(formatCost(undefined)).toBe("—");
    expect(formatCost(NaN)).toBe("—");
    expect(formatCost(0)).toBe("$0.00");
    expect(formatCost(1.25)).toBe("$1.25");
    expect(formatCostTick(null)).toBe("—");
  });
});
