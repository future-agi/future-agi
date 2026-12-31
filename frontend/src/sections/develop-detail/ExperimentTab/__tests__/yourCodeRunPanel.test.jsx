import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import ExperimentRunTracesPanel from "../ExperimentRunTracesPanel";

vi.mock("src/generated/api-contracts/api", () => ({
  experimentRunRead: vi.fn(),
  experimentRunTracesList: vi.fn(),
  experimentRunItemsList: vi.fn(),
}));

const { experimentRunRead, experimentRunTracesList, experimentRunItemsList } =
  await import("src/generated/api-contracts/api");

const RUN = "11111111-1111-4111-8111-111111111111";
const ok = (result) => ({ data: { status: true, result }, status: 200 });

const renderPanel = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ExperimentRunTracesPanel runId={RUN} />
    </QueryClientProvider>,
  );

const trace = {
  trace_id: "trace-a1",
  root_span_id: "root-a1",
  example_id: "44444444-4444-4444-8444-444444444444",
  trial_number: 1,
  item_status: "completed",
  trace_run_id: RUN,
  project_id: "33333333-3333-4333-8333-333333333333",
  root_span_name: "experiment.trial",
  start_time: null,
  span_count: 3,
  trace_example_id: null,
  trace_trial: 1,
};

describe("the Your code run panel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    experimentRunTracesList.mockResolvedValue(
      ok({
        run_id: RUN,
        traces: [trace],
        not_joined: [],
        items_with_trace: 1,
        limit: 50,
        offset: 0,
        has_more: false,
      }),
    );
  });

  it("shows the run's pass rate and median time from its uploaded results", async () => {
    experimentRunRead.mockResolvedValue(
      ok({
        id: RUN,
        status: "completed",
        metadata: { name: "nightly" },
        label: "#1",
        ordinal: 1,
        app_url: null,
        summary: {
          passed: 2,
          total: 3,
          pass_rate: 2 / 3,
          median_latency_ms: 2000,
        },
      }),
    );
    renderPanel();
    const score = await screen.findByTestId("experiment-run-traces-score");
    expect(score).toHaveTextContent("Pass rate 66.7% (2/3)");
    expect(score).toHaveTextContent("Median time 2.0 s");
  });

  it("shows no score when the run has no result yet", async () => {
    experimentRunRead.mockResolvedValue(
      ok({
        id: RUN,
        status: "running",
        metadata: {},
        label: "#1",
        summary: {
          passed: 0,
          total: 0,
          pass_rate: null,
          median_latency_ms: null,
        },
      }),
    );
    renderPanel();
    await screen.findByTestId("experiment-run-traces-count");
    expect(
      screen.queryByTestId("experiment-run-traces-score"),
    ).not.toBeInTheDocument();
  });

  it("lets the trace table scroll sideways at a phone width so the Item column is never clipped", async () => {
    experimentRunRead.mockResolvedValue(
      ok({ id: RUN, status: "completed", metadata: {}, label: "#1" }),
    );
    renderPanel();
    const table = await screen.findByTestId("experiment-run-traces-table");
    const scroll = screen.getByTestId("experiment-run-traces-scroll");
    expect(scroll).toContainElement(table);
    expect(getComputedStyle(scroll).overflowX).toBe("auto");
  });

  it("separates pass rate from completion rate when completed rows have failed scores", async () => {
    experimentRunRead.mockResolvedValue(
      ok({
        id: RUN,
        status: "completed",
        metadata: { name: "uploaded-with-failures" },
        label: "#2",
        ordinal: 2,
        app_url: null,
        summary: {
          passed: 25,
          completed: 30,
          total: 30,
          pass_rate: 25 / 30,
          completion_rate: 1,
          scored: true,
          median_latency_ms: 1500,
        },
      }),
    );
    renderPanel();
    const score = await screen.findByTestId("experiment-run-traces-score");
    expect(score).toHaveTextContent("Pass rate 83.3% (25/30)");
    expect(score).toHaveTextContent("Completed 100.0% (30/30)");
    expect(score).toHaveTextContent("Median time 1.5 s");
  });

  // The summary as the server sends it: a completed row without a pass/fail
  // score counts as passed.
  const showSummary = async (summary) => {
    experimentRunRead.mockResolvedValue(
      ok({ id: RUN, status: "completed", metadata: {}, label: "#2", summary }),
    );
    renderPanel();
    return screen.findByTestId("experiment-run-traces-score");
  };

  it.each([
    [5, 1, "Completed 100.0% (5/5) · Median time 1.5 s"],
    [4, 0.8, "Completed 80.0% (4/5) · Median time 1.5 s"],
  ])(
    "shows completion, not a pass rate, when no row was scored (%i of 5 completed)",
    async (completed, rate, text) => {
      const score = await showSummary({
        passed: completed,
        completed,
        total: 5,
        pass_rate: rate,
        completion_rate: rate,
        scored: false,
        median_latency_ms: 1500,
      });
      expect(score.textContent).toBe(text);
    },
  );

  it("keeps a 100% pass rate when the rows were scored", async () => {
    const score = await showSummary({
      passed: 5,
      completed: 5,
      total: 5,
      pass_rate: 1,
      completion_rate: 1,
      scored: true,
      median_latency_ms: null,
    });
    expect(score.textContent).toBe("Pass rate 100.0% (5/5)");
  });
});

