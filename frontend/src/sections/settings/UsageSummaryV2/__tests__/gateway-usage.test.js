import { describe, expect, it } from "vitest";

import { splitGatewayUsage } from "../gateway-usage";

const statement = { spend_by_model: [{ spend_usd: "1.5", count: 3 }] };

const byMode = (breakdown) => ({ group_by: "billing_mode", breakdown });

describe("splitGatewayUsage", () => {
  it("sums the Own key group when every cost has a billing mode", () => {
    const split = splitGatewayUsage(
      statement,
      byMode([
        { name: "Own key", total_cost: "0.25" },
        { name: "Future AGI credits", total_cost: "1.5" },
      ]),
    );

    expect(split).toEqual({
      managedSpend: 1.5,
      managedRequests: 3,
      ownKeyCost: 0.25,
    });
  });

  it("makes own-key cost unavailable when cost was counted without a billing mode", () => {
    const split = splitGatewayUsage(
      statement,
      byMode([
        { name: "Own key", total_cost: "0" },
        { name: "unknown", total_cost: "0.4" },
      ]),
    );

    expect(split.ownKeyCost).toBeNull();
    expect(split.managedSpend).toBe(1.5);
  });

  it("makes own-key cost unavailable when the only cost is the unknown group", () => {
    const split = splitGatewayUsage(
      statement,
      byMode([{ name: "unknown", total_cost: "2" }]),
    );

    expect(split.ownKeyCost).toBeNull();
  });

  it("keeps the own-key figure when the unknown group has no cost", () => {
    const zero = splitGatewayUsage(
      statement,
      byMode([
        { name: "Own key", total_cost: "0.1" },
        { name: "unknown", total_cost: "0" },
      ]),
    );
    const unpriced = splitGatewayUsage(
      statement,
      byMode([
        { name: "Own key", total_cost: "0.1" },
        { name: "unknown", total_cost: null },
      ]),
    );

    expect(zero.ownKeyCost).toBe(0.1);
    expect(unpriced.ownKeyCost).toBe(0.1);
  });

  it("treats a missing breakdown or another grouping as unknown", () => {
    expect(splitGatewayUsage(statement, null).ownKeyCost).toBeNull();
    expect(
      splitGatewayUsage(statement, {
        group_by: "model",
        breakdown: [{ name: "Own key", total_cost: "1" }],
      }).ownKeyCost,
    ).toBeNull();
  });
});
