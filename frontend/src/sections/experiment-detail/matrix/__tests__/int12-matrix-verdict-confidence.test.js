// Step 24: the Matrix and Data verdict lines of the page pair state the
// compare summary's one confidence word and range, never a second scale
// (`Confidence: medium`) next to the Summary note's `Worse beyond noise`.
import { describe, expect, it } from "vitest";
import { compareRuns } from "src/sections/common/Runs/runNumbers";
import { verdictOfCompare } from "../verdictScope";
import {
  buildCompareSummary,
  evaluatorsOfMatrix,
  summaryNoteText,
  withSummaryConfidence,
} from "../../compareSummary";
import { MATRIX } from "../../__tests__/int12-compare-summary.fixture";

describe("int12 one confidence word on the verdict and the Summary note", () => {
  const summary = buildCompareSummary({
    matrix: MATRIX,
    baselineId: "B",
    candidateId: "C",
    evaluators: evaluatorsOfMatrix(MATRIX),
  });
  const verdict = verdictOfCompare(
    compareRuns({ matrix: MATRIX, baselineId: "B", candidateId: "C" }),
    { candidate: { label: "#4" }, baseline: { label: "#3" } },
  );

  it("swaps the verdict's confidence clause for the summary's word and range", () => {
    const v = withSummaryConfidence(verdict, summary);
    expect(v.sentence).toMatch(
      /Confidence: Worse beyond noise \(95% range −\d+ to −\d+ pts\)\./,
    );
    expect(v.sentence).not.toMatch(/Confidence: (low|medium|high)/);
    const note = summaryNoteText({ summary });
    const range = note.match(/\(95% range [^)]+\)/)[0];
    expect(v.sentence).toContain(range);
  });

  it("leaves a verdict without a summary as it is", () => {
    expect(withSummaryConfidence(verdict, null)).toBe(verdict);
  });
});
