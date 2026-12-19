import { describe, it, expect, beforeEach, vi } from "vitest";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";

// Mock only the axios default instance; keep the real `endpoints` so the
// URL assertions below are genuine, not a tautology against our own mock.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn() } };
});

const axiosMod = await import("src/utils/axios");
const axios = axiosMod.default;
const { endpoints } = axiosMod;
const { paths } = await import("src/routes/paths");
const { MOCK_RUNS } = await import("../_fixtures/runs");
const {
  useEnvironmentRuns,
  useRunFilterIndex,
  listRunFilterIndex,
  RUN_INDEX_MAX_CONCURRENCY,
  RUN_FILTER_INDEX_POLL_INTERVALS_MS,
  RUNS_LIST_POLL_INTERVALS_MS,
  RUN_INDEX_PAGE_SIZE,
  executionToRun,
  adaptationRun,
  automaticRunOutcome,
  mapExecutions,
  baselineRunOf,
  runSimulationTarget,
  refreshAfterRunStart,
} = await import("../runs");
const { harnessEnvironmentKey } = await import("../environment");
const { buildSummaryRow } = await import(
  "src/sections/simulate/environments/workspace/runs/summary/summaryData"
);

// Raw executions payload (the product's `results[]` shape) — capitalised
// product statuses, `success_rate` on the 0–100 scale, in the server's own
// newest-first (`-created_at`) order, with `count` = the run-test's total.
const rawExecutions = () => ({
  results: [
    {
      id: "ex-new",
      status: "Completed",
      start_time: "2026-01-14T09:12:00.000Z",
      agent_version: "v2",
      total_chats: 12,
      success_rate: 100,
      outcome_status: "passed",
    },
    {
      id: "ex-mid",
      status: "Running",
      start_time: "2026-01-13T16:40:00.000Z",
      agent_version: "v2",
      total_chats: 12,
      success_rate: 50,
      outcome_status: "running",
    },
    {
      id: "ex-old",
      status: "Failed",
      start_time: "2026-01-12T11:05:00.000Z",
      agent_version: "v1",
      total_chats: 10,
      success_rate: 70,
      outcome_status: "failed",
    },
  ],
  count: 3,
});

const makeWrapper = (
  initialEntries = ["/"],
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  }),
) => {
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={initialEntries}>{children}</MemoryRouter>
    </QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
};

beforeEach(() => {
  axios.get.mockReset();
  axios.get.mockResolvedValue({ data: rawExecutions() });
});

