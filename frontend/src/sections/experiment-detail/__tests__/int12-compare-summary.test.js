import { describe, expect, it } from "vitest";
import {
  buildCompareSummary,
  confidenceOf,
  evaluatorCountsLine,
  evaluatorLabel,
  evaluatorsOfMatrix,
  summaryNoteText,
} from "../compareSummary";

import { MATRIX } from "./int12-compare-summary.fixture";

describe("int12 compareSummary", () => {
  const s = buildCompareSummary({
    matrix: MATRIX,
    baselineId: "B",
    candidateId: "C",
    evaluators: evaluatorsOfMatrix(MATRIX),
  });

  it("counts improved, regressed and unchanged once for the pair", () => {
    expect(s.counts).toMatchObject({
      improved: 1,
      regressed: 9,
      unchanged: 10,
    });
    expect(s.perEvaluator.answer_correctness).toMatchObject({
      improved: 1,
      regressed: 9,
      unchanged: 10,
    });
  });

  it("holds the Worse, Better and Changed row sets the chips count", () => {
    expect(s.rows.worse).toEqual([
      "r2",
      "r3",
      "r4",
      "r5",
      "r6",
      "r7",
      "r8",
      "r9",
      "r10",
    ]);
    expect(s.rows.better).toEqual(["r19"]);
    expect(s.rows.changed).toHaveLength(10);
    expect(s.chipCounts).toEqual({ regressed: 9, improved: 1, changed: 10 });
  });

  it("gives the pass-rate delta, the 95% range and one confidence level", () => {
    expect(s.deltaPts).toBe(-40);
    expect(s.range.hi).toBeLessThan(0);
    expect(s.confidence.level).toBe("drop");
    expect(s.dropBeyondNoise).toBe(true);
  });

  it("states its scope with the evaluator's display name", () => {
    expect(s.scope).toBe("#4 vs baseline #3, Answer correctness");
    expect(evaluatorCountsLine(s, "answer_correctness")).toBe(
      "1 improved · 9 regressed · 10 unchanged",
    );
  });

  it("calls a range that holds 0 too close to call", () => {
    expect(confidenceOf({ range: { lo: -12, hi: 3 } }).level).toBe("noise");
    expect(confidenceOf({ range: { lo: -12, hi: 3 } }).word).toMatch(
      /Too close to call/,
    );
    expect(confidenceOf({ range: { lo: 2, hi: 9 } }).level).toBe("gain");
  });

  it("names evaluators by a saved display name, else the id in words", () => {
    expect(evaluatorLabel("answer_correctness")).toBe("Answer correctness");
    expect(evaluatorLabel({ id: "x_y", display_name: "Grounded" })).toBe(
      "Grounded",
    );
  });

  it("is null without two different runs", () => {
    expect(
      buildCompareSummary({
        matrix: MATRIX,
        baselineId: "B",
        candidateId: "B",
      }),
    ).toBeNull();
  });
});

describe("int12 Summary note uses the summary's confidence word", () => {
  const s = buildCompareSummary({
    matrix: MATRIX,
    baselineId: "B",
    candidateId: "C",
    evaluators: evaluatorsOfMatrix(MATRIX),
  });

  it("states the pair's confidence and range instead of no significance", () => {
    const text = summaryNoteText({ summary: s });
    expect(text).toMatch(
      /^Confidence: Worse beyond noise \(95% range −\d+ to −\d+ pts\)\./,
    );
    expect(text).not.toMatch(/without confidence intervals or significance/);
  });

  it("explains why confidence is not shown for a single run", () => {
    expect(summaryNoteText({ runCount: 1 })).toBe(
      "Confidence needs two runs to compare.",
    );
  });
});
