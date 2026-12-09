/* eslint-disable react/prop-types */
import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import {
  rowsPill,
  serializePills,
} from "src/sections/common/Results/filterPills";
import CompareWrapperView from "../CompareWrapperView";
import ResultsToolbar from "../results/ResultsToolbar";
import ResultsVerdict from "../results/ResultsVerdict";
import ResultMetricHeader from "../results/headers/ResultMetricHeader";
import useResultsUrlState from "../results/useResultsUrlState";

const h = vi.hoisted(() => ({
  runs: [],
  data: null,
  defs: [],
  compact: false,
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: () => {},
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/api/develop/runs", async (original) => ({
  ...(await original()),
  useDatasetRuns: () => ({ data: { results: h.runs, metric_defs: h.defs } }),
}));
vi.mock("src/api/develop/r2", async (original) => ({
  ...(await original()),
  useMatrix: ({ runIds, baselineId }) => ({
    data: runIds?.length > 1 && baselineId ? h.data : undefined,
  }),
  useRunConfigs: () => ({ data: { results: h.runs } }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: [] }),
}));
vi.mock("src/api/develop/analysis", () => ({
  useCandidateRunId: () => "C",
  useRunAnalysis: () => ({}),
}));
vi.mock("src/sections/common/Datasets/datasetKind", async (original) => ({
  ...(await original()),
  useDatasetKind: () => ({ kind: "rows" }),
}));
vi.mock("../results/RunResultsView", () => ({
  default: (props) => <DataSurface {...props} />,
}));
vi.mock("../paths/usePagePair", () => ({ default: () => ({}) }));
vi.mock("../paths/PathsView", () => ({ default: () => null }));
vi.mock("../ExperimentBar", () => ({ default: () => null }));
vi.mock("../iterate/LineageRibbon", () => ({ default: () => null }));
vi.mock("../iterate/IterateButton", () => ({ default: () => null }));
vi.mock("../iterate/IterateDock", () => ({ default: () => null }));
vi.mock("../iterate/IterateResultBanner", () => ({ default: () => null }));
vi.mock("src/sections/develop-detail/Experiment/RunActionConfirmHost", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Runs/ConfigDiffStrip", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/FormSearchField/FormSearchField", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/ux/useShortcuts", () => ({ default: () => {} }));
vi.mock("../results/FilterMenu", () => ({ default: () => null }));
vi.mock("../results/SortMenu", () => ({ default: () => null }));
vi.mock("src/sections/common/filters/HideEmptySwitch", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/CustomColumns/CustomColumnHost", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/CustomColumns/CustomSortChip", () => ({
  default: () => null,
}));
vi.mock("../matrix/useVoiceMatrix", async (original) => ({
  ...(await original()),
  default: () => null,
}));
vi.mock("../matrix/useMatrixData", async (original) => ({
  ...(await original()),
  default: () => ({
    matrix: h.data,
    allRuns: h.runs,
    inView: h.runs,
    runsById: Object.fromEntries(h.runs.map((r) => [r.run_id, r])),
  }),
}));
vi.mock("src/sections/common/MatrixRuns/MatrixRunMenu", () => ({
  default: () => ({
    columnItems: () => [],
    cellItems: () => [],
    withLines: (roles) => roles,
  }),
}));
vi.mock("../results/ResultDrawer", () => ({ default: ({ grid }) => grid }));
vi.mock("../matrix/MatrixGrid", async (original) => ({
  ...(await original()),
  default: React.forwardRef(function Grid() {
    return <Rows />;
  }),
}));
vi.mock("../matrix/MatrixHeader", async (original) => ({
  ...(await original()),
  MatrixToolbar: () => null,
}));
vi.mock("../matrix/ParetoStrip", async (original) => ({
  ...(await original()),
  default: () => null,
}));
vi.mock("../matrix/PatternCallout", async (original) => ({
  ...(await original()),
  default: () => null,
}));
vi.mock("../ExperimentSummary/Analysis/ExperimentAnalysisView", () => ({
  default: () => <SummaryNote />,
}));

// The legacy tree has no pair context. Use the note's real formatter and
// context when available so the same route test runs there too.
const summaryModule = Object.values(
  import.meta.glob("../compareSummary.js", { eager: true }),
)[0];
function SummaryNote() {
  const summary = React.useContext(
    summaryModule?.CompareSummaryContext ?? emptyContext,
  )?.summary;
  return (
    <div data-testid="pair-note">
      {summaryModule?.summaryNoteText({ summary }) ??
        "Differences are shown without significance."}
    </div>
  );
}
const emptyContext = React.createContext(null);

const CORRECT = {
  kind: "eval",
  key: "eval:answer_correctness",
  name: "answer_correctness",
  display_name: "Policy accuracy",
  output_type: "pass_fail",
};
const HELPFUL = {
  kind: "eval",
  key: "eval:helpfulness",
  name: "helpfulness",
  display_name: "Helpfulness",
  output_type: "pass_fail",
};
const SCORE = {
  kind: "eval",
  key: "eval:rubric",
  name: "rubric_score",
  display_name: "Rubric fit",
  output_type: "score",
  higher_is_better: false,
  local_metric_ids: { B: "local-b", C: "local-c" },
};
const legacyCounts = {
  improved: 17,
  regressed: 20,
  unchanged: 13,
  changed: 20,
};
function Rows() {
  const url = useResultsUrlState();
  const { search } = useLocation();
  return (
    <output data-testid="picked-rows">
      {url.pills.find((p) => p.type === "rows")?.ids?.join(",") ??
        new URLSearchParams(search).get("show") ??
        "all"}
    </output>
  );
}
function DataSurface({ runIds, baselineId, datasetId }) {
  const { patch } = useResultsUrlState();
  const cand = h.runs.find((r) => r.run_id !== baselineId);
  return (
    <>
      <ResultsVerdict
        datasetId={datasetId}
        runIds={runIds}
        baselineId={baselineId}
        mode="compare"
        primaryName="answer_correctness"
        worseAnyOf={() => 20}
        onWorse={(_, ids, label) =>
          patch({ filters: serializePills([rowsPill(ids, { label })]) })
        }
      />
      <ResultsToolbar
        search=""
        onSearch={() => {}}
        show="all"
        showCounts={legacyCounts}
        onShow={(show) => patch({ show })}
        multiRun
        compact={h.compact}
        filterView={{ datasetId, resultsView: {} }}
        onAddPill={() => {}}
        sort="order"
        onSort={() => {}}
        sortMetrics={[]}
        runs={h.runs}
        baselineId={baselineId}
      />
      {h.defs.map((def) => (
        <div key={def.key} data-testid={def.key}>
          <ResultMetricHeader
            def={def}
            run={cand}
            baselineCounts={legacyCounts}
          />
        </div>
      ))}
      <Rows />
    </>
  );
}
function row(
  n,
  { fail = false, onlyCorrectness = false, pending = false } = {},
) {
  const passed = onlyCorrectness
    ? ["answer_correctness"]
    : ["answer_correctness", "helpfulness"];
  const active = onlyCorrectness ? "answer_correctness" : "helpfulness";
  const cell = (ok, scoreId, score) => ({
    trials: [pending && scoreId === "local-c" ? null : ok ? 1 : 0],
    wall_ms: [300],
    cost_usd: [0.0013],
    passed_evals: [ok ? passed : passed.filter((id) => id !== active)],
    failed_evals: [ok ? [] : [active]],
    scores: { [scoreId]: { value: score, status: "assessed", n: 1 } },
  });
  return {
    row_id: `r${n}`,
    n,
    label: `Row ${n}`,
    cells: {
      B: cell(true, "local-b", 0.2),
      C: cell(!fail, "local-c", n === 2 ? 0.4 : 0.2),
      D: cell(false, "local-d", 0.4),
    },
  };
}
const theme = createTheme({ palette: palette("light") });
function mount(tab = "data", baseline = "B", candidate = "C") {
  return render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter
          initialEntries={[
            `/dashboard/develop/d1/compare/${tab}?runs=${h.runs.map((r) => r.run_id).join(",")}&baseline=${baseline}&cand=${candidate}`,
          ]}
        >
          <Routes>
            <Route
              path="/dashboard/develop/:dataset/compare/:tab"
              element={<CompareWrapperView tab={tab} />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}
const headerOf = (def) =>
  within(screen.getByTestId(def.key)).getByTestId("result-baseline-counts");
const verdict = () => screen.getByTestId("results-verdict");
const pairCI = (baseline, delta) => ({
  baseline_run_id: baseline,
  delta_pts: delta,
  ci95_pts: 5,
  n_paired: 4,
  significant: true,
});

beforeEach(() => {
  setLaunchOverrideForTest({ launch: true, experimentsBasic: true });
  h.runs = ["B", "C"].map((run_id, i) => ({
    run_id,
    label: `#${i + 3}`,
    status: "Completed",
    comparison_group: "g1",
    config: { kind: "prompt" },
  }));
  h.compact = false;
  h.defs = [CORRECT, HELPFUL, SCORE];
  h.data = {
    columns: { B: { label: "#3", trials: 1 }, C: { label: "#4", trials: 1 } },
    rows: [row(1, { fail: true }), row(2), row(3), row(4)],
  };
});
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

describe("the active Compare pair", () => {
  it.each([false, true])(
    "counts and opens the pair's scoped rows with compact layout %s",
    (compact) => {
      h.compact = compact;
      mount();
      if (compact) fireEvent.click(screen.getByTestId("results-show-menu"));
      const worse = screen.getByTestId(
        compact ? "results-show-item-regressed" : "results-show-regressed",
      );
      expect(worse).toHaveTextContent(/Worse.*\(1\)/);
      if (compact) expect(worse).toHaveTextContent("Overall success");
      else
        expect(screen.getByTestId("results-show-scope")).toHaveAttribute(
          "data-scope",
          "#4 vs baseline #3, Overall success",
        );
      fireEvent.click(worse);
      expect(screen.getByTestId("picked-rows")).toHaveTextContent(/^r1$/);
      expect(headerOf(CORRECT)).toHaveTextContent(
        "0 improved · 0 regressed · 4 unchanged",
      );
      expect(headerOf(HELPFUL)).toHaveTextContent(
        "0 improved · 1 regressed · 3 unchanged",
      );
      expect(headerOf(SCORE)).toHaveTextContent(
        "0 improved · 1 regressed · 3 unchanged",
      );
      expect(headerOf(SCORE)).toHaveAttribute(
        "title",
        "#4 vs baseline #3, Rubric fit",
      );
      expect(verdict()).toHaveTextContent(/worse on overall success 1/i);
      expect(verdict()).not.toHaveTextContent(
        /worse on (answer correctness|policy accuracy)/i,
      );
      fireEvent.click(
        within(verdict()).getByRole("button", { name: /See the 1 row/ }),
      );
      expect(screen.getByTestId("picked-rows")).toHaveTextContent(/^r1$/);
    },
  );

  it("toggles the exact score evaluator rows independently of overall success", () => {
    mount();
    const rubric = within(screen.getByTestId(SCORE.key));
    fireEvent.click(rubric.getByRole("button", { name: "1 regressed" }));
    expect(screen.getByTestId("picked-rows")).toHaveTextContent(/^r2$/);
    fireEvent.click(
      rubric.getByRole("button", { name: "1 regressed, filter on" }),
    );
    expect(screen.getByTestId("picked-rows")).toHaveTextContent(/^all$/);
  });

  it("names the saved evaluator when its rows are the success scope", () => {
    h.defs = [CORRECT];
    h.data.rows = [
      row(1, { fail: true, onlyCorrectness: true }),
      row(2, { onlyCorrectness: true }),
    ];
    mount();
    expect(screen.getByTestId("results-show-regressed")).toHaveTextContent(
      /Policy accuracy/,
    );
    expect(verdict()).toHaveTextContent("worse on Policy accuracy 1");
  });

  it("withholds old aggregate counts and disables pair filters while loading", () => {
    h.data = undefined;
    mount();
    expect(screen.getByTestId("results-show-regressed")).not.toHaveTextContent(
      "(20)",
    );
    expect(
      screen.getByRole("button", { name: /show rows worse/i }),
    ).toBeDisabled();
    expect(screen.queryAllByTestId("result-baseline-counts")).toHaveLength(0);
  });

  it("rounds the Best value finding in the Matrix expansion", () => {
    h.data.rows = [row(1), row(2), row(3), row(4)];
    h.data.rows.forEach(({ cells }) => {
      cells.B.cost_usd = [0.00233333333333];
      cells.C.cost_usd = [0.00133333333333];
    });
    mount("matrix");
    fireEvent.click(screen.getByTestId("verdict-more"));
    const findings = screen.getByTestId("verdict-more-popover");
    expect(findings).toHaveTextContent(
      /Best value:.*\$0\.0013 per solved task/,
    );
    expect(findings).not.toHaveTextContent("$0.00133333333333");
  });

  it("shares the served confidence decision and warning across the tabs", () => {
    mount();
    expect(verdict()).toHaveTextContent(
      /Too close to call.*Confidence: Too close to call/,
    );
    expect(verdict()).not.toHaveTextContent("Don't ship");
    cleanup();
    h.data.success_vs_baseline = { C: pairCI("B", -25), B: pairCI("C", 25) };
    mount();
    expect(verdict()).toHaveTextContent(
      /trails.*Confidence: Worse beyond noise \(95% range −30 to −20 pts\)/,
    );
    expect(screen.getByTestId("results-ship-line")).toHaveTextContent(
      /Don't ship.*#4/,
    );
    cleanup();
    mount("matrix");
    expect(screen.getByTestId("matrix-verdict")).toHaveTextContent(
      /Don't ship.*#4/,
    );
    fireEvent.click(screen.getByTestId("verdict-more"));
    expect(screen.getByTestId("verdict-more-popover")).toHaveTextContent(
      /trails.*Confidence: Worse beyond noise \(95% range −30 to −20 pts\)/,
    );
    cleanup();
    mount("summary");
    expect(screen.getByTestId("pair-note")).toHaveTextContent(
      "Worse beyond noise (95% range −30 to −20 pts)",
    );
    cleanup();
    mount("summary", "C", "B");
    expect(screen.getByTestId("pair-note")).toHaveTextContent(
      "Better beyond noise (95% range +20 to +30 pts)",
    );
  });

  it("does not substitute another run's warning while the selected run is partial", () => {
    h.runs[1] = { ...h.runs[1], status: "Running" };
    h.runs.push({ ...h.runs[0], run_id: "D", label: "#5" });
    h.data.columns.D = { label: "#5", trials: 1 };
    h.data.rows = [
      row(1, { fail: true, pending: true }),
      row(2),
      row(3),
      row(4),
    ];
    h.data.success_vs_baseline = { D: pairCI("B", -100) };
    mount("matrix");
    expect(screen.getByTestId("matrix-verdict")).toHaveTextContent("Partial");
    expect(screen.getByTestId("matrix-verdict")).not.toHaveTextContent(
      "Don't ship",
    );
  });
});