describe("executionToRun", () => {
  it("reads the run's verdict, pass rate and rate base from the server, the rate null when nothing was scored", () => {
    const run = executionToRun({
      id: "ex-rate",
      status: "Completed",
      outcome_passed: 6,
      outcome_failed: 2,
      outcome_errored: 2,
      outcome_skipped: 2,
      outcome_status: "failed",
      pass_rate: 75,
      graded_pass_rate: 75,
      graded_passed: 6,
      graded_measured: 8,
      trial_pass_rate: 75,
      scored: 8,
    });
    expect([
      run.passRate,
      run.scored,
      run.failed,
      run.errored,
      run.skipped,
    ]).toEqual([75, 8, 2, 2, 2]);
    const unscored = executionToRun({
      id: "ex-unscored",
      status: "Completed",
      outcome_status: "no_score",
      pass_rate: null,
      graded_pass_rate: null,
      graded_passed: 0,
      graded_measured: 0,
      trial_pass_rate: null,
      scored: 0,
    });
    expect(run.status).toBe("failed");
    expect(unscored.status).toBe("no_score");
    expect(unscored.passRate).toBeNull();
  });

  // The worked example (2 passes, 1 world error on the linked hosted run, 1
  // unlinked error), as the server serves it. The linked world error sits
  // outside both bases; the unlinked error is what tells the two rates apart:
  // the run page counts it as failed (2 of 3), the trial reliability leaves it
  // out (2 of 2).
  it("reads the run page's pass rate, never the trial reliability", () => {
    const run = executionToRun({
      id: "ex-worked",
      status: "Completed",
      outcome_status: "failed",
      graded_pass_rate: 66.67,
      graded_passed: 2,
      graded_measured: 3,
      trials_passed: 2,
      trials_evaluated: 2,
      trials_inconclusive: 2,
      trials_excluded_not_comparable: 0,
      trial_pass_rate: 100,
    });
    expect([run.passRate, run.passPassed, run.passMeasured]).toEqual([
      66.67, 2, 3,
    ]);
    // The trial counts stay on the row, for a surface labelled as reliability.
    expect([run.trialsPassed, run.trialsEvaluated]).toEqual([2, 2]);
    // The summary table's Pass column reads the same number.
    expect(buildSummaryRow(run, {}).passRate).toBe(66.67);
  });

  it("shows no pass rate when the server sends none, never the trial pass", () => {
    const run = executionToRun({
      id: "ex-older",
      status: "Completed",
      trial_pass_rate: 100,
    });
    expect(run.passRate).toBeNull();
  });

  it("maps a completed, fully-passing execution to `passed`", () => {
    const run = executionToRun({
      id: "ex-1",
      status: "Completed",
      start_time: "2026-01-14T09:12:00.000Z",
      agent_version: "v2",
      total_chats: 12,
      success_rate: 100,
    });
    expect(run.id).toBe("ex-1");
    expect(run.executionId).toBe("ex-1");
    expect(run.total).toBe(12);
    expect(run.passed).toBe(12);
    expect(run.failed).toBe(0);
    expect(run.agentVersion).toBe("v2");
    expect(run.startedAt).toBe("2026-01-14T09:12:00.000Z");
  });

  it("reads the counts of a run without per-outcome counts from its success rate", () => {
    const run = executionToRun({
      id: "ex-2",
      status: "Completed",
      total_chats: 10,
      success_rate: 70,
    });
    expect(run.passed).toBe(7);
    expect(run.failed).toBe(3);
  });

  it("falls back to `calls_attempted` for voice executions", () => {
    const run = executionToRun({
      id: "ex-5",
      status: "Completed",
      calls_attempted: 8,
      success_rate: 100,
    });
    expect(run.total).toBe(8);
  });

  it("carries the versions the run was pinned to", () => {
    const run = executionToRun({
      id: "ex-7",
      status: "Completed",
      pinned_agent_version: { id: "a4", label: "v4" },
      environment_version: { id: "e2", label: "v2" },
      suite_version: { id: "s3", label: "v3" },
      agent_differs: true,
    });
    expect(run.pinnedAgentVersion).toEqual({ id: "a4", label: "v4" });
    expect(run.environmentVersion).toEqual({ id: "e2", label: "v2" });
    expect(run.suiteVersion).toEqual({ id: "s3", label: "v3" });
    expect(run.agentDiffers).toBe(true);

    const unpinned = executionToRun({ id: "ex-8", status: "Completed" });
    expect(unpinned.environmentVersion).toBeNull();
    expect(unpinned.agentDiffers).toBe(false);
  });

  it("carries the run's split and the locked version it ran under", () => {
    const run = executionToRun({
      id: "ex-9",
      status: "Completed",
      split: "test",
      locked_version: { id: "lv1", label: "2026.11.1", locked: true },
    });
    expect(run.split).toBe("test");
    expect(run.lockedVersion).toEqual({
      id: "lv1",
      label: "2026.11.1",
      locked: true,
    });

    const whole = executionToRun({ id: "ex-10", status: "Completed" });
    expect(whole.split).toBeNull();
    expect(whole.lockedVersion).toBeNull();
  });

  it("carries the run-level duration (seconds) the summary table shows", () => {
    const run = executionToRun({
      id: "ex-6",
      status: "Completed",
      total_chats: 4,
      success_rate: 100,
      duration: 11.9,
    });
    expect(run.durationS).toBe(11.9);
  });

  it("maps the raw lifecycle to the Status column's runState", () => {
    const state = (status) =>
      executionToRun({ id: "x", status, total_chats: 1 }).runState;
    expect(state("Pending")).toBe("queued");
    expect(state("Running")).toBe("running");
    expect(state("Evaluating")).toBe("grading");
    // Its own state so a stopped run reads as cancelling, not still running.
    expect(state("Cancelling")).toBe("cancelling");
    // Its own key so the table can show a finished run green without recolouring
    // the detail header's "Completed" (finished with findings).
    expect(state("Completed")).toBe("finished");
    expect(state("Failed")).toBe("failed");
    expect(state("Cancelled")).toBe("cancelled");
  });

  it("maps an all-errored completed run with zero connected calls to error, matching runDetail", () => {
    const erroredRun = executionToRun({
      id: "ex-err",
      status: "Completed",
      outcome_passed: 0,
      outcome_failed: 0,
      outcome_errored: 2,
      connected_calls: 0,
    });
    expect(erroredRun.runState).toBe("error");

    const connectedErroredRun = executionToRun({
      id: "ex-err-connected",
      status: "Completed",
      outcome_passed: 0,
      outcome_failed: 0,
      outcome_errored: 2,
      connected_calls: 2,
    });
    expect(connectedErroredRun.runState).toBe("finished");
  });

  it("marks only a pending or running run as stoppable", () => {
    const stoppable = (status) =>
      executionToRun({ id: "x", status, total_chats: 1 }).stoppable;
    expect(stoppable("Pending")).toBe(true);
    expect(stoppable("Running")).toBe(true);
    // Grading finishes on its own; the server refuses to stop it.
    expect(stoppable("Evaluating")).toBe(false);
    // Already stopping, or finished — nothing left to stop.
    expect(stoppable("Cancelling")).toBe(false);
    expect(stoppable("Completed")).toBe(false);
    expect(stoppable("Cancelled")).toBe(false);
  });

  it("marks only a run whose evals are being graded as grading", () => {
    const grading = (status) =>
      executionToRun({ id: "x", status, total_chats: 1 }).grading;
    expect(grading("Evaluating")).toBe(true);
    for (const status of [
      "Pending",
      "Running",
      "Cancelling",
      "Completed",
      "Failed",
      "Cancelled",
    ]) {
      expect(grading(status)).toBe(false);
    }
  });

  it("leaves durationS null when the execution row has no duration", () => {
    const run = executionToRun({
      id: "ex-7",
      status: "Completed",
      total_chats: 4,
      success_rate: 100,
    });
    expect(run.durationS).toBeNull();
  });

  it("prefers authoritative trial-aware counts and preserves the Run manifest", () => {
    const run = executionToRun({
      id: "ex-trials",
      status: "Running",
      selected_scenarios: 2,
      trials: 3,
      total_calls: 6,
      completed_calls: 2,
      failed_calls: 1,
      pending_calls: 3,
      scenario_keys: ["scenario-a", "scenario-b"],
    });

    expect(run).toMatchObject({
      total: 6,
      passed: 2,
      failed: 1,
      scenarioCount: 2,
      trials: 3,
      scenarioIds: ["scenario-a", "scenario-b"],
    });
  });

  it("reads the scenario counts from the flat scenarios_* fields, with the scored ones", () => {
    const run = executionToRun({
      id: "ex-scenarios",
      scenarios_passed: 2,
      scenarios_flaky: 1,
      scenarios_failed: 1,
      scenarios_running: 2,
      scenarios_not_scored: 3,
      scenario_pass_rate: 50,
    });
    expect(run.scenarioPassRate).toBe(50);
    expect(run.scenarioCounts).toEqual({
      passed: 2,
      flaky: 1,
      failed: 1,
      running: 2,
      not_scored: 3,
      scored: 4,
    });
    expect(executionToRun({ id: "ex-old" }).scenarioCounts).toBeNull();
  });

  it("uses scenario verdicts rather than successful transport calls", () => {
    const run = executionToRun({
      id: "ex-outcomes",
      status: "Completed",
      total_calls: 6,
      completed_calls: 6,
      failed_calls: 0,
      outcome_passed: 3,
      outcome_failed: 2,
      outcome_skipped: 1,
    });

    expect(run).toMatchObject({
      total: 6,
      passed: 3,
      failed: 2,
      skipped: 1,
    });
  });

  it("carries unfinished call summaries and maps absent fields to null", () => {
    const unfinished = {
      count: 2,
      total: 5,
      reasons: [
        { reason: "stopped", count: 1 },
        { reason: "platform_error", count: 1 },
      ],
      resumable: true,
    };
    const flagged = executionToRun({
      id: "ex-unfinished",
      status: "Cancelled",
      unfinished,
    });
    expect(flagged.unfinished).toEqual(unfinished);

    const absent = executionToRun({ id: "ex-clean", status: "Completed" });
    expect(absent.unfinished).toBeNull();
  });

  it("maps status_reason timed_out on Failed and Cancelled runs ahead of stop", () => {
    expect(
      executionToRun({
        id: "ex-timeout-failed",
        status: "Failed",
        stop: null,
        status_reason: "timed_out",
      }).runState,
    ).toBe("timed_out");

    expect(
      executionToRun({
        id: "ex-timeout-cancelled",
        status: "Cancelled",
        stop: { status: "confirmed" },
        status_reason: "timed_out",
      }).runState,
    ).toBe("timed_out");
  });

  it("prefers server run_number in mapExecutions and maps default_baseline via baselineRunOf", () => {
    expect(baselineRunOf(null)).toBeNull();
    expect(baselineRunOf({})).toBeNull();
    expect(
      baselineRunOf({
        id: "ex-1",
        run_number: 1,
        graded_pass_rate: 62.5,
        scenario_pass_rate: 50,
        scenarios_flaky: 2,
      }),
    ).toEqual({
      id: "ex-1",
      executionId: "ex-1",
      ordinal: 1,
      label: "Run 1",
      passRate: 62.5,
      scenarioPassRate: 50,
      scenarioCounts: { flaky: 2 },
    });

    const mapped = mapExecutions({
      count: 2,
      results: [
        {
          id: "ex-4",
          status: "Completed",
          run_number: 4,
          default_baseline: {
            id: "ex-1",
            run_number: 1,
            graded_pass_rate: 50,
            scenario_pass_rate: 40,
            scenarios_flaky: 1,
          },
        },
        {
          id: "ex-2",
          status: "Completed",
          run_number: 2,
          default_baseline: null,
        },
      ],
    });
    expect(mapped.map((r) => [r.ordinal, r.label])).toEqual([
      [4, "Run 4"],
      [2, "Run 2"],
    ]);
    expect(mapped[0].defaultBaseline).toMatchObject({
      id: "ex-1",
      ordinal: 1,
      label: "Run 1",
      passRate: 50,
      scenarioPassRate: 40,
      scenarioCounts: { flaky: 1 },
    });
    expect(mapped[1].defaultBaseline).toBeNull();
  });
});

