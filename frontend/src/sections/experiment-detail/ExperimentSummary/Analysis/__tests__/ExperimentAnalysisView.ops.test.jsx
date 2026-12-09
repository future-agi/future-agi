// The Summary shows stored latency, token and price figures when they exist.
import React from "react";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  renderWithRouter,
  screen,
  within,
} from "src/utils/test-utils";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";
import ExperimentAnalysisView from "../ExperimentAnalysisView";

const hooks = vi.hoisted(() => ({ analysis: vi.fn(), stats: vi.fn() }));
vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunAnalysis: hooks.analysis,
}));
vi.mock("src/api/develop/experiment-stats", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentStats: hooks.stats,
}));

const DATASET = "11111111-1111-4111-8111-111111111111";
const VERSION = "22222222-2222-4222-8222-222222222222";
const RUN_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const RUN_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const EXPERIMENT_SUMMARY = "/dashboard/develop/experiment/E1/summary";

const available = { state: "available", reason: null };
const unavailable = (reason) => ({ state: "unavailable", reason });

// Two completed runs, no metrics; the reasons are the analysis read's own.
const analysis = {
  dataset_id: DATASET,
  running: false,
  runs: [RUN_A, RUN_B].map((runId, index) => ({
    run_id: runId,
    dataset_id: DATASET,
    dataset_version_id: VERSION,
    experiment_id: null,
    label: `#${index + 1}`,
    name: `Prompt ${index + 1}`,
    status: "completed",
    task_kind: "prompt",
    planned_trials: 2,
    recorded_trials: 2,
    missing_trials: 0,
  })),
  baseline_run_id: RUN_A,
  baseline_label: "#1",
  candidate_run_id: RUN_B,
  examples_in_view: 2,
  examples_total: 2,
  scope: { complete: true, population: "full_filtered_plan" },
  metrics: [],
  ops: [
    {
      key: "ops:latency",
      name: "Latency",
      family: "ops",
      higher_is_better: false,
      per_run: [
        { run_id: RUN_A, value: 200, p50: 100, p99: null, n: 2, expected_n: 2 },
        { run_id: RUN_B, value: 300, p50: 150, p99: null, n: 2, expected_n: 2 },
      ],
      vs_baseline: [
        {
          run_id: RUN_B,
          baseline_run_id: RUN_A,
          delta: 100,
          n: 2,
          n_shared: 2,
          ci95: null,
          p_value: null,
          significant: null,
          availability: available,
        },
      ],
    },
  ],
  verdicts: [],
  default_evals: [],
  breakdown_options: [],
  preference: null,
  human: null,
  agent: null,
  worklist: null,
  breakdown: null,
  pattern: null,
  root_causes: null,
  observed_failures: null,
  availability: {
    uncertainty: unavailable("Confidence intervals are not estimated."),
    candidate: available,
    root_causes: unavailable("Root causes are not projected."),
    ops: available,
    // The page must not relay this reason.
    actions: unavailable(
      "Choose winner, rescore and download need verified canonical-to-native mappings; use classic pages.",
    ),
    preference: unavailable("No preference data."),
    human: unavailable("No human scores."),
    agent: unavailable("No agent traces."),
    worklist: unavailable("No worklist."),
    breakdown: unavailable("No breakdown selected."),
  },
};

beforeEach(() => {
  vi.clearAllMocks();
  // The staging build is a launch build, so the scope notice renders.
  setLaunchOverrideForTest({
    launch: true,
    experimentsBasic: true,
    madeReal: madeRealSurfaceIds(),
  });
  hooks.analysis.mockImplementation((_datasetId, { runIds }) => ({
    data: runIds.length ? analysis : undefined,
    isLoading: false,
    isFetching: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }));
  hooks.stats.mockReturnValue({
    data: {
      column_config: [{ name: "Accuracy" }],
      table_data: [],
      metadata: { is_winner_chosen: false },
    },
    isPending: false,
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  });
});

afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

function renderSummary(path) {
  return renderWithRouter(
    <Routes>
      <Route path="/dashboard/develop">
        <Route
          path="experiment/:experimentId/summary"
          element={
            <ExperimentAnalysisView
              datasetId={DATASET}
              runIds={[RUN_A, RUN_B]}
              baselineId={RUN_A}
              mode="experiment"
            />
          }
        />
        <Route
          path=":dataset/compare/summary"
          element={
            <ExperimentAnalysisView
              datasetId={DATASET}
              runIds={[RUN_A, RUN_B]}
              mode="compare"
            />
          }
        />
      </Route>
    </Routes>,
    { route: path },
  );
}