describe("a run whose results name no trace", () => {
  const METRIC = "55555555-5555-4555-8555-555555555555";
  const NO_TRACE = "No trace of this run is in the trace store yet.";
  const noTraces = {
    run_id: RUN,
    traces: [],
    not_joined: [],
    items_with_trace: 0,
    limit: 50,
    offset: 0,
    has_more: false,
  };
  // An evaluation of traces that already existed, as experiment_run_read answers.
  const scoringRun = (changes = {}) =>
    ok({
      id: RUN,
      status: "completed",
      metadata: {},
      label: "#8",
      model_config: { source: "traces" },
      evaluator_bindings: [
        { metric_id: METRIC, output_type_normalized: "percentage" },
      ],
      summary: {
        passed: 2,
        total: 2,
        pass_rate: 1,
        scored: false,
        median_latency_ms: null,
      },
      ...changes,
    });
  const item = (n, changes = {}) => ({
    id: `item-${n}`,
    example_id: `4444444${n}-4444-4444-8444-444444444444`,
    trial_number: 1,
    status: "completed",
    output: `answer ${n}`,
    output_truncated: false,
    error: null,
    error_truncated: false,
    score_refs: [{ metric_id: METRIC, status: "assessed", value: 0.75 }],
    ...changes,
  });
  const itemsPage = (items, changes = {}) =>
    ok({ run_id: RUN, items, offset: 0, has_more: false, ...changes });
  const rows = async () =>
    (await screen.findAllByTestId("experiment-run-item-row")).map((row) =>
      [...row.querySelectorAll("td")].map((cell) => cell.textContent),
    );

  beforeEach(() => {
    vi.clearAllMocks();
    experimentRunTracesList.mockResolvedValue(ok(noTraces));
  });

  it("shows the answer and the score of each row, and no pass rate without a verdict", async () => {
    experimentRunRead.mockResolvedValue(scoringRun());
    experimentRunItemsList.mockResolvedValue(
      itemsPage([
        item(1, {
          score_refs: [
            {
              metric_id: METRIC,
              status: "assessed",
              value: 0.75,
              explanation: "Close",
            },
          ],
        }),
        item(2, {
          output: '{"reply": "a long',
          output_truncated: true,
          score_refs: [{ metric_id: METRIC, status: "error", value: null }],
        }),
        // The stored text of a refused score names a plan.
        item(3, {
          score_refs: [
            {
              metric_id: METRIC,
              status: "error",
              value: null,
              explanation:
                "Rate limit reached. Please try again later or upgrade your plan.",
            },
          ],
        }),
      ]),
    );
    renderPanel();
    expect(await rows()).toEqual([
      ["44444441", "1", "answer 1", "0.75 · Close"],
      ["44444442", "1", '{"reply": "a long…', "Could not be scored"],
      [
        "44444443",
        "1",
        "answer 3",
        "Could not be scored · The evaluation failed: Rate limit reached. Try again later.",
      ],
    ]);
    expect(experimentRunItemsList).toHaveBeenCalledWith(
      RUN,
      { limit: 50, offset: 0, max_value_bytes: 4096 },
      expect.anything(),
    );
    expect(screen.queryByText(NO_TRACE)).not.toBeInTheDocument();
    expect(screen.queryByText(/Pass rate/)).not.toBeInTheDocument();
    expect(screen.getByTestId("experiment-run-traces-count")).toHaveTextContent(
      /^2 results$/,
    );
  });

  it("names a pass or a fail, and keeps the pass rate that counts them", async () => {
    experimentRunRead.mockResolvedValue(
      scoringRun({
        evaluator_bindings: [
          { metric_id: METRIC, output_type_normalized: "pass_fail" },
        ],
        summary: {
          passed: 1,
          total: 2,
          pass_rate: 0.5,
          scored: true,
          median_latency_ms: null,
        },
      }),
    );
    const scored = (value) => ({
      score_refs: [{ metric_id: METRIC, status: "assessed", value }],
    });
    experimentRunItemsList.mockResolvedValue(
      itemsPage([item(1, scored(1)), item(2, scored(0))]),
    );
    renderPanel();
    expect((await rows()).map((row) => row[3])).toEqual(["Passed", "Failed"]);
    expect(screen.getByTestId("experiment-run-traces-score")).toHaveTextContent(
      "Pass rate 50.0% (1/2)",
    );
  });

  it("pages through uploaded results, an error in place of an answer", async () => {
    experimentRunRead.mockResolvedValue(
      scoringRun({
        model_config: { source: "upload" },
        evaluator_bindings: [],
      }),
    );
    experimentRunItemsList.mockImplementation(async (id, { offset }) =>
      offset === 0
        ? itemsPage([item(1, { score_refs: [] })], { has_more: true })
        : itemsPage(
            [
              item(2, {
                output: null,
                error: { message: "timed out" },
                score_refs: [],
              }),
            ],
            { offset },
          ),
    );
    renderPanel();
    expect(await rows()).toEqual([["44444441", "1", "answer 1", "-"]]);
    // Nothing scores this run: only its completion is shown.
    expect(screen.getByTestId("experiment-run-traces-score")).toHaveTextContent(
      "Completed 100.0% (2/2)",
    );
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(async () =>
      expect(await rows()).toEqual([["44444442", "1", "timed out", "-"]]),
    );
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
  });

  it("says that nothing is scored yet while the evaluation waits", async () => {
    const summary = {
      passed: 0,
      total: 0,
      pass_rate: null,
      scored: false,
      median_latency_ms: null,
    };
    experimentRunRead.mockResolvedValue(
      scoringRun({ status: "queued", summary }),
    );
    renderPanel();
    expect(
      await screen.findByText(/No trace is scored yet/),
    ).toBeInTheDocument();
    expect(screen.queryByText(NO_TRACE)).not.toBeInTheDocument();
    expect(experimentRunItemsList).not.toHaveBeenCalled();
  });

  it("does not say that no trace is stored above the traces it does not list", async () => {
    experimentRunRead.mockResolvedValue(
      scoringRun({ metadata: { trace_source: { project_id: "p1" } } }),
    );
    experimentRunTracesList.mockResolvedValue(
      ok({
        ...noTraces,
        items_with_trace: 1,
        not_joined: [{ ...trace, reason: "not_found" }],
      }),
    );
    renderPanel();
    expect(
      await screen.findByText("1 recorded trace is not listed:"),
    ).toBeInTheDocument();
    expect(screen.queryByText(NO_TRACE)).not.toBeInTheDocument();
    // The run holds answers that its evaluations score in runs of their own.
    expect(screen.queryByText(/Pass rate/)).not.toBeInTheDocument();
  });
});
