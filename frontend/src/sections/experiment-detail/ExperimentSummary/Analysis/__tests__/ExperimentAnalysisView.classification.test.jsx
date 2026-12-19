import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { datasetColumnsKey } from "src/sections/develop/useDatasetColumnsLite";
import ExperimentSummaryView from "../../ExperimentSummaryView";

const http = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: http,
  endpoints: {
    develop: {
      getDatasetColumns: () => "/columns",
      datasetRuns: { analysis: () => "/analysis" },
    },
  },
}));
vi.mock("src/api/develop/runs", () => ({
  useExperimentDetail: () => ({ data: { dataset_id: DATASET, runs } }),
  shouldUseClassicSummaryFallback: () => false,
}));
vi.mock("../../../ExperimentRunHistory", () => ({
  default: () => null,
  useExperimentComparison: (items) => ({
    history: { runs: items },
    runs: items,
    linked: null,
    apart: null,
  }),
}));
vi.mock("src/api/develop/experiment-stats", () => ({
  useExperimentStats: () => ({}),
}));
vi.mock("../../ChooseWinnerDrawer", () => ({ default: () => null }));

const DATASET = "11111111-1111-4111-8111-111111111111";
const COLUMN = "22222222-2222-4222-8222-222222222222";
const ids = [
  "33333333-3333-4333-8333-333333333333",
  "44444444-4444-4444-8444-444444444444",
];
const runs = ids.map((run_id, index) => ({
  run_id,
  dataset_id: DATASET,
  dataset_version_id: DATASET,
  experiment_id: null,
  label: `#${index + 1}`,
  name: `Run ${index ? "B" : "A"}`,
  status: "completed",
  task_kind: "prompt",
  planned_trials: 9,
  recorded_trials: 9,
  missing_trials: 0,
}));
const summaries = [
  {
    precision: 2 / 3,
    recall: 0.5,
    f1: 4 / 7,
    accuracy: 5 / 8,
    tp: 2,
    fp: 1,
    tn: 3,
    fn: 2,
    n_used: 8,
    n_skipped: 1,
  },
  {
    precision: null,
    recall: null,
    f1: null,
    accuracy: null,
    tp: 0,
    fp: 0,
    tn: 0,
    fn: 0,
    n_used: 0,
    n_skipped: 9,
  },
];
const off = { state: "unavailable", reason: "Not available." };
const analysis = {
  dataset_id: DATASET,
  runs,
  running: false,
  baseline_run_id: null,
  baseline_label: null,
  candidate_run_id: null,
  examples_in_view: 9,
  examples_total: 9,
  scope: { complete: true, population: "full_filtered_plan" },
  metrics: ["Pass check", "Score"].map((name, metric) => ({
    key: name,
    name,
    family: "eval",
    aggregation: "assessed_trial_mean",
    denominator_unit: "example_trial",
    higher_is_better: true,
    pass_threshold: null,
    vs_baseline: [],
    per_run: ids.map((run_id, index) => ({
      run_id,
      value: 0.5,
      n: 9,
      expected_n: 9,
      missing_n: 0,
      unavailable_reason: null,
      evaluator_version_id: null,
      ci95: null,
      score_status_counts: { assessed: 9 },
      ...(!metric && {
        classification_summary: {
          expected_column_id: COLUMN,
          ...summaries[index],
        },
      }),
    })),
  })),
  verdicts: [],
  default_evals: [],
  breakdown_options: [],
  observed_failures: null,
  preference: null,
  human: null,
  agent: null,
  worklist: null,
  breakdown: null,
  pattern: null,
  root_causes: null,
  availability: Object.fromEntries(
    [
      "uncertainty",
      "candidate",
      "root_causes",
      "ops",
      "actions",
      "preference",
      "human",
      "agent",
      "worklist",
      "breakdown",
    ].map((key) => [key, off]),
  ),
};
let client;
let refuse;
beforeEach(() => {
  refuse = false;
  http.get.mockReset().mockImplementation(async (url, { params }) => {
    if (url === "/columns")
      return {
        data: {
          result: { columns: [{ id: COLUMN, name: "Expected result" }] },
        },
      };
    if (refuse && params.expected_column_id) throw { statusCode: 400 };
    return { data: { status: true, result: analysis } };
  });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
});
function renderSummary() {
  renderWithRouter(
    <QueryClientProvider client={client}>
      <Routes>
        <Route
          path="/experiment/:experimentId/summary"
          element={<ExperimentSummaryView />}
        />
      </Routes>
    </QueryClientProvider>,
    { route: "/experiment/example/summary?baseline=none" },
  );
}
async function selectExpected() {
  await screen.findByRole("option", { name: "Expected result" });
  fireEvent.change(screen.getByRole("combobox", { name: "Expected column" }), {
    target: { value: COLUMN },
  });
}
it.each([
  ["without refreshing", false],
  ["after a failed column refresh", true],
])(
  "defaults to none, sends and clears the selected column %s",
  async (_label, failRefresh) => {
    renderSummary();
    await screen.findByRole("region", { name: "Metric Pass check" });
    expect(
      screen.getByRole("combobox", { name: "Expected column" }),
    ).toHaveValue("");
    expect(
      screen.queryByRole("group", { name: /Classification for/ }),
    ).toBeNull();
    await selectExpected();
    await waitFor(() =>
      expect(http.get).toHaveBeenCalledWith("/analysis", {
        params: {
          runs: ids.join(","),
          baseline: "none",
          include: "root_causes",
          expected_column_id: COLUMN,
        },
      }),
    );
    await screen.findByRole("group", { name: "Classification for Run A (#1)" });
    if (failRefresh) {
      http.get.mockRejectedValueOnce(new Error("Columns unavailable"));
      await act(async () => {
        await client.refetchQueries({
          queryKey: datasetColumnsKey(DATASET),
          exact: true,
        });
      });
      expect(
        await screen.findByText("Columns could not be loaded."),
      ).toBeVisible();
      expect(
        screen.getByRole("option", { name: "Expected result" }).selected,
      ).toBe(true);
      expect(
        screen.getByRole("combobox", { name: "Expected column" }),
      ).toHaveValue(COLUMN);
      expect(
        screen.getByRole("group", { name: "Classification for Run A (#1)" }),
      ).toBeVisible();
    }
    fireEvent.change(
      screen.getByRole("combobox", { name: "Expected column" }),
      { target: { value: "" } },
    );
    expect(
      screen.queryByRole("group", { name: /Classification for/ }),
    ).toBeNull();
    await waitFor(() =>
      expect(http.get).toHaveBeenLastCalledWith("/analysis", {
        params: {
          runs: ids.join(","),
          baseline: "none",
          include: "root_causes",
        },
      }),
    );
  },
);
it("renders exact per-run percentages and confusion counts only where supplied", async () => {
  renderSummary();
  await selectExpected();
  const block = within(
    await screen.findByRole("group", { name: "Classification for Run A (#1)" }),
  );
  expect(
    block.getByText(
      "Precision 66.7% · Recall 50.0% · F1 57.1% · Accuracy 62.5%",
    ),
  ).toBeVisible();
  expect(block.getByText("TP 2 · FP 1 · TN 3 · FN 2")).toBeVisible();
  expect(block.getByText("8 used / 1 skipped")).toBeVisible();
  expect(
    within(screen.getByRole("region", { name: "Metric Score" })).queryByRole(
      "group",
    ),
  ).toBeNull();
});
it("renders undefined ratios as dashes rather than zero", async () => {
  renderSummary();
  await selectExpected();
  const block = within(
    await screen.findByRole("group", { name: "Classification for Run B (#2)" }),
  );
  expect(
    block.getByText("Precision — · Recall — · F1 — · Accuracy —"),
  ).toBeVisible();
  expect(block.getByText("TP 0 · FP 0 · TN 0 · FN 0")).toBeVisible();
  expect(block.getByText("0 used / 9 skipped")).toBeVisible();
});
it("explains a refused selection inline and allows clearing it", async () => {
  refuse = true;
  renderSummary();
  await selectExpected();
  const message =
    "The expected column or analysis selection is not supported for these runs. Choose another column or None, or check the link.";
  expect(await screen.findByText(message)).toBeVisible();
  expect(screen.getByText(message).closest('[role="alert"]')).toHaveTextContent(
    message,
  );
  expect(
    screen.queryByRole("group", { name: /Classification for/ }),
  ).toBeNull();
  fireEvent.change(screen.getByRole("combobox", { name: "Expected column" }), {
    target: { value: "" },
  });
  await screen.findByRole("region", { name: "Metric Pass check" });
  expect(screen.queryByText(message)).toBeNull();
});
