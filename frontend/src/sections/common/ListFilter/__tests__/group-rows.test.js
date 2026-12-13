import { describe, expect, it } from "vitest";
import {
  flattenGroups,
  gridSelection,
  groupHeaderText,
  rowIdsFromGrid,
} from "../groupRows";

const A = { id: "a", name: "Golden", rows: 248, tags: ["golden", "prod"] };
const B = { id: "b", name: "Refunds", rows: 40, tags: ["golden"] };
const C = { id: "c", name: "Scratch", rows: 3, tags: [] };
const GROUPS = [
  { key: "golden", label: "golden", count: 2, below_baseline: 1, rows: [A, B] },
  { key: "prod", label: "prod", count: 1, rows: [A] },
  { key: "", label: "No tag", count: 1, rows: [C] },
];

describe("groupRows (pure)", () => {
  it("flattens with header rows and per-group grid ids", () => {
    const flat = flattenGroups(GROUPS, (r) => r.id, ["prod"]);
    expect(flat.map((r) => r.__group?.label ?? r.__gridId)).toEqual([
      "golden",
      "golden::a",
      "golden::b",
      "prod",
      "No tag",
      "::c",
    ]);
    expect(flat[3].__group.collapsed).toBe(true);
  });

  it("maps selection between row ids and grid copies", () => {
    const flat = flattenGroups(GROUPS, (r) => r.id);
    expect(gridSelection(flat, ["a"])).toEqual(["golden::a", "prod::a"]);
    // Ticking one copy of a selects a.
    expect(rowIdsFromGrid(flat, ["prod::a"], [])).toEqual(["a"]);
    // Unticking one copy of a (b stays) drops a.
    expect(
      rowIdsFromGrid(flat, ["prod::a", "golden::b"], ["a", "b"]).sort(),
    ).toEqual(["b"]);
    // A selected row hidden in a collapsed group stays selected.
    const closed = flattenGroups(GROUPS, (r) => r.id, ["", "golden"]);
    expect(rowIdsFromGrid(closed, [], ["c"])).toEqual(["c"]);
  });

  it("words the header", () => {
    expect(groupHeaderText(GROUPS[0])).toBe(
      "golden · 2 datasets · 1 below baseline",
    );
    expect(groupHeaderText(GROUPS[1])).toBe("prod · 1 dataset");
    expect(groupHeaderText({ label: "Asha Rao", count: 4 }, "run")).toBe(
      "Asha Rao · 4 runs",
    );
  });
});
