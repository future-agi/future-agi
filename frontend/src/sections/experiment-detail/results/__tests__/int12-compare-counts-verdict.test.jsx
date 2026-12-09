// Step 24: on Compare runs the Worse / Better / Changed tab counts, the
// evaluator column's `improved · regressed` line and the verdict sentence
// above the grid all read the page's one compare summary, so a person
// never sees `Worse (20)` next to `9 regressed` and `worse 9 · on any eval
// 20` for one pair.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import ResultsToolbar from "../ResultsToolbar";
import ResultsVerdict from "../ResultsVerdict";
import ResultMetricHeader from "../headers/ResultMetricHeader";
import {
  CompareSummaryContext,
  buildCompareSummary,
  evaluatorsOfMatrix,
} from "../../compareSummary";
import { MATRIX } from "../../__tests__/int12-compare-summary.fixture";

const RUNS = [
  { run_id: "B", label: "#3", status: "Completed" },
  { run_id: "C", label: "#4", status: "Completed" },
];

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
vi.mock("../../paths/usePagePair", () => ({ default: () => ({}) }));
vi.mock("src/sections/common/Datasets/datasetKind", async (orig) => ({
  ...(await orig()),
  useDatasetKind: () => ({ kind: "default" }),
}));
vi.mock("src/api/develop/r2", async (orig) => ({
  ...(await orig()),
  useMatrix: (params) => ({
    data: params?.runIds?.length ? verdictMatrix : undefined,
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
});

const verdictMatrix = {
  ...MATRIX,
  rows: MATRIX.rows.map((r) => ({
    ...r,
    cells: {
      B: { ...r.cells.B, wall_ms: [1254] },
      C: { ...r.cells.C, wall_ms: [914] },
    },
  })),
};

const summary = buildCompareSummary({
  matrix: MATRIX,
  baselineId: "B",
  candidateId: "C",
  evaluators: evaluatorsOfMatrix(MATRIX),
});

function renderPage({
  pairSummary = summary,
  runIds = ["B", "C"],
  baselineId = "B",
} = {}) {
  window.history.replaceState(
    {},
    "",
    "/dashboard/develop/d1/compare/data?cand=C",
  );
  return render(
    <CompareSummaryContext.Provider
      value={{
        summary: pairSummary,
        baselineId,
        candidateId: runIds[1],
        showRows: () => {},
      }}
    >
      <ResultsVerdict
        datasetId="d1"
        runIds={runIds}
        baselineId={baselineId ?? runIds[0]}
        mode="compare"
        primaryName="answer_correctness"
        // The server's own count: rows worse on any eval for any run.
        worseAnyOf={() => 20}
      />
      <ResultsToolbar
        search=""
        onSearch={() => {}}
        show="all"
        showCounts={{ regressed: 20, improved: 17, changed: 20 }}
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
          def={{ key: "eval:answer_correctness", name: "answer_correctness" }}
          run={{ run_id: "C", label: "#4" }}
          isBaseline={false}
          baselineCounts={{ improved: 3, regressed: 4, unchanged: 13 }}
        />
      </div>
    </CompareSummaryContext.Provider>,
  );
}

const countIn = (text, re) => Number(text.match(re)?.[1]);

describe("int12 compare page: tab counts, column line and verdict agree", () => {
  it("the Worse and Better tabs, the column line and the verdict give one pair of numbers", () => {
    renderPage();
    const worseTab = countIn(
      screen.getByTestId("results-show-regressed").textContent,
      /Worse on Answer correctness \((\d+)\)/,
    );
    const betterTab = countIn(
      screen.getByTestId("results-show-improved").textContent,
      /Better \((\d+)\)/,
    );
    const line = within(screen.getByTestId("header")).getByTestId(
      "result-baseline-counts",
    ).textContent;
    const verdict = screen.getByTestId("results-verdict").textContent;
    expect(worseTab).toBe(9);
    expect(betterTab).toBe(1);
    expect(countIn(line, /(\d+) regressed/)).toBe(worseTab);
    expect(countIn(line, /(\d+) improved/)).toBe(betterTab);
    expect(countIn(verdict, /worse on Answer correctness (\d+)/)).toBe(
      worseTab,
    );
  });

  it("the verdict does not add another scope's count next to the pair's", () => {
    renderPage();
    const verdict = screen.getByTestId("results-verdict").textContent;
    expect(verdict).not.toMatch(/any eval 20/);
    expect(verdict).not.toMatch(/answer_correctness/);
  });

  it("the verdict's confidence is the summary's one word, as the Summary note says it", () => {
    renderPage();
    const verdict = screen.getByTestId("results-verdict").textContent;
    expect(verdict).toMatch(
      /Confidence: Worse beyond noise \(95% range −\d+ to −\d+ pts\)/,
    );
    expect(verdict).not.toMatch(/Confidence: medium/);
    // Red Don't ship sits only beside a drop the summary calls beyond noise.
    expect(summary.dropBeyondNoise).toBe(true);
    expect(verdict).toMatch(/Don't ship/);
  });
});

it("labels the time difference as a median comparison", () => {
  renderPage();
  expect(screen.getByTestId("results-verdict")).toHaveTextContent(
    "median time (p50) 340 ms faster",
  );
});

it("gives the reason for no confidence range with one run", () => {
  renderPage({ pairSummary: null, runIds: ["B"] });
  expect(
    screen.getByText("Confidence needs two runs to compare."),
  ).toBeInTheDocument();
});

it("does not call missing paired evidence too close to call", () => {
  renderPage({
    pairSummary: buildCompareSummary({
      matrix: { ...MATRIX, rows: [] },
      baselineId: "B",
      candidateId: "C",
    }),
  });
  expect(
    screen.getByText(
      "Confidence needs scored pass/fail results from both runs on the same rows.",
    ),
  ).toBeInTheDocument();
  expect(screen.queryByText(/too close to call/i)).toBeNull();
});

it("does not use the first column as a baseline for confidence", () => {
  renderPage({ pairSummary: null, baselineId: null });
  expect(
    screen.getByText("Confidence needs a baseline run."),
  ).toBeInTheDocument();
});

it("explains why confidence is not final while scoring is in progress", () => {
  renderPage({
    pairSummary: buildCompareSummary({
      matrix: {
        ...MATRIX,
        rows: [
          ...MATRIX.rows,
          {
            row_id: "waiting",
            cells: { B: { trials: [1] }, C: { trials: [null] } },
          },
        ],
      },
      baselineId: "B",
      candidateId: "C",
    }),
  });
  expect(screen.getByTestId("results-verdict")).toHaveTextContent(
    "Confidence is available when scoring finishes.",
  );
});

it.each([
  ["avg", 1193, "1.2 s", "Mean"],
  ["p50", 1254, "1.3 s", "Median (p50)"],
])(
  "labels the Data column's %s latency without changing the figure",
  (agg, value, formatted, label) => {
    render(
      <CompareSummaryContext.Provider value={{ summary }}>
        <ResultMetricHeader
          def={{ kind: "system", key: "ops:latency", output_type: "ms" }}
          aggregate={{ value, agg }}
        />
      </CompareSummaryContext.Provider>,
    );
    expect(screen.getByTestId("metric-header-rule")).toHaveTextContent(label);
    expect(screen.getByText(formatted)).toBeInTheDocument();
  },
);
