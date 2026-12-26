// Locks the Summary info line, disclosure details, pass/fail formatting and
// no-baseline dash contract shared with e2e/flows/dsx-walks/exp.results.summary.spec.ts.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, within } from "src/utils/test-utils";
import { adaptRunAnalysis } from "src/api/develop/analysis";
import {
  DATASET,
  EVALUATOR_VERSION,
  RUN_A,
  RUN_B,
  VERSION,
  hooks,
  idleStats,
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

const METRIC_ID = "55555555-5555-4555-8555-555555555551";
const METRIC_NAME = "walk-res51-correct";
const available = { state: "available", reason: null };
const unavailable = { state: "unavailable", reason: "Not compared here." };

const metricDefs = [
  {
    key: METRIC_ID,
    name: METRIC_NAME,
    output_type: "pass_fail",
    higher_is_better: true,
  },
];

function twoExampleAnalysis(withBaseline = true) {
  return {
    dataset_id: DATASET,
    running: false,
    runs: [
      {
        run_id: RUN_A,
        dataset_id: DATASET,
        dataset_version_id: VERSION,
        experiment_id: null,
        label: "#1",
        name: "walk-baseline",
        status: "completed",
        task_kind: "prompt",
        planned_trials: 2,
        recorded_trials: 2,
        missing_trials: 0,
      },
      {
        run_id: RUN_B,
        dataset_id: DATASET,
        dataset_version_id: VERSION,
        experiment_id: null,
        label: "#2",
        name: "walk-candidate",
        status: "completed",
        task_kind: "prompt",
        planned_trials: 2,
        recorded_trials: 2,
        missing_trials: 0,
      },
    ],
    baseline_run_id: withBaseline ? RUN_A : null,
    baseline_label: withBaseline ? "#1" : null,
    candidate_run_id: withBaseline ? RUN_B : null,
    examples_in_view: 2,
    examples_total: 2,
    scope: { complete: true, population: "full_filtered_plan" },
    metrics: [
      {
        key: METRIC_ID,
        name: METRIC_NAME,
        family: "eval",
        aggregation: "assessed_trial_mean",
        denominator_unit: "example_trial",
        higher_is_better: true,
        pass_threshold: null,
        per_run: [
          {
            run_id: RUN_A,
            value: 0.5,
            n: 2,
            expected_n: 2,
            missing_n: 0,
            unavailable_reason: null,
            evaluator_version_id: EVALUATOR_VERSION,
            ci95: null,
            score_status_counts: { assessed: 2 },
          },
          {
            run_id: RUN_B,
            value: 1,
            n: 2,
            expected_n: 2,
            missing_n: 0,
            unavailable_reason: null,
            evaluator_version_id: EVALUATOR_VERSION,
            ci95: null,
            score_status_counts: { assessed: 2 },
          },
        ],
        vs_baseline: withBaseline
          ? [
              {
                baseline_run_id: RUN_A,
                run_id: RUN_B,
                delta: 0.5,
                n: 2,
                expected_n: 2,
                ci95: null,
                p_value: null,
                significant: null,
                availability: available,
              },
            ]
          : [],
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
      groups: [],
      total: 0,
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

beforeEach(() => {
  vi.clearAllMocks();
  setPhone(false);
  idleStats();
});
afterEach(() => {
  cleanup();
  window.history.replaceState(null, "", "/");
});

describe("compare Summary sentence and pass/fail table", () => {
  it("accepts both paired and absolute fixtures through the real adapter", () => {
    expect(
      adaptRunAnalysis({ status: true, result: twoExampleAnalysis(true) }).runs,
    ).toHaveLength(2);
    expect(
      adaptRunAnalysis({ status: true, result: twoExampleAnalysis(false) })
        .runs,
    ).toHaveLength(2);
  });

  it("renders the summary sentence, disclosure details, and formatted pass/fail table for a two-example run pair", () => {
    state({ data: twoExampleAnalysis(true) });
    renderSummary({ metricDefs });

    expect(
      screen.getByRole("heading", { name: "Summary", level: 1 }),
    ).toBeVisible();

    const infoLine = screen.getByTestId("summary-info-line");
    expect(infoLine).toHaveTextContent(
      "Showing 2 of 2 examples. Averages use scored trials only.",
    );
    expect(screen.queryByTestId("summary-info-details")).toBeNull();

    const moreAbout = within(infoLine).getByRole("button", {
      name: "More about these numbers",
    });
    expect(moreAbout).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(moreAbout);
    expect(moreAbout).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("summary-info-details")).toHaveTextContent(
      /^Missing, errored and unscored trials are left out, not counted as zero\. All runs were scored with the same evaluator version\.$/,
    );

    const card = screen.getByRole("region", {
      name: `Metric ${METRIC_NAME}`,
    });
    expect(
      within(card).getByText("n = 2 · 2 trials compared"),
    ).toBeVisible();

    const table = within(card).getByRole("table", {
      name: `Values for ${METRIC_NAME}`,
    });
    const bodyRows = within(table).getAllByRole("row").slice(1);
    expect(bodyRows).toHaveLength(2);
    expect(
      within(bodyRows[0])
        .getAllByRole("cell")
        .map((cell) => cell.textContent),
    ).toEqual(["walk-baseline (#1)", "50.0%", "2 / 2", "Baseline"]);
    expect(
      within(bodyRows[1])
        .getAllByRole("cell")
        .map((cell) => cell.textContent),
    ).toEqual(["walk-candidate (#2)", "100%", "2 / 2", "+50.0 pts"]);
  });

  it("renders a dash in each difference cell when no baseline is selected", () => {
    state({ data: twoExampleAnalysis(false) });
    renderSummary({ baselineId: "none", metricDefs });

    expect(
      screen.getByRole("combobox", { name: "Analysis baseline" }),
    ).toHaveValue("none");

    const card = screen.getByRole("region", {
      name: `Metric ${METRIC_NAME}`,
    });
    expect(within(card).queryByText(/trials compared/)).toBeNull();

    const table = within(card).getByRole("table", {
      name: `Values for ${METRIC_NAME}`,
    });
    expect(
      within(table)
        .getAllByTestId("summary-delta-none")
        .map((el) => el.textContent),
    ).toEqual(["—", "—"]);
    expect(within(table).queryByText("No baseline")).toBeNull();

    const bodyRows = within(table).getAllByRole("row").slice(1);
    expect(bodyRows).toHaveLength(2);
    expect(
      within(bodyRows[0])
        .getAllByRole("cell")
        .map((cell) => cell.textContent),
    ).toEqual(["walk-baseline (#1)", "50.0%", "2 / 2", "—"]);
    expect(
      within(bodyRows[1])
        .getAllByRole("cell")
        .map((cell) => cell.textContent),
    ).toEqual(["walk-candidate (#2)", "100%", "2 / 2", "—"]);
  });
});
