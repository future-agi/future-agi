import { describe, it, expect } from "vitest";
import { isEmptyDiff } from "../isEmptyDiff";

const NO_CHANGE = { added: [], removed: [], changed: {} };

describe("isEmptyDiff for a suite", () => {
  it("is empty when no scenario changed", () => {
    expect(isEmptyDiff("suite", NO_CHANGE)).toBe(true);
    expect(isEmptyDiff("suite", { ...NO_CHANGE, restored: [] })).toBe(true);
  });

  it.each([
    ["added", { added: ["late-delivery"] }],
    ["restored", { restored: ["old-refund"] }],
    ["removed", { removed: [{ key: "old-refund", reason: "" }] }],
    ["changed", { changed: { "wrong-item": ["persona"] } }],
  ])("is not empty when a scenario was only %s", (_, change) => {
    expect(isEmptyDiff("suite", { ...NO_CHANGE, ...change })).toBe(false);
  });
});
