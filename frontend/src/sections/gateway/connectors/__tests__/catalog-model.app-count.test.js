import { describe, expect, it } from "vitest";

import { appCountText, confirmedAppCount } from "../catalog-model";

// The line by the filter bar: how big the catalogue is, and how much of it a
// search or filter shows, so a list cut short by the window never reads as
// the whole result.
describe("the app count", () => {
  it("is the catalogue's size when nothing narrows the list", () => {
    expect(appCountText({ total: 312, shown: 312, filtered: false })).toBe(
      "312 apps",
    );
    expect(appCountText({ total: 1, shown: 1, filtered: false })).toBe("1 app");
  });

  it("is how many apps show out of the catalogue while a search or filter is on", () => {
    expect(appCountText({ total: 312, shown: 14, filtered: true })).toBe(
      "Showing 14 of 312 apps",
    );
    expect(appCountText({ total: 312, shown: 312, filtered: true })).toBe(
      "Showing 312 of 312 apps",
    );
    expect(appCountText({ total: 312, shown: 1, filtered: true })).toBe(
      "Showing 1 of 312 apps",
    );
  });

  it("says no app matched beside the empty search", () => {
    expect(appCountText({ total: 312, shown: 0, filtered: true })).toBe(
      "Showing 0 of 312 apps",
    );
  });

  it("says nothing before the catalogue is read", () => {
    expect(appCountText({ total: 0, shown: 0, filtered: false })).toBe("");
  });
});

it("counts apps once, not confirmed methods, independently of a search", () => {
  const mixed = { id: "mixed" };
  const unchecked = { id: "unchecked", connected: true };
  const states = new Map([
    [
      mixed,
      { confirmed: true, methods: [{ confirmed: true }, { confirmed: true }] },
    ],
    [unchecked, { confirmed: false }],
  ]);
  expect(
    confirmedAppCount([mixed, unchecked], (app) => states.get(app).confirmed),
  ).toBe(1);
});
