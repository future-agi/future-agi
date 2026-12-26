import { describe, expect, it } from "vitest";
import {
  customColumnValue,
  layOutColumns,
  reorderChoices,
} from "../callLogsColumnLayout";

const custom = (id: string, isVisible = true) => ({
  id,
  name: id,
  isVisible,
  groupBy: "Custom Columns",
});
const base = (field: string, isVisible = true) => ({
  id: field,
  field,
  isVisible,
});

describe("customColumnValue", () => {
  it.each([
    ["a flat key", { ended_reason: "hangup" }, "ended_reason", "hangup"],
    [
      "a dotted key stored flat",
      { "customer.tier": "gold" },
      "customer.tier",
      "gold",
    ],
    ["a nested value", { customer: { tier: "gold" } }, "customer.tier", "gold"],
    [
      "a prefixed Vapi path",
      { ended_reason: "hangup" },
      "call.ended_reason",
      "hangup",
    ],
    ["an object", { cost: { llm: 1 } }, "cost", '{"llm":1}'],
    ["a false value", { recorded: false }, "recorded", "false"],
  ])("reads %s", (_what, row, id, value) => {
    expect(customColumnValue(row, id)).toBe(value);
  });

  it("doesn't mistake another field for the one asked for", () => {
    expect(customColumnValue({ id: "call-1" }, "phone_number.id")).toBeNull();
  });
});

describe("layOutColumns", () => {
  it("puts base and custom columns in the page's order, hiding what it hides", () => {
    const columns = layOutColumns(
      [{ field: "status" }, { field: "cost" }, { field: "latency" }],
      [base("cost"), custom("call.type"), base("status", false)],
      false,
    );

    expect(
      columns.map(({ field, colId, hide }) => [field ?? colId, Boolean(hide)]),
    ).toEqual([
      ["cost", false],
      ["call.type", false],
      ["status", true],
      ["latency", false],
    ]);
  });
});

describe("reorderChoices", () => {
  const choices = [base("status"), custom("call.type"), base("cost")];

  it("follows the grid and keeps columns it doesn't show at the end", () => {
    expect(
      reorderChoices(choices, ["cost", "status"])?.map(({ id }) => id),
    ).toEqual(["cost", "status", "call.type"]);
  });

  it("reports nothing when the order is unchanged", () => {
    expect(reorderChoices(choices, ["status", "call.type", "cost"])).toBeNull();
  });
});