describe("useEnvironmentRuns", () => {
  it("invalidates the partial history KPI and filter index when its run settles", async () => {
    const client = new QueryClient();
    const kpiKey = ["test-execution-detail", "KPIS", "ex-mid"];
    const indexKey = ["run-test-executions", "rt1", "filter-index"];
    client.setQueryData(kpiKey, { total_calls: 1 });
    client.setQueryData(indexKey, { runs: [], count: 3 });
    const env = { platform: { runTestId: "rt1" } };
    const { result } = renderHook(() => useEnvironmentRuns(env), {
      wrapper: makeWrapper(["/"], client),
    });
    await waitFor(() => expect(result.current.runs.length).toBe(3));
    const final = rawExecutions();
    final.results[1].status = "Cancelled";
    final.results[1].outcome_status = "cancelled";
    axios.get.mockResolvedValueOnce({ data: final });
    await result.current.refetch();
    expect(client.getQueryState(kpiKey).isInvalidated).toBe(true);
    expect(client.getQueryState(indexKey).isInvalidated).toBe(true);
  });

  it("keeps a cold history failure distinct from a successful zero", async () => {
    const failure = new Error("history unavailable");
    axios.get.mockRejectedValueOnce(failure);
    const env = { platform: { runTestId: "rt1" } };
    const { result } = renderHook(() => useEnvironmentRuns(env), {
      wrapper: makeWrapper(),
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.count).toBeNull();
    expect(result.current.error).toBe(failure);
    axios.get.mockResolvedValueOnce({ data: { count: 0, results: [] } });
    await result.current.refetch();
    await waitFor(() => expect(result.current.count).toBe(0));
    expect(result.current.error).toBeNull();
  });

  it("fetches executions when the env carries platform.runTestId and maps them in the server's newest-first order", async () => {
    const env = {
      id: "env-1",
      platform: { runTestId: "rt1", testExecutionId: "ex1" },
    };
    const { result } = renderHook(() => useEnvironmentRuns(env, { runs: [] }), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.runs.length).toBe(3));

    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(axios.get).toHaveBeenCalledWith(
      endpoints.runTests.detailExecutions("rt1"),
      { params: { page: 1, limit: 10 }, signal: expect.any(AbortSignal) },
    );

    const [first, second, third] = result.current.runs;
    expect(first.id).toBe("ex-new");
    expect(second.id).toBe("ex-mid");
    expect(third.id).toBe("ex-old");
    expect(first.status).toBe("passed");
    expect(second.status).toBe("running");
    expect(third.status).toBe("failed");
    // Newest (server-first) → highest ordinal label, from `count`.
    expect(first.label).toBe("Run 3");
    expect(third.label).toBe("Run 1");
  });

  it("exposes the run-test's total and covered-scenario count from the payload, not the page", async () => {
    axios.get.mockResolvedValue({
      data: {
        count: 12,
        covered_scenario_count: 7,
        results: [
          {
            id: "ex-12",
            status: "Completed",
            start_time: "2026-02-03T10:00:00.000Z",
            total_chats: 5,
            success_rate: 100,
          },
          {
            id: "ex-11",
            status: "Failed",
            start_time: "2026-02-02T10:00:00.000Z",
            total_chats: 5,
            success_rate: 40,
          },
        ],
      },
    });
    const env = {
      id: "env-c",
      platform: { runTestId: "rt1", testExecutionId: "ex1" },
    };
    const { result } = renderHook(() => useEnvironmentRuns(env, { runs: [] }), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.runs.length).toBe(2));
    expect(result.current.count).toBe(12);
    expect(result.current.coveredScenarioCount).toBe(7);
  });

  it("counts the local runs and leaves covered scenarios to the client without a run-test", () => {
    const { result } = renderHook(
      () => useEnvironmentRuns({ id: "env-x" }, { runs: [] }),
      {
        wrapper: makeWrapper(),
      },
    );
    expect(result.current.count).toBe(0);
    expect(result.current.coveredScenarioCount).toBeNull();
  });

  it("stamps the server ordinal from `count`, not the page length", async () => {
    // A 3-row page out of a 12-run history: the server orders newest-first and
    // reports the run-test's total in `count`. The ordinal each row shows must
    // be its server identity number (12, 11, 10 — the same the run-detail header
    // reads), never `rows.length - index` (3, 2, 1), which diverges the moment
    // the list is paginated or a run is deleted.
    axios.get.mockResolvedValue({
      data: {
        count: 12,
        results: [
          {
            id: "ex-12",
            status: "Completed",
            start_time: "2026-02-03T10:00:00.000Z",
            total_chats: 5,
            success_rate: 100,
          },
          {
            id: "ex-11",
            status: "Failed",
            start_time: "2026-02-02T10:00:00.000Z",
            total_chats: 5,
            success_rate: 40,
          },
          {
            id: "ex-10",
            status: "Completed",
            start_time: "2026-02-01T10:00:00.000Z",
            total_chats: 5,
            success_rate: 100,
          },
        ],
      },
    });
    const env = {
      id: "env-g",
      platform: { runTestId: "rt1", testExecutionId: "ex1" },
    };
    const { result } = renderHook(() => useEnvironmentRuns(env, { runs: [] }), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.runs.length).toBe(3));
    const [first, second, third] = result.current.runs;
    expect(first.ordinal).toBe(12);
    expect(first.label).toBe("Run 12");
    expect(second.ordinal).toBe(11);
    expect(third.ordinal).toBe(10);
  });

  it("numbers a later page's runs from the total, past the earlier pages", async () => {
    // Page 2 of a 12-run history at 10 a page holds the two oldest runs.
    axios.get.mockResolvedValue({
      data: {
        count: 12,
        results: [
          {
            id: "ex-2",
            status: "Completed",
            start_time: "2026-01-02T10:00:00.000Z",
            total_chats: 5,
            success_rate: 100,
          },
          {
            id: "ex-1",
            status: "Completed",
            start_time: "2026-01-01T10:00:00.000Z",
            total_chats: 5,
            success_rate: 100,
          },
        ],
      },
    });
    const env = {
      id: "env-p",
      platform: { runTestId: "rt1", testExecutionId: "ex1" },
    };
    const { result } = renderHook(
      () => useEnvironmentRuns(env, { runs: [] }, { page: 1, pageSize: 10 }),
      { wrapper: makeWrapper() },
    );

    await waitFor(() => expect(result.current.runs.length).toBe(2));
    expect(axios.get).toHaveBeenCalledWith(expect.any(String), {
      params: { page: 2, limit: 10 },
      signal: expect.any(AbortSignal),
    });
    expect(result.current.runs.map((run) => run.label)).toEqual([
      "Run 2",
      "Run 1",
    ]);
  });

  it("keeps the current page on screen while the next one loads", async () => {
    const env = {
      id: "env-k",
      platform: { runTestId: "rt1", testExecutionId: "ex1" },
    };
    const { result, rerender } = renderHook(
      ({ page }) =>
        useEnvironmentRuns(env, { runs: [] }, { page, pageSize: 10 }),
      { wrapper: makeWrapper(), initialProps: { page: 0 } },
    );
    await waitFor(() => expect(result.current.runs.length).toBeGreaterThan(0));
    const firstPage = result.current.runs.map((run) => run.id);

    axios.get.mockReturnValue(new Promise(() => {}));
    rerender({ page: 1 });

    expect(result.current.runs.map((run) => run.id)).toEqual(firstPage);
    expect(result.current.isLoading).toBe(false);
  });

  it("keeps a pending newest run (null start_time) at the top ordinal", async () => {
    // The server already sorts by -created_at, so a just-launched run with no
    // start_time is first. Trusting that order (rather than re-sorting by
    // start_time, which sends null to the epoch and the bottom) keeps it Run N.
    axios.get.mockResolvedValue({
      data: {
        count: 2,
        results: [
          {
            id: "ex-pending",
            status: "Pending",
            start_time: null,
            total_chats: 0,
            success_rate: 0,
          },
          {
            id: "ex-done",
            status: "Completed",
            start_time: "2026-02-01T10:00:00.000Z",
            total_chats: 5,
            success_rate: 100,
          },
        ],
      },
    });
    const env = {
      id: "env-p",
      platform: { runTestId: "rt1", testExecutionId: "ex1" },
    };
    const { result } = renderHook(() => useEnvironmentRuns(env, { runs: [] }), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.runs.length).toBe(2));
    expect(result.current.runs[0].id).toBe("ex-pending");
    expect(result.current.runs[0].ordinal).toBe(2);
    expect(result.current.runs[0].label).toBe("Run 2");
  });

  it("returns envState.runs with no fetch when the env has no platform", () => {
    const envState = { runs: [{ id: "seeded", label: "Seeded" }] };
    const { result } = renderHook(
      () => useEnvironmentRuns({ id: "env-2" }, envState),
      { wrapper: makeWrapper() },
    );

    expect(axios.get).not.toHaveBeenCalled();
    expect(result.current.runs).toEqual(envState.runs);
    expect(result.current.isLoading).toBe(false);
  });

  it("renders MOCK_RUNS behind ?mockRuns=1 without fetching", () => {
    const env = {
      id: "env-3",
      platform: { runTestId: "rt1", testExecutionId: "ex1" },
    };
    const { result } = renderHook(() => useEnvironmentRuns(env, { runs: [] }), {
      wrapper: makeWrapper(["/?mockRuns=1"]),
    });

    expect(axios.get).not.toHaveBeenCalled();
    expect(result.current.runs).toEqual(MOCK_RUNS);
  });

  it("slices ids per page and keeps count equal to ids.length", async () => {
    axios.get.mockResolvedValueOnce({
      data: {
        count: 1,
        results: [
          {
            id: "ex-3",
            status: "Completed",
            run_number: 7,
          },
        ],
      },
    });
    const env = { platform: { runTestId: "rt1" } };
    const { result } = renderHook(
      () =>
        useEnvironmentRuns(
          env,
          { runs: [] },
          { page: 1, pageSize: 2, ids: ["ex-1", "ex-2", "ex-3"] },
        ),
      { wrapper: makeWrapper() },
    );

    await waitFor(() => expect(result.current.runs).toHaveLength(1));
    expect(axios.get).toHaveBeenCalledWith(
      endpoints.runTests.detailExecutions("rt1"),
      { params: { page: 1, limit: 2, ids: "ex-3" }, signal: expect.any(AbortSignal) },
    );
    expect(result.current.count).toBe(3);
    expect(result.current.runs[0].label).toBe("Run 7");
  });

  it("returns an empty slice without fetching when page is past the end of ids", () => {
    const env = { platform: { runTestId: "rt1" } };
    const { result } = renderHook(
      () =>
        useEnvironmentRuns(
          env,
          { runs: [] },
          { page: 1, pageSize: 2, ids: ["ex-1", "ex-2"] },
        ),
      { wrapper: makeWrapper() },
    );

    expect(axios.get).not.toHaveBeenCalled();
    expect(result.current.runs).toEqual([]);
    expect(result.current.count).toBe(2);
    expect(result.current.isLoading).toBe(false);
  });
});

