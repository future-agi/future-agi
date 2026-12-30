import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import ExperimentRunTracesPanel from "../ExperimentRunTracesPanel";

vi.mock("src/generated/api-contracts/api", () => ({
  experimentRunRead: vi.fn(),
  experimentRunTracesList: vi.fn(),
}));

const { experimentRunRead, experimentRunTracesList } = await import(
  "src/generated/api-contracts/api"
);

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
