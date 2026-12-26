import { describe, expect, it } from "vitest";
import { compareRuns } from "src/sections/common/Runs/runNumbers";
import { verdictOfCompare } from "../verdictScope";
import { MATRIX } from "../../__tests__/int12-compare-summary.fixture";

describe("int12 verdict time words", () => {
  const compare = compareRuns({
    matrix: MATRIX,
    baselineId: "B",
    candidateId: "C",
  });

  it("a 21% faster candidate is not same time", () => {
    const v = verdictOfCompare(compare, {
      candidate: { label: "#4" },
      baseline: { label: "#3" },
      timePerTask: { cand: 940, base: 1193 },
    });
    expect(v.sentence).not.toMatch(/same time/);
    expect(v.sentence).toMatch(/faster/);
  });

  it("a time within 5% of the baseline still reads same time", () => {
    const v = verdictOfCompare(compare, {
      candidate: { label: "#4" },
      baseline: { label: "#3" },
      timePerTask: { cand: 1180, base: 1193 },
    });
    expect(v.sentence).toMatch(/same time/);
  });
});