describe("listRunFilterIndex and useRunFilterIndex", () => {
  it("concatenates multi-page summary fetches at 500 runs per page", async () => {
    axios.get
      .mockResolvedValueOnce({
        data: {
          count: 502,
          total_pages: 2,
          results: [
            { id: "r3", status: "Completed", agent_version: "v2" },
            { id: "r2", status: "Failed", status_reason: "timed_out" },
          ],
        },
      })
      .mockResolvedValueOnce({
        data: {
          count: 502,
          total_pages: 2,
          results: [{ id: "r1", status: "Completed", agent_version: "v1" }],
        },
      });

    const index = await listRunFilterIndex("rt1");

    expect(axios.get).toHaveBeenNthCalledWith(
      1,
      endpoints.runTests.detailExecutions("rt1"),
      { params: { page: 1, limit: RUN_INDEX_PAGE_SIZE, summary: true } },
    );
    expect(axios.get).toHaveBeenNthCalledWith(
      2,
      endpoints.runTests.detailExecutions("rt1"),
      { params: { page: 2, limit: RUN_INDEX_PAGE_SIZE, summary: true } },
    );
    expect(RUN_INDEX_PAGE_SIZE).toBe(500);
    expect(index.count).toBe(502);
    expect(index.runs.map((r) => [r.id, r.runState])).toEqual([
      ["r3", "finished"],
      ["r2", "timed_out"],
      ["r1", "finished"],
    ]);
  });

  it("surfaces index fetch errors and supports refetch recovery", async () => {
    const failure = new Error("index unavailable");
    axios.get.mockRejectedValueOnce(failure);
    const env = { platform: { runTestId: "rt1" } };
    const { result } = renderHook(() => useRunFilterIndex(env, { runs: [] }), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.error).toBe(failure);
    expect(result.current.runs).toEqual([]);
    expect(result.current.count).toBeNull();

    axios.get.mockResolvedValueOnce({
      data: {
        count: 1,
        total_pages: 1,
        results: [{ id: "r1", status: "Completed", agent_version: "v2" }],
      },
    });
    await result.current.refetch();
    await waitFor(() => expect(result.current.runs).toHaveLength(1));
    expect(result.current.error).toBeNull();
    expect(result.current.count).toBe(1);
  });
});

