// Compare summary for score-only pairs (no pass/fail rule): the chips count
// across every score evaluator, non-score outputs compare by their own exact
// rule, and the confidence comes from the score comparison.
import { describe, expect, it } from "vitest";
import {
  CONFIDENCE_WORDS,
  buildCompareSummary,
  confidenceOf,
  evaluatorsOfMatrix,
} from "../compareSummary";
import { MATRIX as PASS_FAIL_MATRIX } from "./int12-compare-summary.fixture";

const def = (key, extra = {}) => ({
  key,
  name: key,
  kind: "eval",
  output_type: "score",
  higher_is_better: true,
  ...extra,
});
const A = def("alpha");
const B = def("beta");

const cellOf = (scores) => ({
  trials: [null],
  passed_evals: [[]],
  failed_evals: [[]],
  trace_summary: [{ status: "completed" }],
  scores: Object.fromEntries(
    Object.entries(scores).map(([k, v]) => [
      k,
      { value: v, status: "assessed", n: 1 },
    ]),
  ),
});
// base/cand: arrays of {key: value} per row.
const matrixOf = (base, cand) => ({
  columns: {
    B: { label: "#3", pass_fail_evals: 0 },
    C: { label: "#4", pass_fail_evals: 0 },
  },
  rows: base.map((b, i) => ({
    row_id: `r${i + 1}`,
    n: i + 1,
    cells: { B: cellOf(b), C: cellOf(cand[i]) },
  })),
});
const summaryOf = (matrix, defs, extra = {}) =>
  buildCompareSummary({
    ...extra,
    matrix,
    baselineId: "B",
    candidateId: "C",
    evaluators: evaluatorsOfMatrix(matrix, defs, ["B", "C"]),
  });

describe("several score evaluators count rows together", () => {
  // alpha never moves; beta falls 0.90 -> 0.25 on r1-r3.
  const base = Array(5).fill({ alpha: 0.8, beta: 0.9 });
  const cand = [
    { alpha: 0.8, beta: 0.25 },
    { alpha: 0.8, beta: 0.25 },
    { alpha: 0.8, beta: 0.25 },
    { alpha: 0.8, beta: 0.9 },
    { alpha: 0.8, beta: 0.9 },
  ];

  it("a drop on the second evaluator counts as worse", () => {
    const s = summaryOf(matrixOf(base, cand), [A, B]);
    expect(s.countScope.counts.regressed).toBe(3);
    expect(s.rows.worse).toEqual(["r1", "r2", "r3"]);
    expect(s.chipCounts).toEqual({ regressed: 3, improved: 0, changed: 3 });
    expect(s.countScope.isPassFail).toBe(false);
    // Only beta fell: the count is over rows worse on either of them.
    expect(s.countScope.label).toBe("Alpha or Beta");
  });

  it("rows where evaluators disagree count as changed only", () => {
    const m = matrixOf(
      [{ alpha: 0.5, beta: 0.5 }],
      [{ alpha: 0.9, beta: 0.1 }],
    );
    const s = summaryOf(m, [A, B]);
    expect(s.chipCounts).toEqual({ regressed: 0, improved: 0, changed: 1 });
    expect(s.rows.changed).toEqual(["r1"]);
  });

  it("three score evaluators are labelled as any score evaluator", () => {
    const C3 = def("gamma");
    const m = matrixOf(
      [{ alpha: 0.5, beta: 0.5, gamma: 0.5 }],
      [{ alpha: 0.5, beta: 0.5, gamma: 0.1 }],
    );
    const s = summaryOf(m, [A, B, C3]);
    expect(s.countScope.label).toBe("any score evaluator");
    expect(s.chipCounts.regressed).toBe(1);
  });

  it("one score evaluator keeps its own name and counts", () => {
    const m = matrixOf(
      [{ alpha: 0.9 }, { alpha: 0.9 }],
      [{ alpha: 0.1 }, { alpha: 0.9 }],
    );
    const s = summaryOf(m, [A]);
    expect(s.countScope.label).toBe("Alpha");
    expect(s.chipCounts).toEqual({ regressed: 1, improved: 0, changed: 1 });
  });
});

