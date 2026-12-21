import { describe, expect, it } from "vitest";
import {
  aggregateFor,
  buildResultColumns,
  ruleLabelOf,
} from "../resultsColumns";
import { buildGroupMenu, rangeAggOffered } from "../groupMenu";
import { aggModeOf } from "../useResultsUrlState";

// Minimum and Maximum of an eval column: the lowest and highest row value of
// a run, read from the results summary (`lowest` / `highest`).
const A = "run-a";
const B = "run-b";
const score = {
  key: "eval:relevance",
  name: "Relevance",
  kind: "eval",
  output_type: "score",
  higher_is_better: true,
  versions: { [A]: "v1", [B]: "v1" },
  runs: [A, B],
};
const passFail = { ...score, key: "eval:done", output_type: "pass_fail" };
const entry = {
  rule: "assessed_example_mean",
  value: 0.6,
  n: 4,
  median: 0.55,
  lowest: 0,
  highest: 0.95,
};

const menuFor = (def, agg = "avg") =>
  buildGroupMenu(
    { key: def.key, kind: "eval", def },
    {
      agg,
      setAgg: () => {},
      firstCandidate: B,
      multiRun: true,
      showReasons: false,
      toggleReasons: () => {},
      hide: () => {},
      sortBy: () => {},
    },
  );

describe("Minimum and Maximum header aggregates", () => {
  it("reads the lowest and highest row value, a zero included", () => {
    expect(aggregateFor(score, entry, "lowest")).toEqual({
      value: 0,
      agg: "lowest",
    });
    expect(aggregateFor(score, entry, "highest")).toEqual({
      value: 0.95,
      agg: "highest",
    });
  });

  it("stays unknown on a summary without them, never the Average", () => {
    const older = { rule: "assessed_example_mean", value: 0.6, n: 4 };
    expect(aggregateFor(score, older, "lowest").value).toBeNull();
    expect(aggregateFor(score, older, "highest").value).toBeNull();
  });

  it("names each rule, apart from the per-try Best", () => {
    expect(ruleLabelOf("lowest")).toBe("Minimum");
    expect(ruleLabelOf("highest")).toBe("Maximum");
    expect(ruleLabelOf("max", 3)).toBe("Best");
  });

  it("keeps the choice in the URL state", () => {
    expect(aggModeOf("lowest")).toBe("lowest");
    expect(aggModeOf("highest")).toBe("highest");
  });

  it("offers Minimum and Maximum on a score column, each picking its value", () => {
    const picked = [];
    const items = buildGroupMenu(
      { key: score.key, kind: "eval", def: score },
      {
        agg: "highest",
        setAgg: (a) => picked.push(a),
        firstCandidate: B,
        multiRun: true,
        showReasons: false,
        toggleReasons: () => {},
        hide: () => {},
        sortBy: () => {},
      },
    );
    const min = items.find((i) => i.label === "Minimum");
    const max = items.find((i) => i.label === "Maximum");
    expect(min).toBeTruthy();
    expect(max.selected).toBe(true);
    expect(min.selected).toBe(false);
    min.onClick();
    max.onClick();
    expect(picked).toEqual(["lowest", "highest"]);
  });

  it("leaves them out on a pass/fail column (always 0% or 100%)", () => {
    const labels = menuFor(passFail).map((i) => i.label);
    expect(labels).toEqual(expect.arrayContaining(["Average", "Median"]));
    expect(labels).not.toContain("Minimum");
    expect(labels).not.toContain("Maximum");
    expect(rangeAggOffered(passFail)).toBe(false);
    expect(rangeAggOffered({ output_type: "thumbs" })).toBe(false);
    expect(rangeAggOffered(score)).toBe(true);
  });

  it("labels the header so the lowest row never reads as the average", () => {
    const summary = {
      runs: [
        { run_id: A, label: "#1A", trials: 1 },
        { run_id: B, label: "#2A", trials: 1 },
      ],
      metrics: [score],
      human_metrics: [],
      system_metrics: [],
      aggregates: {
        [score.key]: {
          [A]: entry,
          [B]: { ...entry, lowest: 0.2, delta: 0.1, ci95: 0.05, n_shared: 4 },
        },
      },
    };
    const runsById = {
      [A]: { run_id: A, label: "#1A" },
      [B]: { run_id: B, label: "#2A" },
    };
    const headerOf = (agg) =>
      buildResultColumns({ summary, baselineId: A, runsById, agg, pills: [] })
        .find((c) => c.groupId === score.key)
        .children.map((c) => c.headerComponentParams);
    const low = headerOf("lowest");
    expect(low.map((h) => h.aggregate.value)).toEqual([0, 0.2]);
    expect(low.map((h) => h.ruleLabel)).toEqual(["Minimum", "Minimum"]);
    expect(headerOf("highest")[0].ruleLabel).toBe("Maximum");
    // The mean's delta is not shown beside a Minimum or Maximum.
    expect(low[1].delta).toBeUndefined();
    expect(headerOf("highest")[1].delta).toBeUndefined();
    // The default Average keeps its plain header and its delta.
    const avg = headerOf("avg");
    expect(avg[0].ruleLabel).toBeUndefined();
    expect(avg[1].delta.delta).toBe(0.1);
  });
});