describe("refreshAfterRunStart", () => {
  it("refreshes the run's executions and the environment, whose run count just grew", () => {
    const queryClient = new QueryClient();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    refreshAfterRunStart(queryClient, "env-1", "rt-1");
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["run-test-executions", "rt-1"],
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: harnessEnvironmentKey("env-1"),
    });
  });
});

describe("runSimulationTarget", () => {
  it("routes to the product execution detail when platform ids are present", () => {
    const env = { platform: { runTestId: "rt1", testExecutionId: "ex1" } };
    expect(runSimulationTarget(env)).toBe(
      paths.dashboard.simulate.testCallDetails("rt1", "ex1"),
    );
  });

  it("routes to the product Run Simulation entry when platform ids are absent", () => {
    expect(runSimulationTarget({})).toBe(paths.dashboard.simulate.test);
    expect(runSimulationTarget(null)).toBe(paths.dashboard.simulate.test);
  });
});

describe("executionToRun capacity queue", () => {
  it("maps capacity_queue onto runState and capacityQueue without overriding timed_out", () => {
    const waiting = {
      state: "waiting_for_capacity",
      position: 3,
      reason: "org_capacity",
    };
    const row = executionToRun({
      id: "ex-wait",
      status: "Pending",
      capacity_queue: waiting,
    });
    expect(row.runState).toBe("waiting_for_capacity");
    expect(row.capacityQueue).toEqual(waiting);
    expect(row.stoppable).toBe(true);

    const timedOut = executionToRun({
      id: "ex-to",
      status: "Failed",
      status_reason: "timed_out",
      capacity_queue: waiting,
    });
    expect(timedOut.runState).toBe("timed_out");
  });
});

