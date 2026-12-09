// Step 24: the Worse / Better / Changed chips and the evaluator column's
// `improved · regressed` line read the page's one compare summary, so they
// agree even when the server's own counts (any eval, any run) differ.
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
import { MATRIX } from "../../__tests__/int12-compare-summary.fixture";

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

const summary = buildCompareSummary({
  matrix: MATRIX,
  baselineId: "B",
  candidateId: "C",
  evaluators: evaluatorsOfMatrix(MATRIX),
});
const RUNS = [
  { run_id: "B", label: "#3" },
  { run_id: "C", label: "#4" },
];

function renderPage() {
  return render(
    <CompareSummaryContext.Provider value={{ summary, showRows: () => {} }}>
      <ResultsToolbar
        search=""
        onSearch={() => {}}
        show="all"
        // The server's counts: any eval, any run (they disagree).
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

describe("int12 compare chips and column header agree", () => {
  it("the chips count the candidate vs the baseline from the one summary", () => {
    renderPage();
    expect(screen.getByTestId("results-show-regressed").textContent).toBe(
      "Worse on Answer correctness (9)",
    );
    expect(screen.getByTestId("results-show-improved").textContent).toBe(
      "Better (1)",
    );
    expect(screen.getByTestId("results-show-changed").textContent).toBe(
      "Changed (10)",
    );
  });

  it("the column header shows the same improved and regressed numbers", () => {
    renderPage();
    expect(
      within(screen.getByTestId("header")).getByTestId("result-baseline-counts")
        .textContent,
    ).toMatch(/^1 improved · 9 regressed · 10 unchanged/);
  });

  it("the chips state their scope with the evaluator's display name", () => {
    renderPage();
    expect(
      screen.getByTestId("results-show-scope").getAttribute("data-scope"),
    ).toBe("#4 vs baseline #3, Answer correctness");
  });
});

it("lets search and filtering controls wrap within the phone toolbar", () => {
  const { container } = renderPage();
  const toolbar = container.firstElementChild;
  const responsiveWrap = [...document.styleSheets]
    .flatMap((sheet) => [...sheet.cssRules])
    .filter((rule) => rule.type === CSSRule.MEDIA_RULE)
    .flatMap((media) =>
      [...media.cssRules]
        .filter(
          (rule) => rule.selectorText && toolbar.matches(rule.selectorText),
        )
        .map((rule) => ({
          query: media.conditionText,
          value: rule.style.getPropertyValue("flex-wrap"),
        }))
        .filter(({ value }) => value),
    );

  // Wrap on phones without extending wrapping into the one-row sm layout.
  expect(responsiveWrap).toEqual([
    { query: "(max-width:599.95px)", value: "wrap" },
  ]);
  expect(getComputedStyle(toolbar).flexWrap).toBe("nowrap");
});
