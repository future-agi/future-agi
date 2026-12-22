import { describe, expect, it } from "vitest";
import { orderScenariosWithSelectedFirst } from "../ScenarioPopover";

describe("orderScenariosWithSelectedFirst", () => {
  const items = [
    { id: "s1", name: "Alpha" },
    { id: "s2", name: "Beta" },
    { id: "s3", name: "Gamma" },
    { id: "s4", name: "Delta" },
  ];

  it("pins selected scenarios to the top while preserving relative order", () => {
    const ordered = orderScenariosWithSelectedFirst(items, ["s4", "s2"]);
    expect(ordered.map((s) => s.id)).toEqual(["s2", "s4", "s1", "s3"]);
  });

  it("accepts a Set of selected IDs", () => {
    const ordered = orderScenariosWithSelectedFirst(items, new Set(["s3"]));
    expect(ordered.map((s) => s.id)).toEqual(["s3", "s1", "s2", "s4"]);
  });

  it("returns original order when nothing is selected", () => {
    expect(orderScenariosWithSelectedFirst(items, [])).toBe(items);
    expect(orderScenariosWithSelectedFirst(items, new Set())).toBe(items);
  });

  it("handles empty or missing scenarios safely", () => {
    expect(orderScenariosWithSelectedFirst(undefined, ["s1"])).toEqual([]);
    expect(orderScenariosWithSelectedFirst([], ["s1"])).toEqual([]);
  });
});