describe("automatic adaptation in the Runs table", () => {
  const job = (status = {}, result = {}) => ({
    job: { job_id: "adapt-1", metadata: { adaptation_result: result } },
    status,
  });
  it.each([
    [{ state: "completed" }, { composition_id: "env" }, null],
    [{ state: "completed" }, { run: { test_execution_id: "ex" } }, "started"],
    [{ state: "completed" }, { run_failure: {} }, "failed"],
    [{ state: "completed" }, { compose: {} }, "failed"],
    [{ state: "failed" }, {}, "failed"],
    [{ state: "canceled" }, {}, "cancelled"],
  ])("shares the terminal outcome for %j and %j", (status, result, outcome) => {
    const item = job(status, result);
    expect(automaticRunOutcome(item)).toBe(outcome);
    if (outcome === "failed" || outcome === "cancelled") {
      expect(adaptationRun(item)).toMatchObject({
        runState: outcome,
        canCancel: false,
      });
    }
  });
  it("keeps a durable job row without inventing an execution or measurements", () => {
    const run = adaptationRun(
      job({
        state: "provisioning",
        attempt_started_at: "2026-12-11T17:05:38Z",
      }),
    );
    expect(run).toMatchObject({
      id: "adapt-1",
      executionId: null,
      statusLabel: "Adapting",
      label: "Selected scenarios",
      runState: "booting",
      startedAt: "2026-12-11T17:05:38Z",
      canCancel: true,
    });
    expect(buildSummaryRow(run)).toMatchObject({
      executionId: null,
      tasks: null,
      scenarioCount: null,
      passRate: null,
    });
  });
  it("keeps waiting after completion until dispatch records the real execution", () => {
    expect(
      adaptationRun(job({ state: "completed" }, { composition_id: "env" })),
    ).toMatchObject({ statusLabel: "Starting", canCancel: false });
  });
  it("surfaces dispatch failure and the composed environment for recovery", () => {
    expect(
      adaptationRun(
        job(
          { state: "completed" },
          { composition_id: "env", run_failure: { message: "No capacity" } },
        ),
      ),
    ).toMatchObject({
      runState: "failed",
      statusReason: "No capacity",
      compositionId: "env",
      canCancel: false,
    });
  });
  it("does not promise automatic execution after a failure or cancel", () => {
    expect(adaptationRun(job({ state: "failed" })).statusReason).not.toContain(
      "automatically",
    );
    expect(adaptationRun(job({ state: "canceled" }))).toMatchObject({
      statusLabel: "Cancelled",
      canCancel: false,
      statusReason: "No scenarios were started.",
    });
  });
});


