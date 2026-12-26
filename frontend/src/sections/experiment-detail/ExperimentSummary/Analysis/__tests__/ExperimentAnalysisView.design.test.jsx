// The compare Summary reads as one designed page: styled pickers, no release
// note, one number format, and deltas coloured by the metric's direction.
import React from "react";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  renderWithRouter,
  screen,
  within,
} from "src/utils/test-utils";
import { adaptRunAnalysis } from "src/api/develop/analysis";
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
const DATASET_VERSION = "22222222-2222-4222-8222-222222222222";
const RUN_A = "33333333-3333-4333-8333-333333333333";
const RUN_B = "44444444-4444-4444-8444-444444444444";
const METRIC = "55555555-5555-4555-8555-555555555555";
const EVALUATOR_VERSION = "66666666-6666-4666-8666-666666666666";
const EXAMPLE = "77777777-7777-4777-8777-777777777777";

const available = { state: "available", reason: null };
const unavailable = { state: "unavailable", reason: "Not compared here." };

const run = (runId, label, name) => ({
  run_id: runId,
  dataset_id: DATASET,
  dataset_version_id: DATASET_VERSION,
  experiment_id: null,
  label,
  name,
  status: "completed",
  task_kind: "prompt",
  planned_trials: 2,
  recorded_trials: 2,
  missing_trials: 0,
});

const perRun = (runId, value) => ({
  run_id: runId,
  value,
  n: 2,
  expected_n: 2,
  missing_n: 0,
  unavailable_reason: null,
  evaluator_version_id: EVALUATOR_VERSION,
  ci95: null,
  score_status_counts: { assessed: 2 },
});

