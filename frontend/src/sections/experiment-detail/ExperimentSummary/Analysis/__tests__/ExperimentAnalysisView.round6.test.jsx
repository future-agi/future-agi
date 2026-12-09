// Compare Summary, round 6: Trials on one line with a capped Run column, one
// low-sample note, no separate run legend, and one info line for the notes.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import {
  CompareSummaryContext,
  buildCompareSummary,
} from "../../../compareSummary";
import { MATRIX } from "../../../__tests__/int12-compare-summary.fixture";
import ExperimentAnalysisView from "../ExperimentAnalysisView";
import { LOW_SAMPLE_N } from "src/sections/common/Metrics/metricFormat";
import {
  DATASET,
  RUN_A,
  RUN_B,
  analysisRead,
  hooks,
  idleStats,
  metric,
  renderSummary,
  setPhone,
  state,
} from "./round3Fixtures";

vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunAnalysis: (...args) => hooks.analysis(...args),
}));
vi.mock("src/api/develop/experiment-stats", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentStats: (...args) => hooks.stats(...args),
}));

const M1 = "55555555-5555-4555-8555-555555555551";
const M2 = "55555555-5555-4555-8555-555555555552";
const two = (n1 = LOW_SAMPLE_N, n2 = LOW_SAMPLE_N) => {
  const a = metric(M1, "answer_correctness", { [RUN_A]: 0.8, [RUN_B]: 0.9 });
  const b = metric(M2, "helpfulness", { [RUN_A]: 0.5, [RUN_B]: 0.6 });
  a.vs_baseline[0].n = n1;
  b.vs_baseline[0].n = n2;
  return [a, b];
};
const card = (name) => screen.getByRole("region", { name: `Metric ${name}` });

beforeEach(() => {
  vi.clearAllMocks();
  setPhone(false);
  idleStats();
});
afterEach(cleanup);

describe("compare Summary trials column", () => {
  it("writes trials as one short line and caps the Run column", () => {
    state({ data: analysisRead({ metrics: two() }) });
    renderSummary();
    const table = within(card("Answer correctness")).getByRole("table");
    const cells = within(table).getAllByText("20 / 20");
    expect(cells).toHaveLength(2);
    cells.forEach((cell) =>
      expect(cell.closest("td")).toHaveStyle({ whiteSpace: "nowrap" }),
    );
    expect(within(table).queryByText(/scored/)).toBeNull();
    const first = table.querySelector("col");
    expect(first.style.width).toBe("320px");
    expect(first.style.maxWidth).toBe("");
    const name = within(table).getByText(/Baseline run/);
    expect(name).toHaveAttribute(
      "title",
      expect.stringMatching(/Baseline run/),
    );
  });
});

