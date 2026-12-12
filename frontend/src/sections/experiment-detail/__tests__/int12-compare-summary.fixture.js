// 20 rows, one try, one Pass/fail evaluator `answer_correctness`.
// Baseline passes rows 1-18; candidate passes 1, 19 and 11-18.
const passes = (ok) =>
  ok
    ? {
        trials: [1],
        passed_evals: [["answer_correctness"]],
        failed_evals: [[]],
      }
    : {
        trials: [0],
        passed_evals: [[]],
        failed_evals: [["answer_correctness"]],
      };
const cand = new Set([1, 19, 11, 12, 13, 14, 15, 16, 17, 18]);
export const MATRIX = {
  columns: { B: { label: "#3" }, C: { label: "#4" } },
  rows: Array.from({ length: 20 }, (_, i) => ({
    row_id: `r${i + 1}`,
    n: i + 1,
    cells: { B: passes(i + 1 <= 18), C: passes(cand.has(i + 1)) },
  })),
};