// The analysis read as the walk saw it: run numbers as labels, the names the
// Data tab shows, and one evaluation that #2 failed once.
function analysisWith({
  runs = [
    run(RUN_A, "#1", "Run A-gpt-4o-mini"),
    run(RUN_B, "#2", "Run B-gpt-4o-mini"),
  ],
  metricName = "output-check",
  extraMetrics = [],
} = {}) {
  return {
    dataset_id: DATASET,
    running: false,
    runs,
    baseline_run_id: RUN_A,
    baseline_label: runs[0].label,
    candidate_run_id: RUN_B,
    examples_in_view: 2,
    examples_total: 2,
    scope: { complete: true, population: "full_filtered_plan" },
    metrics: [
      {
        key: METRIC,
        name: metricName,
        family: "eval",
        aggregation: "assessed_trial_mean",
        denominator_unit: "example_trial",
        higher_is_better: true,
        pass_threshold: 0.5,
        per_run: [perRun(RUN_A, 1), perRun(RUN_B, 0.5)],
        vs_baseline: [
          {
            baseline_run_id: RUN_A,
            run_id: RUN_B,
            delta: -0.5,
            n: 2,
            expected_n: 2,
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
    observed_failures: {
      groups: [
        {
          run_id: RUN_B,
          metric: METRIC,
          failed_trials: 1,
          assessed_trials: 2,
          examples_total: 1,
          example_ids: [EXAMPLE],
          examples_has_more: false,
          causal: false,
        },
      ],
      total: 1,
      has_more: false,
      availability: available,
    },
    availability: {
      uncertainty: unavailable,
      candidate: unavailable,
      root_causes: unavailable,
      ops: unavailable,
      actions: unavailable,
      preference: unavailable,
      human: unavailable,
      agent: unavailable,
      worklist: unavailable,
      breakdown: unavailable,
    },
  };
}

let analysis;

beforeEach(() => {
  vi.clearAllMocks();
  analysis = analysisWith();
  hooks.analysis.mockImplementation(() => ({
    data: analysis,
    isLoading: false,
    isFetching: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }));
  hooks.stats.mockReturnValue({
    data: {
      column_config: [{ name: "output-check" }],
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
});

function renderSummary() {
  return renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/develop/experiment/:experimentId/summary"
        element={
          <ExperimentAnalysisView
            datasetId={DATASET}
            runIds={[RUN_A, RUN_B]}
            baselineId={RUN_A}
            mode="experiment"
          />
        }
      />
    </Routes>,
    { route: "/dashboard/develop/experiment/E1/summary" },
  );
}

const SCORE = "99999999-9999-4999-8999-999999999999";
const SPEED = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";

// A pass/fail evaluation (threshold set), a plain score and a lower-is-better
// score, each with a different run difference.
function withMetrics() {
  const base = analysisWith();
  const pair = (delta) => ({
    ...base.metrics[0].vs_baseline[0],
    delta,
  });
  const metric = (key, name, higher, threshold, values, delta) => ({
    ...base.metrics[0],
    key,
    name,
    higher_is_better: higher,
    pass_threshold: threshold,
    per_run: [perRun(RUN_A, values[0]), perRun(RUN_B, values[1])],
    vs_baseline: [pair(delta)],
  });
  return {
    ...base,
    metrics: [
      metric(METRIC, "output-check", true, 0.5, [1, 0.5], -0.5),
      metric(SCORE, "relevance", true, null, [0.9, 0.856884], -0.043116),
      metric(SPEED, "response-time", false, null, [2.5, 1.5], -1),
    ],
  };
}

const section = (name) =>
  screen.getByRole("region", { name: `Metric ${name}` });
const tones = (el) =>
  [...el.querySelectorAll("[data-tone]")].map((node) => node.dataset.tone);

describe("compare Summary design", () => {
  it("has no release-note placeholder line", () => {
    renderSummary();
    expect(screen.queryByTestId("summary-release-note")).toBeNull();
    expect(document.body.textContent).not.toMatch(
      /not available in this release/i,
    );
  });

  it("uses the product's styled select for both pickers, each with a visible label", () => {
    const { container } = renderSummary();
    const baseline = screen.getByRole("combobox", {
      name: "Analysis baseline",
    });
    const candidate = screen.getByRole("combobox", {
      name: "Analysis candidate",
    });
    expect(baseline.className).toContain("MuiNativeSelect-select");
    expect(candidate.className).toContain("MuiNativeSelect-select");
    expect(container.querySelectorAll(".MuiInputBase-root")).toHaveLength(2);
    const pickers = screen.getByRole("region", { name: "Runs compared" });
    expect(within(pickers).getByText("Baseline")).toBeVisible();
    expect(within(pickers).getByText("Candidate")).toBeVisible();
  });

  it("opens with a header naming the runs being compared", () => {
    renderSummary();
    const header = screen.getByRole("region", { name: "Runs compared" });
    expect(
      within(header).getByRole("option", { name: "Run A-gpt-4o-mini (#1)" }),
    ).toBeInTheDocument();
    expect(
      within(header).getAllByRole("option", {
        name: "Run B-gpt-4o-mini (#2)",
      })[0],
    ).toBeInTheDocument();
  });

  it("shows pass rates as percentages and other scores to two decimals", () => {
    analysis = withMetrics();
    renderSummary();
    const check = within(section("output-check"));
    expect(check.getByText("100%")).toBeVisible();
    expect(check.getByText("50.0%")).toBeVisible();
    const relevance = within(section("Relevance"));
    expect(relevance.getByText("0.90")).toBeVisible();
    expect(relevance.getByText("0.86")).toBeVisible();
    const cells = [...document.querySelectorAll("td")].map(
      (c) => c.textContent,
    );
    expect(cells.filter((text) => /\d\.\d{3,}/.test(text))).toEqual([]);
  });

  it("gives each delta its sign and unit", () => {
    analysis = withMetrics();
    renderSummary();
    expect(
      within(section("output-check")).getByText("−50.0 pts"),
    ).toBeVisible();
    expect(within(section("Relevance")).getByText("−0.04 (−5%)")).toBeVisible();
  });

  it("colours a delta by the metric's direction", () => {
    analysis = withMetrics();
    renderSummary();
    expect(tones(section("output-check"))).toEqual(["bad"]);
    expect(tones(section("Relevance"))).toEqual(["bad"]);
    // Lower is better: a drop is an improvement.
    expect(tones(section("response-time"))).toEqual(["good"]);
  });

  it("keeps an unchanged value neutral", () => {
    const equal = withMetrics();
    equal.metrics[0].vs_baseline[0].delta = 0;
    analysis = equal;
    renderSummary();
    expect(tones(section("output-check"))).toEqual(["neutral"]);
  });

  it("labels each evaluation by its own name, never as an average score", () => {
    analysis = withMetrics();
    renderSummary();
    expect(document.body.textContent).not.toMatch(/Average score/);
    expect(
      screen.getByRole("heading", { name: "response-time" }),
    ).toBeVisible();
  });

  it("shows each evaluation as a card with its mean, n and delta", () => {
    analysis = withMetrics();
    renderSummary();
    const card = within(section("output-check"));
    const table = card.getByRole("table", { name: "Values for output-check" });
    expect(within(table).getAllByRole("row")).toHaveLength(3);
    expect(within(table).getAllByText("2 / 2")).toHaveLength(2);
  });
});