describe("Runs tab flat polling, AbortController, and backoff", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("skips refetching immutable historical summary pages when previous index is settled", async () => {
    const previous = {
      count: 1002,
      runs: [
        { id: "r-new", executionStatus: "running", runState: "running" },
        { id: "r-p1-old", executionStatus: "completed", runState: "completed" },
        { id: "r-p2-old", executionStatus: "completed", runState: "completed" },
        { id: "r-p3-old", executionStatus: "failed", runState: "failed" },
      ],
    };

    axios.get.mockResolvedValueOnce({
      data: {
        count: 1003,
        total_pages: 3,
        results: [
          { id: "r-brand-new", status: "Pending" },
          { id: "r-new", status: "Completed" },
          { id: "r-p1-old", status: "Completed" },
        ],
      },
    });

    const controller = new AbortController();
    const index = await listRunFilterIndex("rt1", {
      signal: controller.signal,
      previous,
    });

    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(axios.get).toHaveBeenCalledWith(
      endpoints.runTests.detailExecutions("rt1"),
      {
        params: { page: 1, limit: RUN_INDEX_PAGE_SIZE, summary: true },
        signal: controller.signal,
      },
    );
    expect(index.count).toBe(1003);
    expect(index.runs.map((r) => r.id)).toEqual([
      "r-brand-new",
      "r-new",
      "r-p1-old",
      "r-p2-old",
      "r-p3-old",
    ]);
  });

  it("refetches historical pages when count shrinks and stops on AbortSignal", async () => {
    const previous = {
      count: 1002,
      runs: [
        { id: "r-1", executionStatus: "completed" },
        { id: "r-2", executionStatus: "completed" },
      ],
    };

    const controller = new AbortController();
    axios.get.mockImplementationOnce(async () => {
      controller.abort();
      return {
        data: {
          count: 1001,
          total_pages: 3,
          results: [{ id: "r-1", status: "Completed" }],
        },
      };
    });

    await expect(
      listRunFilterIndex("rt1", { signal: controller.signal, previous }),
    ).rejects.toMatchObject({ name: "AbortError" });
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it("bounds multi-page summary fetch concurrency instead of firing unbounded Promise.all", async () => {
    let inFlight = 0;
    let maxInFlight = 0;
    const resolvers = [];

    axios.get.mockImplementation((_url, config) => {
      const page = config?.params?.page ?? 1;
      if (page === 1) {
        return Promise.resolve({
          data: {
            count: 2500,
            total_pages: 5,
            results: [{ id: "r-p1", status: "Completed" }],
          },
        });
      }
      inFlight += 1;
      maxInFlight = Math.max(maxInFlight, inFlight);
      return new Promise((resolve) => {
        resolvers.push(() => {
          inFlight -= 1;
          resolve({
            data: {
              count: 2500,
              total_pages: 5,
              results: [{ id: `r-p${page}`, status: "Completed" }],
            },
          });
        });
      });
    });

    const pending = listRunFilterIndex("rt1");
    await waitFor(() => expect(resolvers.length).toBe(RUN_INDEX_MAX_CONCURRENCY));
    expect(maxInFlight).toBe(RUN_INDEX_MAX_CONCURRENCY);

    while (resolvers.length > 0) {
      const next = resolvers.shift();
      next();
      await Promise.resolve();
      await Promise.resolve();
    }

    const index = await pending;
    expect(maxInFlight).toBeLessThanOrEqual(RUN_INDEX_MAX_CONCURRENCY);
    expect(index.runs.map((r) => r.id)).toEqual([
      "r-p1",
      "r-p2",
      "r-p3",
      "r-p4",
      "r-p5",
    ]);
  });

  it("backs off useRunFilterIndex polling on unchanged active polls and stops when settled", async () => {
    axios.get
      .mockResolvedValueOnce({
        data: { count: 1, total_pages: 1, results: [{ id: "r1", status: "Running" }] },
      })
      .mockResolvedValueOnce({
        data: { count: 1, total_pages: 1, results: [{ id: "r1", status: "Running" }] },
      })
      .mockResolvedValueOnce({
        data: { count: 1, total_pages: 1, results: [{ id: "r1", status: "Completed" }] },
      });

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const env = { platform: { runTestId: "rt-backoff" } };
    const { result } = renderHook(() => useRunFilterIndex(env, { runs: [] }), {
      wrapper: ({ children }) => (
        <MemoryRouter>
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        </MemoryRouter>
      ),
    });

    await waitFor(() => expect(result.current.runs).toHaveLength(1));
    const query = client
      .getQueryCache()
      .find({ queryKey: ["run-test-executions", "rt-backoff", "filter-index"] });
    const intervalFn = query.observers[0].options.refetchInterval;
    expect(intervalFn(query)).toBe(RUN_FILTER_INDEX_POLL_INTERVALS_MS[0]);

    await result.current.refetch();
    expect(intervalFn(query)).toBe(RUN_FILTER_INDEX_POLL_INTERVALS_MS[1]);

    await result.current.refetch();
    expect(intervalFn(query)).toBe(false);
  });

  it("backs off useEnvironmentRuns polling on unchanged active polls, resets on progress, and stops when settled", async () => {
    axios.get
      .mockResolvedValueOnce({
        data: {
          count: 1,
          results: [{ id: "e1", status: "Running", total_calls: 10, outcome_passed: 1 }],
        },
      })
      .mockResolvedValueOnce({
        data: {
          count: 1,
          results: [{ id: "e1", status: "Running", total_calls: 10, outcome_passed: 1 }],
        },
      })
      .mockResolvedValueOnce({
        data: {
          count: 1,
          results: [{ id: "e1", status: "Running", total_calls: 10, outcome_passed: 2 }],
        },
      })
      .mockResolvedValueOnce({
        data: {
          count: 1,
          results: [{ id: "e1", status: "Completed", total_calls: 10, outcome_passed: 10 }],
        },
      });

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const env = { platform: { runTestId: "rt-runs-backoff" } };
    const { result } = renderHook(() => useEnvironmentRuns(env, { runs: [] }), {
      wrapper: ({ children }) => (
        <MemoryRouter>
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        </MemoryRouter>
      ),
    });

    await waitFor(() => expect(result.current.runs).toHaveLength(1));
    const query = client
      .getQueryCache()
      .find({ queryKey: ["run-test-executions", "rt-runs-backoff", 0, 10, null] });
    const intervalFn = query.observers[0].options.refetchInterval;
    expect(intervalFn(query)).toBe(RUNS_LIST_POLL_INTERVALS_MS[0]);

    // Unchanged active poll backs off 2000 -> 4000
    await result.current.refetch();
    expect(intervalFn(query)).toBe(RUNS_LIST_POLL_INTERVALS_MS[1]);

    // Progress change (outcome_passed 1 -> 2) resets backoff to 2000
    await result.current.refetch();
    expect(intervalFn(query)).toBe(RUNS_LIST_POLL_INTERVALS_MS[0]);

    // Settled run stops polling
    await result.current.refetch();
    expect(intervalFn(query)).toBe(false);
  });
});
