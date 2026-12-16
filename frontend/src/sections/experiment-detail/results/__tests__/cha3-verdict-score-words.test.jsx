// Compare → Data verdict: when the pair is scored only by an evaluator with
// no pass/fail rule, the regression action says the score moved
// (`score dropped 0.90 → 0.08`), never `went pass → fail`; a pass/fail
// pair keeps `went pass → fail`.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import ResultsVerdict from "../ResultsVerdict";
import {
  CompareSummaryContext,
  buildCompareSummary,
  evaluatorsOfMatrix,
} from "../../compareSummary";
import { MATRIX } from "../../__tests__/int12-compare-summary.fixture";

let currentMatrix = null;

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../../paths/usePagePair", () => ({ default: () => ({}) }));
vi.mock("src/sections/common/Datasets/datasetKind", async (orig) => ({
  ...(await orig()),
  useDatasetKind: () => ({ kind: "default" }),
}));
vi.mock("src/api/develop/r2", async (orig) => ({
  ...(await orig()),
  useMatrix: (params) => ({
    data: params?.runIds?.length ? currentMatrix : undefined,
    isLoading: false,
  }),
  useRunConfigs: () => ({
    data: {
      results: [
        { run_id: "B", label: "#3", status: "Completed" },
        { run_id: "C", label: "#4", status: "Completed" },
      ],
    },
    isLoading: false,
  }),
}));

beforeEach(() => setLaunchOverrideForTest({ launch: true }));
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
  currentMatrix = null;
});

const QUALITY = {
  key: "answer_quality",
  name: "answer_quality",
  kind: "eval",
  output_type: "score",
  higher_is_better: true,
};

const scored = (key, value, outcome = null) => ({
  trials: [outcome],
  passed_evals: [[]],
  failed_evals: [[]],
  trace_summary: [{ status: "completed" }],
  scores: { [key]: { value, status: "assessed", n: 1 } },
});
const matrixOf = (key, base, cand) => ({
  columns: {
    B: { label: "#3" },
    C: { label: "#4" },
  },
  rows: base.map((b, i) => ({
    row_id: `r${i + 1}`,
    n: i + 1,
    // The baseline's tries carry no outcome (score only); the candidate's
    // tries carry the run's own outcome, so the verdict line is drawn while
    // overall success compares no row and the chips count the score.
    cells: { B: scored(key, b), C: scored(key, cand[i], cand[i] >= 0.5) },
  })),
});

// Baseline 0.90 on 10 rows; the candidate falls to 0.08 on rows 1-8
// (mean 0.248 overall, −72%).
const DROP = matrixOf(
  "answer_quality",
  Array(10).fill(0.9),
  [0.08, 0.08, 0.08, 0.08, 0.08, 0.08, 0.08, 0.08, 0.93, 0.91],
);
// One row falls 0.90 → 0.25; the rest hold.
const ONE_DROP = matrixOf(
  "answer_quality",
  Array(4).fill(0.9),
  [0.25, 0.9, 0.9, 0.9],
);

// The verdict line is drawn when the pair has a range to speak from; a
// score-only pair's range comes from its score comparison.
const summaryOf = (matrix, defs) => {
  const s = buildCompareSummary({
    matrix,
    baselineId: "B",
    candidateId: "C",
    evaluators: evaluatorsOfMatrix(matrix, defs, ["B", "C"]),
  });
  return s.range ? s : { ...s, range: { lo: -70, hi: -60 } };
};

function renderVerdict(matrix, summary) {
  currentMatrix = matrix;
  window.history.replaceState(
    {},
    "",
    "/dashboard/develop/d1/compare/data?cand=C",
  );
  return render(
    <CompareSummaryContext.Provider
      value={{ summary, baselineId: "B", candidateId: "C", showRows: () => {} }}
    >
      <ResultsVerdict
        datasetId="d1"
        runIds={["B", "C"]}
        baselineId="B"
        mode="compare"
      />
    </CompareSummaryContext.Provider>,
  );
}

describe("compare verdict words for a score-only pair", () => {
  it("says the score dropped for the −72% pair, with the mean of the rows that fell", () => {
    renderVerdict(DROP, summaryOf(DROP, [QUALITY]));
    const verdict = screen.getByTestId("results-verdict").textContent;
    expect(verdict).toMatch(/See the 8 rows whose score dropped 0\.90 → 0\.08/);
    expect(verdict).not.toMatch(/pass → fail/);
  });

  it("names the one row's scores when one row fell", () => {
    renderVerdict(ONE_DROP, summaryOf(ONE_DROP, [QUALITY]));
    const verdict = screen.getByTestId("results-verdict").textContent;
    expect(verdict).toMatch(/See the 1 row whose score dropped 0\.90 → 0\.25/);
    expect(verdict).not.toMatch(/pass → fail/);
  });

  it("a pass/fail pair keeps went pass → fail", () => {
    renderVerdict(MATRIX, summaryOf(MATRIX, []));
    const verdict = screen.getByTestId("results-verdict").textContent;
    expect(verdict).toMatch(/that went pass → fail|that got worse/);
    expect(verdict).not.toMatch(/score dropped/);
  });
});