describe("Summary latency and price figures", () => {
  it("shows the latency table in place of the not-compared notice", () => {
    renderSummary(EXPERIMENT_SUMMARY);
    expect(screen.getByText("Median latency (p50)")).toBeInTheDocument();
    expect(screen.getByText("Latency and price")).toBeInTheDocument();
    expect(screen.queryByText(/not compared here/i)).toBeNull();
  });

  it("says once how many rows the latency figures rest on when every run has the same count", () => {
    renderSummary(EXPERIMENT_SUMMARY);
    const counts = screen.getAllByTestId("ops-latency-n");
    expect(counts.map((node) => node.textContent)).toEqual(["n = 2"]);
  });

  it("names the median and its percentile together", () => {
    renderSummary(EXPERIMENT_SUMMARY);
    expect(screen.getByText("Median latency (p50)")).toBeInTheDocument();
    expect(screen.getByText("99th percentile")).toBeInTheDocument();
    expect(screen.queryByText("p50 latency")).toBeNull();
    expect(screen.queryByText("p99")).toBeNull();
  });

  it("names each run in the table, not just its number", () => {
    renderSummary(EXPERIMENT_SUMMARY);
    const table = screen.getByText("Median latency (p50)").closest("table");
    expect(within(table).queryByText(/^#\d+$/)).toBeNull();
  });

  it("gives each run in the table the same colour dot as the metric cards", () => {
    renderSummary(EXPERIMENT_SUMMARY);
    const table = screen.getByText("Median latency (p50)").closest("table");
    const dots = [...table.querySelectorAll("tbody span[aria-hidden]")];
    expect(dots.length).toBeGreaterThan(0);
    dots.forEach((dot) => expect(dot.style.backgroundColor).not.toBe(""));
  });

  it("uses the same fixed column grid as the metric cards", () => {
    renderSummary(EXPERIMENT_SUMMARY);
    const table = screen.getByText("Median latency (p50)").closest("table");
    expect(getComputedStyle(table).tableLayout).toBe("fixed");
    expect(table.querySelectorAll("colgroup col").length).toBeGreaterThan(3);
  });

  it("uses Price for the price figure", () => {
    renderSummary(EXPERIMENT_SUMMARY);
    expect(screen.getByText("Price / row")).toBeInTheDocument();
    expect(screen.getByText("Total price")).toBeInTheDocument();
    expect(screen.queryByText(/cost/i)).toBeNull();
  });

  it("renders the tokens row when only tokens are stored", () => {
    const tokensOnly = {
      ...analysis,
      ops: [
        {
          key: "ops:tokens",
          name: "Tokens",
          family: "ops",
          higher_is_better: false,
          per_run: [RUN_A, RUN_B].map((runId, i) => ({
            run_id: runId,
            value: 10 * (i + 1),
            n: 2,
            expected_n: 2,
          })),
          vs_baseline: [],
        },
      ],
    };
    hooks.analysis.mockImplementation((_datasetId, { runIds }) => ({
      data: runIds.length ? tokensOnly : undefined,
      isLoading: false,
      isFetching: false,
      isError: false,
      error: null,
      refetch: vi.fn(),
    }));
    renderSummary(EXPERIMENT_SUMMARY);
    expect(screen.getByText("Tokens / row")).toBeInTheDocument();
    expect(screen.getByText("20")).toBeInTheDocument();
  });

  it("says when a run's price total is withheld for missing prices", () => {
    const partial = {
      ...analysis,
      runs: analysis.runs.map((run, i) => ({
        ...run,
        cost_total: i === 0 ? 1.5 : null,
        cost_n: i === 0 ? 2 : 1,
        cost_expected_n: 2,
      })),
      ops: [
        ...analysis.ops,
        {
          key: "ops:cost",
          name: "Price",
          family: "ops",
          higher_is_better: false,
          per_run: [RUN_A, RUN_B].map((runId, i) => ({
            run_id: runId,
            value: 0.75,
            n: i === 0 ? 2 : 1,
            expected_n: 2,
          })),
          vs_baseline: [],
        },
      ],
    };
    hooks.analysis.mockImplementation((_datasetId, { runIds }) => ({
      data: runIds.length ? partial : undefined,
      isLoading: false,
      isFetching: false,
      isError: false,
      error: null,
      refetch: vi.fn(),
    }));
    renderSummary(EXPERIMENT_SUMMARY);
    expect(screen.getByText("price on 1 of 2 rows")).toBeInTheDocument();
  });

  it("price precision: a tiny price reads in two significant digits", () => {
    const partial = {
      ...analysis,
      runs: analysis.runs.map((run, i) => ({
        ...run,
        cost_total: i === 0 ? 0.000421052631579 : 0.000421052631579,
        cost_n: i === 0 ? 2 : 1,
        cost_expected_n: 2,
      })),
      ops: [
        ...analysis.ops,
        {
          key: "ops:cost",
          name: "Price",
          family: "ops",
          higher_is_better: false,
          per_run: [RUN_A, RUN_B].map((runId, i) => ({
            run_id: runId,
            value: 0.000421052631579,
            n: i === 0 ? 2 : 1,
            expected_n: 2,
          })),
          vs_baseline: [],
        },
      ],
    };
    hooks.analysis.mockImplementation((_datasetId, { runIds }) => ({
      data: runIds.length ? partial : undefined,
      isLoading: false,
      isFetching: false,
      isError: false,
      error: null,
      refetch: vi.fn(),
    }));
    renderSummary(EXPERIMENT_SUMMARY);
    expect(screen.queryByText(/0\.000421052/)).toBeNull();
    expect(screen.getAllByText("$0.00042").length).toBeGreaterThan(0);
  });
});

it("puts the mean latency difference under its own label, not under the median", () => {
  renderSummary(EXPERIMENT_SUMMARY);
  const table = screen.getByRole("table", { name: "Latency and price by run" });
  const headers = within(table).getAllByRole("columnheader");
  const meanDiff = headers.findIndex(
    (header) => header.textContent === "Mean difference vs baseline",
  );
  expect(meanDiff).toBeGreaterThan(0);
  const candidate = within(table).getByRole("row", { name: /Prompt 2/ });
  const cells = within(candidate).getAllByRole("cell");
  expect(cells[meanDiff]).toHaveTextContent("+100 ms");
  expect(
    cells[
      headers.findIndex(
        (header) => header.textContent === "Median latency (p50)",
      )
    ],
  ).toHaveTextContent(/^150 ms$/);
});