describe("non-score outputs compare by their own exact rule", () => {
  const flagDef = def("verdict", { output_type: "pass_fail" });
  // `pass` of `judged` tries passed, as the matrix serves a pass-rate cell.
  const flagCell = (pass, judged) => ({
    trials: Array(judged).fill(1),
    passed_evals: Array.from({ length: judged }, (_, i) =>
      i < pass ? ["verdict"] : [],
    ),
    failed_evals: Array.from({ length: judged }, (_, i) =>
      i < pass ? [] : ["verdict"],
    ),
    trace_summary: Array(judged).fill({ status: "completed" }),
  });
  const flagMatrix = (pairs) => ({
    columns: { B: { label: "#3" }, C: { label: "#4" } },
    rows: pairs.map(([b, c], i) => ({
      row_id: `r${i + 1}`,
      n: i + 1,
      cells: { B: flagCell(...b), C: flagCell(...c) },
    })),
  });
  const scopeOf = (matrix, d) =>
    summaryOf(matrix, [d]).evaluatorScopes.find((s) => s.def.key === d.key);

  it("equal pass rates written as different fractions are the same", () => {
    const s = scopeOf(
      flagMatrix([
        [
          [1, 3],
          [1, 3],
        ],
        [
          [1, 3],
          [2, 6],
        ],
      ]),
      flagDef,
    );
    expect(s.counts).toMatchObject({ improved: 0, regressed: 0, unchanged: 2 });
  });

  it("a pass rate one try higher is better by exact fractions", () => {
    const s = scopeOf(
      flagMatrix([
        [
          [1000, 3000],
          [1001, 3000],
        ],
      ]),
      flagDef,
    );
    expect(s.counts).toMatchObject({ improved: 1, regressed: 0, unchanged: 0 });
  });

  it("a non-score number that differs by less than 1e-9 is a change", () => {
    const choice = def("tone", { output_type: "choices" });
    const m = matrixOf([{ tone: 0.3333333333 }], [{ tone: 0.3333333334 }]);
    const s = scopeOf(m, choice);
    expect(s.counts).toMatchObject({ improved: 1, regressed: 0, unchanged: 0 });
  });

  it("a different category counts as changed, never better or worse", () => {
    const choice = def("tone", { output_type: "choices" });
    const m = matrixOf(
      [{ tone: "formal" }, { tone: "formal" }, { tone: "casual" }],
      [{ tone: "casual" }, { tone: "formal" }, { tone: "casual" }],
    );
    const sum = summaryOf(m, [choice]);
    const s = sum.evaluatorScopes[0];
    expect(s.counts).toMatchObject({
      improved: 0,
      regressed: 0,
      unchanged: 2,
      notComparable: 0,
    });
    expect(s.rows.changed).toEqual(["r1"]);
    expect(sum.chipCounts).toEqual({ regressed: 0, improved: 0, changed: 1 });
  });

  it("score evaluators keep the 0.05 noise rule", () => {
    const m = matrixOf(
      [{ alpha: 0.5 }, { alpha: 0.5 }],
      [{ alpha: 0.54 }, { alpha: 0.6 }],
    );
    expect(scopeOf(m, A).counts).toMatchObject({
      improved: 1,
      unchanged: 1,
    });
  });
});

describe("a score-only pair takes its confidence from the score comparison", () => {
  const base = Array(6).fill({ alpha: 0.9 });

  it("a 0.90 to 0.25 drop reads Worse beyond noise", () => {
    const m = matrixOf(base, Array(6).fill({ alpha: 0.25 }));
    // An ended candidate: a score-only try has no pass/fail outcome to wait on.
    const s = summaryOf(m, [A], { candidateEnded: true });
    expect(confidenceOf(s.compare).level).toBe("noise");
    expect(s.confidence.level).toBe("drop");
    expect(s.confidence.word).toBe(CONFIDENCE_WORDS.drop);
    expect(s.dropBeyondNoise).toBe(true);
    expect(s.compare.significant).toBe(true);
    expect(s.scoreRange.n).toBe(6);
    expect(s.scoreRange.mean).toBeCloseTo(-0.65, 9);
    expect(s.scoreRange.hi).toBeLessThan(0);
  });

  it("a rise beyond noise reads Better beyond noise", () => {
    const m = matrixOf(
      Array(6).fill({ alpha: 0.3 }),
      Array(6).fill({ alpha: 0.8 }),
    );
    const s = summaryOf(m, [A]);
    expect(s.confidence.level).toBe("gain");
    expect(s.dropBeyondNoise).toBe(false);
  });

  it("a lower-is-better score that rises is a drop", () => {
    const T = def("toxicity", { higher_is_better: false });
    const m = matrixOf(
      Array(6).fill({ toxicity: 0.1 }),
      Array(6).fill({ toxicity: 0.8 }),
    );
    expect(summaryOf(m, [T]).confidence.level).toBe("drop");
  });

  it("scores that move within noise stay too close to call", () => {
    const m = matrixOf(
      base,
      [0.91, 0.88, 0.92, 0.87, 0.9, 0.93].map((alpha) => ({ alpha })),
    );
    const s = summaryOf(m, [A]);
    expect(s.confidence.level).toBe("noise");
    expect(s.confidence.word).toBe(CONFIDENCE_WORDS.noise);
    expect(s.compare.significant).toBe(false);
    expect(s.dropBeyondNoise).toBe(false);
  });

  it("a single paired row is noise", () => {
    const s = summaryOf(matrixOf([{ alpha: 0.9 }], [{ alpha: 0.25 }]), [A]);
    expect(s.confidence.level).toBe("noise");
    expect(s.scoreRange.n).toBe(1);
  });

  it("a pass/fail pair keeps the success confidence and has no score range", () => {
    const s = buildCompareSummary({
      matrix: PASS_FAIL_MATRIX,
      baselineId: "B",
      candidateId: "C",
      evaluators: evaluatorsOfMatrix(PASS_FAIL_MATRIX),
    });
    expect(s.confidence).toEqual(confidenceOf(s.compare));
    expect(s.scoreRange).toBeUndefined();
  });
});
