// Compare → Data: when the pair is scored only by an evaluator with no
// pass/fail rule (a 0–1 score), the Worse / Better / Changed chips count the
// rows whose score moved beyond the 0.05 noise rule, the same rows the
// column header's `improved · regressed` line counts. A −72% drop never
// reads `Worse (0)`; a pair inside noise still counts 0.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import ResultsToolbar from "../ResultsToolbar";
import ResultMetricHeader from "../headers/ResultMetricHeader";
import {
  CompareSummaryContext,
  buildCompareSummary,
  evaluatorsOfMatrix,
} from "../../compareSummary";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/FormSearchField/FormSearchField", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/ux/useShortcuts", () => ({ default: () => {} }));
vi.mock("../FilterMenu", () => ({ default: () => null }));
vi.mock("../SortMenu", () => ({ default: () => null }));
vi.mock("src/sections/common/filters/HideEmptySwitch", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/CustomColumns/CustomColumnHost", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/CustomColumns/CustomSortChip", () => ({
  default: () => null,
}));

beforeEach(() => setLaunchOverrideForTest({ launch: true }));
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

const QUALITY = {
  key: "answer_quality",
  name: "answer_quality",
  kind: "eval",
  output_type: "score",
  higher_is_better: true,
};
const TOXICITY = {
  key: "toxicity",
  name: "toxicity",
  kind: "eval",
  output_type: "score",
  higher_is_better: false,
};

// The matrix as the server sends it for an evaluator with no pass/fail
// rule: every try's outcome is null and the score sits in `scores`.
const scored = (key, value) => ({
  trials: [null],
  passed_evals: [[]],
  failed_evals: [[]],
  trace_summary: [{ status: "completed" }],
  scores: { [key]: { value, status: "assessed", n: 1 } },
});
const matrixOf = (key, base, cand) => ({
  columns: {
    B: { label: "#3", pass_fail_evals: 0 },
    C: { label: "#4", pass_fail_evals: 0 },
  },
  rows: base.map((b, i) => ({
    row_id: `r${i + 1}`,
    n: i + 1,
    cells: { B: scored(key, b), C: scored(key, cand[i]) },
  })),
});

// Baseline 0.9 on 10 rows (mean 0.90); the candidate falls to 0.08 on
// rows 1-8, stays within noise on rows 9-10 (mean 0.248, −72%).
const DROP = matrixOf(
  "answer_quality",
  Array(10).fill(0.9),
  [0.08, 0.08, 0.08, 0.08, 0.08, 0.08, 0.08, 0.08, 0.93, 0.91],
);
// Every row moves by at most 0.03: inside noise.
const CLOSE = matrixOf(
  "answer_quality",
  Array(10).fill(0.9),
  [0.88, 0.93, 0.9, 0.87, 0.92, 0.9, 0.89, 0.91, 0.93, 0.9],
);
// Lower is better: toxicity rises on rows 1-3, falls on row 4.
const TOXIC = matrixOf(
  "toxicity",
  [0.1, 0.1, 0.1, 0.6, 0.1, 0.1],
  [0.8, 0.7, 0.9, 0.1, 0.12, 0.1],
);

const summaryOf = (matrix, def) =>
  buildCompareSummary({
    matrix,
    baselineId: "B",
    candidateId: "C",
    evaluators: evaluatorsOfMatrix(matrix, [def], ["B", "C"]),
  });

const RUNS = [
  { run_id: "B", label: "#3" },
  { run_id: "C", label: "#4" },
];

function renderPage(summary, def) {
  return render(
    <CompareSummaryContext.Provider value={{ summary, showRows: () => {} }}>
      <ResultsToolbar
        search=""
        onSearch={() => {}}
        show="all"
        showCounts={{ regressed: 0, improved: 0, changed: 0 }}
        onShow={() => {}}
        multiRun
        filterView={{ datasetId: "d1", resultsView: {} }}
        onAddPill={() => {}}
        sort="order"
        onSort={() => {}}
        sortMetrics={[]}
        runs={RUNS}
        baselineId="B"
      />
      <div data-testid="header">
        <ResultMetricHeader
          def={def}
          run={{ run_id: "C", label: "#4" }}
          isBaseline={false}
        />
      </div>
    </CompareSummaryContext.Provider>,
  );
}

const countOf = (testId) =>
  Number(screen.getByTestId(testId).textContent.match(/\((\d+)\)\s*$/)?.[1]);

describe("compare chips count a score drop beyond noise", () => {
  it("a −72% score drop reads Worse (8), never Worse (0)", () => {
    const summary = summaryOf(DROP, QUALITY);
    renderPage(summary, QUALITY);
    expect(screen.getByTestId("results-show-regressed").textContent).toBe(
      "Worse on Answer quality (8)",
    );
    expect(countOf("results-show-improved")).toBe(0);
    expect(countOf("results-show-changed")).toBe(8);
    expect(summary.rows.worse).toEqual([
      "r1",
      "r2",
      "r3",
      "r4",
      "r5",
      "r6",
      "r7",
      "r8",
    ]);
  });

  it("the chips and the column line give the same numbers", () => {
    renderPage(summaryOf(DROP, QUALITY), QUALITY);
    const line = within(screen.getByTestId("header")).getByTestId(
      "result-baseline-counts",
    ).textContent;
    expect(line).toMatch(/^0 improved · 8 regressed · 2 unchanged/);
    expect(countOf("results-show-regressed")).toBe(
      Number(line.match(/(\d+) regressed/)[1]),
    );
  });

  it("a pair that moves only within noise counts 0 worse and 0 better", () => {
    renderPage(summaryOf(CLOSE, QUALITY), QUALITY);
    expect(countOf("results-show-regressed")).toBe(0);
    expect(countOf("results-show-improved")).toBe(0);
    expect(countOf("results-show-changed")).toBe(0);
  });

  it("a lower-is-better score that rises counts as worse", () => {
    renderPage(summaryOf(TOXIC, TOXICITY), TOXICITY);
    expect(screen.getByTestId("results-show-regressed").textContent).toBe(
      "Worse on Toxicity (3)",
    );
    expect(countOf("results-show-improved")).toBe(1);
    expect(countOf("results-show-changed")).toBe(4);
  });
});
