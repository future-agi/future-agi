import { describe, expect, it } from "vitest";
import {
  aggregateFor,
  buildResultColumns,
  resolveAgg,
} from "../resultsColumns";
import { buildGroupMenu } from "../groupMenu";

// A run whose rows are scored from several tries by a rule of its own: the
// results summary names it (`run_reducer`, results_grid.summary) and the header
// reads it until another aggregate is chosen.
const A = "run-a";
const B = "run-b";
const def = {
  key: "eval:done",
  name: "Done",
  kind: "eval",
  output_type: "pass_fail",
  runs: [A, B],
  trials_k: 3,
  run_reducers: { [A]: { kind: "median" } },
};
const share = (value) => ({ value, n: 3, ci95: [0, 1] });
const entry = (run_reducer) => ({
  rule: "assessed_example_mean",
  value: 0.78,
  n: 3,
  // The middle of the three rows' means, not of each row's tries.
  median: 1,
  run_reducer,
  reducers: {
    mode: share(0.67),
    max: share(1),
    median: share(0.33),
    pass_at_k: share(1),
    pass_hat_k: share(0.34),
    "at_least:2": share(0.35),
  },
});

describe("a run's own rule for its tries", () => {
  it.each([
    ["median", 0.33],
    ["max", 1],
    ["pass_at_k", 1],
    ["pass_hat_k", 0.34],
    ["at_least:2", 0.35],
  ])("%s is what the header reads by default", (own, value) => {
    expect(aggregateFor(def, entry(own), "run")).toMatchObject({
      value,
      agg: "pass_rate",
      reducer: own,
      ci95: [0, 1],
    });
  });

  it("is the mean for a run that set none", () => {
    expect(resolveAgg(entry(null), "run")).toBe("avg");
    expect(aggregateFor(def, entry(null), "run")).toMatchObject({
      value: 0.78,
      agg: "avg",
    });
  });

  it("keeps the page's Median the middle row value", () => {
    expect(aggregateFor(def, entry("median"), "median")).toEqual({
      value: 1,
      agg: "median",
    });
  });

  it("is named in the header and in the Aggregate menu", () => {
    const columns = (agg) =>
      buildResultColumns({
        summary: {
          runs: [{ run_id: A }, { run_id: B }],
          metrics: [def],
          aggregates: { [def.key]: { [A]: entry("median"), [B]: entry(null) } },
        },
        agg,
      })
        .find((col) => col.groupId === def.key)
        .children.map((c) => c.headerComponentParams.ruleLabel);
    expect(columns("run")).toEqual(["Median", "Mean"]);
    const items = buildGroupMenu(
      { key: def.key, kind: "eval", def },
      { agg: "run", setAgg: () => {}, sortBy: () => {}, hide: () => {} },
    );
    expect(items.find((i) => i.selected).label).toBe(
      "As each run sets it (Median)",
    );
  });
});
