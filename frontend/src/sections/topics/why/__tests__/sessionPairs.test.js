import { describe, expect, it } from "vitest";
import { sessionPairs } from "../sessionPairs";

const day = (n) => `2026-01-0${n}T00:00:00Z`;
const step = {
  kind: "regression",
  before: { n: 1, start: day(1), end: day(2) },
  after: { n: 1, start: day(2), end: day(3) },
  changes: [
    {
      key: "tool_name",
      before: { label: "save" },
      after: { label: "preview" },
    },
  ],
};
const unit = (id, outcome, tool) => ({
  unit_id: String(id),
  category_id: "booking",
  time: day(id),
  excerpt: "Change the date",
  facets: { outcome, attributes: { tool_name: tool } },
});
const left = unit(1, "resolved", "save");
const right = unit(2, "unresolved", "preview");
describe("saved topic examples", () => {
  it("matches contrasting outcomes by exact excerpt, transition and version", () => {
    expect(
      sessionPairs([left, right, { ...right, time: day(3) }], "booking", step),
    ).toEqual([{ before: left, after: right, excerpt: left.excerpt }]);
    expect(
      sessionPairs([left, { ...right, excerpt: "Other" }], "booking", step),
    ).toEqual([]);
    expect(
      sessionPairs([left, unit(2, "unresolved", "other")], "booking", step),
    ).toEqual([]);
    expect(
      sessionPairs([left, unit(2, "resolved", "preview")], "booking", step),
    ).toEqual([]);
  });
  it("reverses outcome order for the recovery", () => {
    const rows = [
      unit(1, "unresolved", "save"),
      unit(2, "resolved", "preview"),
    ];
    expect(
      sessionPairs(rows, "booking", { ...step, kind: "recovery" }),
    ).toHaveLength(1);
  });
  it("suppresses a different topic, a changed population and duplicate sessions", () => {
    expect(sessionPairs([left, right], "refund", step)).toEqual([]);
    expect(sessionPairs([left, right, right], "booking", step)).toEqual([]);
    expect(
      sessionPairs(
        [left, { ...right, unit_id: left.unit_id }],
        "booking",
        step,
      ),
    ).toEqual([]);
    expect(
      sessionPairs([left, right], "booking", {
        ...step,
        before: { ...step.before, n: 20 },
      }),
    ).toEqual([]);
  });
});