describe("compare Summary low sample, once", () => {
  it("says it once for the page when every card is under the limit", () => {
    state({ data: analysisRead({ metrics: two(5, 6) }) });
    renderSummary();
    expect(screen.queryAllByText(/low sample \(under/)).toHaveLength(0);
    expect(
      screen.getAllByText(
        `All reported comparisons use fewer than ${LOW_SAMPLE_N} trials.`,
      ),
    ).toHaveLength(1);
  });

  it("marks only the cards that differ when the sizes differ", () => {
    state({ data: analysisRead({ metrics: two(5, LOW_SAMPLE_N) }) });
    renderSummary();
    expect(
      screen.queryByText(/All reported comparisons use fewer than/),
    ).toBeNull();
    const flag = within(card("Answer correctness")).getByText(
      `low sample (under ${LOW_SAMPLE_N} trials)`,
    );
    expect(getComputedStyle(flag).textDecorationLine).not.toMatch(/underline/);
    expect(within(card("Helpfulness")).queryByText(/low sample/)).toBeNull();
  });

  it("shows no note when no card is under the limit", () => {
    state({ data: analysisRead({ metrics: two() }) });
    renderSummary();
    expect(screen.queryByText(/fewer than/)).toBeNull();
    expect(screen.queryByText(/low sample/)).toBeNull();
  });
});

describe("compare Summary run list, once", () => {
  it("puts the colour dots in the pickers' row and has no separate legend", () => {
    state({ data: analysisRead({ metrics: two() }) });
    renderSummary();
    const row = screen.getByRole("region", { name: "Runs compared" });
    expect(within(row).getAllByRole("combobox")).toHaveLength(2);
    [RUN_A, RUN_B].forEach((id) =>
      expect(within(row).getByTestId(`run-dot-${id}`)).toBeInTheDocument(),
    );
    // "Baseline" names the picker only: no separate legend chip.
    expect(
      within(row)
        .getAllByText("Baseline")
        .map((el) => el.tagName),
    ).toEqual(["LABEL"]);
  });
});

describe("compare Summary info line", () => {
  it("folds the notes into one line with the details behind a button", () => {
    state({ data: analysisRead({ metrics: two() }) });
    renderSummary();
    const line = screen.getByTestId("summary-info-line");
    expect(line).toHaveTextContent("Showing 20 of 20 examples.");
    expect(line).not.toHaveTextContent("not counted as zero");
    fireEvent.click(
      within(line).getByRole("button", { name: "More about these numbers" }),
    );
    expect(line).toHaveTextContent("not counted as zero");
    expect(screen.getAllByTestId("summary-info-line")).toHaveLength(1);
  });

  it("keeps the narrowed state inside the same line", () => {
    state({
      data: analysisRead({ metrics: two() }),
    });
    renderSummary({
      narrowed: { total: 5, dropped: ["a (#3)", "b (#4)"] },
      onShowAllRuns: vi.fn(),
    });
    const line = screen.getByTestId("summary-info-line");
    expect(within(line).getByTestId("narrowed-line")).toHaveTextContent(
      "Showing 2 of 5 runs, the ones with every evaluator.",
    );
    expect(screen.getAllByTestId("summary-info-line")).toHaveLength(1);
  });
});

function compare({ summary, baselineId = RUN_A, runIds = [RUN_A, RUN_B] }) {
  window.history.replaceState(
    {},
    "",
    `/dashboard/develop/${DATASET}/compare/summary`,
  );
  return render(
    <CompareSummaryContext.Provider
      value={{ baselineId, candidateId: runIds[1], summary }}
    >
      <ExperimentAnalysisView
        datasetId={DATASET}
        runIds={runIds}
        baselineId={baselineId ?? "none"}
        mode="compare"
        hostPicksRuns
        candidateId={runIds[1]}
      />
    </CompareSummaryContext.Provider>,
  );
}

const matchedMatrix = {
  columns: { [RUN_A]: MATRIX.columns.B, [RUN_B]: MATRIX.columns.C },
  rows: MATRIX.rows.map((r) => ({
    ...r,
    cells: { [RUN_A]: r.cells.B, [RUN_B]: r.cells.C },
  })),
  success_vs_baseline: {
    [RUN_B]: {
      baseline_run_id: RUN_A,
      delta_pts: -40,
      ci95_pts: 16,
      n_paired: 20,
    },
  },
};

function expectInBothNotes(text) {
  expect(screen.getByTestId("summary-info-line")).toHaveTextContent(text);
  expect(screen.getAllByRole("alert").map((node) => node.textContent)).toEqual(
    expect.arrayContaining([expect.stringContaining(text)]),
  );
}

describe("compare significance", () => {
  it("uses the computed range in both notes even for fewer than 30 trials", () => {
    state({ data: analysisRead({ metrics: two(20, 20) }) });
    compare({
      summary: buildCompareSummary({
        matrix: matchedMatrix,
        baselineId: RUN_A,
        candidateId: RUN_B,
      }),
    });
    expectInBothNotes(
      "Confidence: Worse beyond noise (95% range −56 to −24 pts).",
    );
    expect(
      screen.queryByText(
        /may not be significant|without confidence intervals/i,
      ),
    ).toBeNull();
  });

  it("says the same reason in both notes for a single run", () => {
    const read = analysisRead({ metrics: two() });
    state({
      data: {
        ...read,
        runs: read.runs.slice(0, 1),
        baseline_run_id: null,
        candidate_run_id: null,
      },
    });
    compare({ summary: null, runIds: [RUN_A] });
    expectInBothNotes("Confidence needs two runs to compare.");
  });

  it("explains when two runs have no paired pass or fail evidence", () => {
    state({ data: analysisRead({ metrics: two(5, 5) }) });
    compare({
      summary: buildCompareSummary({
        matrix: { ...matchedMatrix, rows: [], success_vs_baseline: {} },
        baselineId: RUN_A,
        candidateId: RUN_B,
      }),
    });
    expectInBothNotes(
      "Confidence needs scored pass/fail results from both runs on the same rows.",
    );
  });

  it("explains when no baseline is selected", () => {
    state({
      data: { ...analysisRead({ metrics: two() }), baseline_run_id: null },
    });
    compare({ summary: null, baselineId: null });
    expectInBothNotes("Confidence needs a baseline run.");
  });
});

it.each([false, true])(
  "names the mean latency and its difference (phone: %s)",
  (phone) => {
    setPhone(phone);
    const latency = metric(
      M1,
      "latency_ms",
      { [RUN_A]: 1193, [RUN_B]: 940 },
      {
        unit: "ms",
        higher_is_better: false,
      },
    );
    state({ data: analysisRead({ metrics: [latency] }) });
    renderSummary();
    expect(screen.getAllByText("Mean time")).toHaveLength(phone ? 2 : 1);
    expect(screen.getAllByText("Difference of means vs baseline")).toHaveLength(
      phone ? 2 : 1,
    );
    expect(screen.getByText("1,193 ms")).toBeInTheDocument();
    expect(screen.getByText("940 ms")).toBeInTheDocument();
    expect(screen.getByText("−253 ms (−21%)")).toBeInTheDocument();
  },
);
