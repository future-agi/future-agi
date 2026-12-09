import { describe, expect, it } from "vitest";
import { readR2Params } from "src/sections/common/Analysis/analysisLinks";
import {
  compareLabel,
  compareUrl,
} from "src/sections/develop-detail/ExperimentTab/leaderboardModel";
import { selectionCompare } from "src/sections/develop-detail/ExperimentTab/selectionCompare";
import { resolveComparePlan } from "../../results/comparePlan";
import { readResultsState } from "../../results/useResultsUrlState";

const run = (number, comparisonGroup) => ({
  run_id: `r${number}`,
  label: `#${number}`,
  target_type: "prompt",
  created_at: `2026-01-0${number}T00:00:00Z`,
  comparison_group: comparisonGroup,
});
const r1 = run(1, "old");
const r2 = run(2, "old");
const r3 = run(3, "new");
const r4 = run(4, "new");
const r5 = run(5, "new");

function land(search, runs, pinnedId) {
  const params = new URLSearchParams(search);
  const { runIds, baseline } = readResultsState(params);
  const { cand } = readR2Params(params);
  const { baselineId, shownIds, leftOut, countText, candidateFor } =
    resolveComparePlan(runIds, {
      runs,
      requestedBaselineId: baseline,
      preferredBaselineId: pinnedId,
    });
  return {
    baselineId,
    candId: candidateFor({ cand }),
    shownIds,
    leftOut,
    countText,
  };
}

const cases = [
  [
    "oldest pick left out",
    [r1, r3, r4],
    null,
    "r3",
    "r4",
    ["r3", "r4"],
    ["r1"],
  ],
  [
    "baseline not first in pick order",
    [r4, r3],
    null,
    "r3",
    "r4",
    ["r3", "r4"],
    [],
  ],
  [
    "pinned baseline in the smaller group",
    [r4, r1, r3, r2, r5],
    "r2",
    "r3",
    "r5",
    ["r3", "r4", "r5"],
    ["r1", "r2"],
  ],
  [
    "unmatched run picked first",
    [r1, r4, r3],
    null,
    "r3",
    "r4",
    ["r3", "r4"],
    ["r1"],
  ],
  [
    "unmatched run picked last",
    [r4, r3, r1],
    null,
    "r3",
    "r4",
    ["r3", "r4"],
    ["r1"],
  ],
  [
    "three runs line up with a pinned baseline",
    [r5, r3, r4],
    "r4",
    "r4",
    "r5",
    ["r4", "r3", "r5"],
    [],
  ],
  ["two runs line up", [r3, r4], null, "r3", "r4", ["r3", "r4"], []],
];

describe("compare selection and landing", () => {
  it.each(cases)(
    "opens the promised group: %s",
    (_name, picked, pinnedId, base, candidate, shown, left) => {
      const promise = selectionCompare(picked, { allRuns: picked, pinnedId });
      expect(promise.error).toBeNull();
      expect(promise).toMatchObject({
        baselineId: base,
        candId: candidate,
        runIds: shown,
        leftOut: left,
      });
      const size = left.length
        ? `${shown.length} of ${picked.length}`
        : `${picked.length}`;
      expect(compareLabel(promise, picked.length)).toBe(`Compare ${size} runs`);
      expect(promise.reason).toEqual(
        left.length ? expect.stringContaining("left out") : null,
      );

      const url = compareUrl("dataset", promise);
      expect(land(url.split("?")[1], [...picked].reverse(), pinnedId)).toEqual({
        baselineId: promise.baselineId,
        candId: promise.candId,
        shownIds: promise.runIds,
        leftOut: promise.leftOut,
        countText: `${size} runs${left.length ? " compared" : ""}`,
      });
    },
  );

  it("disables Compare if no two picked runs line up", () => {
    const picked = [r1, r3, run(5, "third setup")];
    const promise = selectionCompare(picked, { allRuns: picked });
    expect(compareLabel(promise, picked.length)).toBe("Compare 3 runs");
    expect(promise.runIds).toHaveLength(1);
    expect(promise.candId).toBeNull();
    expect(promise.error).toContain("No two of these runs line up row by row");
  });

  it("rescues a legacy link whose requested baseline has no partner", () => {
    expect(land("runs=r1,r3,r4&baseline=r1&cand=r1", [r1, r3, r4])).toEqual({
      baselineId: "r3",
      candId: "r4",
      shownIds: ["r3", "r4"],
      leftOut: ["r1"],
      countText: "2 of 3 runs compared",
    });
  });

  it("honours a requested baseline with a partner even in a smaller group", () => {
    expect(
      land("runs=r1,r2,r3,r4,r5&baseline=r2", [r1, r2, r3, r4, r5]),
    ).toEqual({
      baselineId: "r2",
      candId: "r1",
      shownIds: ["r2", "r1"],
      leftOut: ["r3", "r4", "r5"],
      countText: "2 of 5 runs compared",
    });
  });
});
