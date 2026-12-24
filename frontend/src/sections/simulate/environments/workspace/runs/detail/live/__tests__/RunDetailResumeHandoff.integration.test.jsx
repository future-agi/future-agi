import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import {
  LIVE_RUN_STATUS,
  LIVE_SOCKET_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun";
import { RUN_COST_STATE } from "src/api/simulate-environments/runCost";
import { runSummaryKey } from "src/api/simulate-environments/runCalls";

const axiosGet = vi.fn();
const axiosPost = vi.fn();
const useLiveRunSocket = vi.fn();
const useRunDetail = vi.fn();
const useRunCalls = vi.fn();

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => axiosGet(...args),
      post: (...args) => axiosPost(...args),
    },
  };
});

vi.mock("src/hooks/useLiveRunSocket", () => ({
  useLiveRunSocket: (...args) => useLiveRunSocket(...args),
}));

vi.mock("src/api/simulate-environments/runDetail", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useRunDetail: (...args) => useRunDetail(...args),
    useRunCalls: (...args) => useRunCalls(...args),
    useOptimizationRuns: () => ({ runs: [] }),
    useDebugAnalysis: () => ({
      analysis: { status: "not_requested" },
      isLoading: false,
    }),
  };
});

vi.mock("src/api/simulate-environments/runCalls", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useRunCalls: (...args) => useRunCalls(...args),
  };
});

vi.mock("src/api/simulate-environments/fixRuns", async (importOriginal) => ({
  ...(await importOriginal()),
  useFixLaunchOptions: () => ({ options: undefined }),
}));

vi.mock(
  "src/api/simulate-environments/runAnalytics",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useRunReliability: () => ({ reliability: null, isLoading: false }),
  }),
);

vi.mock("src/api/simulate-environments/codingAgent", () => ({
  useCodingAgentAttemptsEnabled: () => false,
}));

vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: (feature) => ({
    allowed: feature === "simulate.liveView",
    isLoading: false,
    isError: false,
  }),
}));

vi.mock("../../../../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true, canRun: true }),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

// Stub only unrelated off-tab drawers/charts; keep RunDetail, useLiveRun,
// useResumeRun, useRerunCallsInRun, useLiveToResultsHandoff, RunResultsHeader,
// LiveStopBanner, and RunTraceTable real.
vi.mock("../../RunAnalytics", () => ({ default: () => null }));
vi.mock("../../RunReport", () => ({ default: () => null }));
vi.mock("../../CallDrawer", () => ({ default: () => null }));
vi.mock("../../AllEvaluationsDrawer", () => ({
  default: ({ open, onRerun }) =>
    open ? (
      <button
        type="button"
        onClick={() => onRerun?.([{ id: "eval-1", name: "Politeness" }])}
      >
        Select eval to regrade
      </button>
    ) : null,
}));
vi.mock("../../RunEvalDialogs", () => ({
  default: ({ confirming, onConfirm }) =>
    confirming ? (
      <button type="button" onClick={() => onConfirm?.(confirming)}>
        Confirm run evals
      </button>
    ) : null,
}));
vi.mock("../../TestRepairedBanner", () => ({ default: () => null }));
vi.mock("../../fixmyagent/FixMyAgentDrawer", () => ({ default: () => null }));
vi.mock("../../fixmyagent/LaunchOptimizationDrawer", () => ({
  default: () => null,
}));
vi.mock("../../fixmyagent/CodingAgentBriefDrawer", () => ({
  default: () => null,
}));
vi.mock("../../fixmyagent/OptimizationRunsList", () => ({
  default: () => null,
}));
vi.mock("../../../../evals/AddEvaluationDrawer", () => ({
  default: () => null,
}));
vi.mock("../../../../evals/AddEvalsDrawer", () => ({ default: () => null }));
vi.mock("../../../../improvements/LaunchFixDialog", () => ({
  default: () => null,
}));

const RunDetail = (await import("../../RunDetail")).default;

const theme = createTheme({
  palette: palette("light"),
  typography,
});

const ENV = { id: "env-1", name: "Airline Rebooking Assistant", platform: {} };
const EXECUTION_ID = "ex-resume-1";

const STOPPED_SNAPSHOT = {
  cursor: "cur-stopped",
  server_now: "2026-12-04T10:17:00.000Z",
  run: {
    test_execution_id: EXECUTION_ID,
    run_test_id: "rt-1",
    ordinal: 3,
    status: LIVE_RUN_STATUS.STOPPED,
    started_at: "2026-12-04T10:00:00.000Z",
    ended_at: "2026-12-04T10:16:10.000Z",
    versions: {
      agent_label: "v4",
      environment_label: "v3",
      suite_label: "v7",
    },
    counts: {
      total: 2,
      done: 1,
      passed: 1,
      failed: 0,
      not_scored: 0,
      interrupted: 1,
      not_started: 0,
      queued: 0,
      running: 0,
      grading: 0,
    },
    stops: [
      {
        status: "confirmed",
        kind: "sandbox",
        requested_at: "2026-12-04T10:16:00.000Z",
        confirmed_at: "2026-12-04T10:16:10.000Z",
        confirmed_by: "sandbox_gone",
      },
    ],
  },
  trials: [
    {
      call_execution_id: "c-done",
      scenario_key: "alt-flights__t1",
      scenario_name: "Alternative flights on same route",
      state: LIVE_TRIAL_STATE.DONE,
      verdict: LIVE_TRIAL_VERDICT.PASSED,
    },
    {
      call_execution_id: "c-int",
      scenario_key: "baggage__t1",
      scenario_name: "Confirm baggage transfer",
      state: LIVE_TRIAL_STATE.INTERRUPTED,
      verdict: null,
    },
  ],
};

const RUNNING_SNAPSHOT = {
  ...STOPPED_SNAPSHOT,
  cursor: "cur-running",
  server_now: "2026-12-04T10:18:00.000Z",
  run: {
    ...STOPPED_SNAPSHOT.run,
    status: LIVE_RUN_STATUS.RUNNING,
    ended_at: null,
    counts: {
      total: 2,
      done: 1,
      passed: 1,
      failed: 0,
      not_scored: 0,
      interrupted: 0,
      not_started: 0,
      queued: 0,
      running: 1,
      grading: 0,
    },
  },
  trials: [
    STOPPED_SNAPSHOT.trials[0],
    {
      call_execution_id: "c-int",
      scenario_key: "baggage__t1",
      scenario_name: "Confirm baggage transfer",
      state: LIVE_TRIAL_STATE.RUNNING,
      verdict: null,
    },
  ],
};

const COST_PAYLOAD = {
  credits_total: 14.5,
  state: RUN_COST_STATE.PROVISIONAL,
  final_reason: "Waiting for usage seal.",
  by_action: [
    {
      action: "voice_call",
      quantity: 10,
      unit: "minutes",
      rate: 1.45,
      credits: 14.5,
      share: 1,
    },
  ],
  not_in_total: [],
  history: [],
};

const DONE_ROW = {
  id: "c-done",
  goal: "Rebooking",
  scenario: "Alternative flights on same route",
  sourceScenario: "Alternative flights on same route",
  sourceScenarioKey: "alt-flights__t1",
  persona: "Frequent flyer",
  personaDetails: { name: "Frequent flyer" },
  status: "passed",
  durationMs: 90000,
  turns: 6,
  latencyMs: 380,
  evalResults: [],
  subGoalResults: [],
  requiredEvalsFailed: [],
};

describe("RunDetail real useLiveRun resume & rerun cache invalidation", () => {
  beforeEach(() => {
    axiosGet.mockReset();
    axiosPost.mockReset();
    useLiveRunSocket.mockReset();
    useRunDetail.mockReset();
    useRunCalls.mockReset();

    useLiveRunSocket.mockReturnValue({
      status: LIVE_SOCKET_STATUS.CLOSED,
    });

    useRunDetail.mockReturnValue({
      identity: {
        ordinal: 3,
        letter: "3",
        color: "#00A76F",
        status: "cancelled",
        runState: "stopped",
        agent: "Airline Rebooking Assistant",
        agentVersion: "v4",
        resumable: true,
        resume: { resumable: true, finished: 1, unfinished: 1 },
        trials: 1,
      },
      stats: { total: 2, passed: 1, failed: 0, connected: 1, failingCalls: 0 },
      isLoading: false,
      error: null,
    });

    useRunCalls.mockReturnValue({
      tasks: [DONE_ROW],
      columns: [],
      count: 1,
      groups: [
        {
          label: "Rebooking",
          count: 1,
          passed: 1,
          measured: 1,
          passRate: 100,
          agg: { evals: {} },
          rows: [DONE_ROW],
        },
      ],
      facets: {},
      levelLabels: {},
      statusCounts: { passed: 1, cancelled: 1 },
      totalPages: 1,
      agentType: "chat",
      runActive: false,
      isLoading: false,
      isFirstLoad: false,
      error: null,
    });
  });

  function renderRealRunDetail() {
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    return {
      queryClient,
      ...render(
        <ThemeProvider theme={theme}>
          <QueryClientProvider client={queryClient}>
            <MemoryRouter
              initialEntries={[
                `/dashboard/simulate/environments/env-1/runs/rt-1/${EXECUTION_ID}`,
              ]}
            >
              <RunDetail
                env={ENV}
                backed
                testId="rt-1"
                executionId={EXECUTION_ID}
                onStartRun={vi.fn()}
              />
            </MemoryRouter>
          </QueryClientProvider>
        </ThemeProvider>,
      ),
    };
  }

  it("resuming a stopped run invalidates liveRunKey, reconnects streaming, and clears the Stopped header & finished-only filter", async () => {
    let liveFetchCount = 0;
    axiosGet.mockImplementation(async (url) => {
      if (String(url).includes("/live/")) {
        liveFetchCount += 1;
        return {
          data: liveFetchCount === 1 ? STOPPED_SNAPSHOT : RUNNING_SNAPSHOT,
        };
      }
      if (String(url).includes("/resume-plan/")) {
        return {
          data: {
            unfinished: [
              {
                scenario_key: "baggage__t1",
                scenario_name: "Confirm baggage transfer",
                trial_index: 1,
              },
            ],
            finished_count: 1,
            external_action_tools: [],
          },
        };
      }
      if (String(url).includes("/cost/")) {
        return { data: COST_PAYLOAD };
      }
      return { data: {} };
    });
    axiosPost.mockResolvedValueOnce({ data: { success_count: 1 } });

    renderRealRunDetail();

    await waitFor(() => {
      expect(screen.getByTestId("run-results-header")).toBeInTheDocument();
    });
    expect(screen.getByTestId("run-results-status-chip")).toHaveTextContent(
      "Stopped",
    );
    expect(useLiveRunSocket).toHaveBeenLastCalledWith(
      EXECUTION_ID,
      expect.objectContaining({
        enabled: false,
      }),
    );
    expect(useRunCalls).toHaveBeenCalledWith(
      EXECUTION_ID,
      expect.objectContaining({
        filters: expect.objectContaining({
          trial_scope: ["finished"],
          call_execution_id: ["c-done"],
        }),
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: "Run again" }));
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /Retry 1 interrupted/i }),
    );
    const confirmRetryButton = await screen.findByRole("button", {
      name: "Retry 1",
    });
    await waitFor(() => {
      expect(confirmRetryButton).toBeEnabled();
    });
    fireEvent.click(confirmRetryButton);

    await waitFor(() => {
      expect(axiosPost).toHaveBeenCalledWith(
        expect.stringContaining(EXECUTION_ID),
        { rerun_type: "call_and_eval", unfinished_only: true },
      );
    });

    await waitFor(
      () => {
        expect(liveFetchCount).toBeGreaterThanOrEqual(2);
        expect(screen.queryByTestId("run-results-header")).toBeNull();
        expect(screen.getByTestId("live-run-view")).toBeInTheDocument();
      },
      { timeout: 10000 },
    );

    expect(useLiveRunSocket).toHaveBeenLastCalledWith(
      EXECUTION_ID,
      expect.objectContaining({
        enabled: true,
      }),
    );
    expect(useRunCalls).toHaveBeenLastCalledWith(
      EXECUTION_ID,
      expect.objectContaining({
        enabled: false,
      }),
    );
  });

  it("re-running selected calls invalidates liveRunKey, reconnects streaming, and clears the terminal finished-only filter", async () => {
    let liveFetchCount = 0;
    axiosGet.mockImplementation(async (url) => {
      if (String(url).includes("/live/")) {
        liveFetchCount += 1;
        return {
          data: liveFetchCount === 1 ? STOPPED_SNAPSHOT : RUNNING_SNAPSHOT,
        };
      }
      if (String(url).includes("/cost/")) {
        return { data: COST_PAYLOAD };
      }
      return { data: {} };
    });
    axiosPost.mockResolvedValueOnce({ data: { success_count: 1 } });

    renderRealRunDetail();

    await waitFor(() => {
      expect(screen.getByTestId("run-results-header")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByLabelText("Expand all"));
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: "Select Alternative flights on same route",
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: /^Re-run/ }));
    await waitFor(() => {
      expect(
        screen.getByRole("menuitem", { name: /Re-run in this run/i }),
      ).not.toHaveAttribute("aria-disabled", "true");
    });
    fireEvent.click(
      screen.getByRole("menuitem", { name: /Re-run in this run/i }),
    );

    await waitFor(() => {
      expect(axiosPost).toHaveBeenCalledWith(
        expect.stringContaining(EXECUTION_ID),
        { rerun_type: "call_and_eval", call_execution_ids: ["c-done"] },
      );
    });

    await waitFor(() => {
      expect(liveFetchCount).toBeGreaterThanOrEqual(2);
      expect(screen.queryByTestId("run-results-header")).toBeNull();
      expect(screen.getByTestId("live-run-view")).toBeInTheDocument();
    });

    expect(useLiveRunSocket).toHaveBeenLastCalledWith(
      EXECUTION_ID,
      expect.objectContaining({
        enabled: true,
      }),
    );
    expect(useRunCalls).toHaveBeenLastCalledWith(
      EXECUTION_ID,
      expect.objectContaining({
        enabled: false,
      }),
    );
  });

  it("Run evals from a terminal run with cached final cost clears Completed during evaluating and refreshes live status and final cost after grading settles", async () => {
    const COMPLETED_BEFORE = {
      ...STOPPED_SNAPSHOT,
      cursor: "cur-completed-1",
      run: {
        ...STOPPED_SNAPSHOT.run,
        status: LIVE_RUN_STATUS.COMPLETED,
        stops: [],
        counts: {
          ...STOPPED_SNAPSHOT.run.counts,
          total: 2,
          done: 2,
          passed: 1,
          failed: 1,
          interrupted: 0,
        },
      },
      trials: [
        STOPPED_SNAPSHOT.trials[0],
        {
          ...STOPPED_SNAPSHOT.trials[1],
          state: LIVE_TRIAL_STATE.DONE,
          verdict: LIVE_TRIAL_VERDICT.FAILED,
        },
      ],
    };
    const COMPLETED_AFTER = {
      ...COMPLETED_BEFORE,
      cursor: "cur-completed-2",
      run: {
        ...COMPLETED_BEFORE.run,
        counts: {
          ...COMPLETED_BEFORE.run.counts,
          passed: 2,
          failed: 0,
        },
      },
      trials: [
        COMPLETED_BEFORE.trials[0],
        {
          ...COMPLETED_BEFORE.trials[1],
          verdict: LIVE_TRIAL_VERDICT.PASSED,
        },
      ],
    };
    const FINAL_COST_BEFORE = {
      ...COST_PAYLOAD,
      state: RUN_COST_STATE.FINAL,
      final_reason: "All usage events settled.",
      credits_total: 14.5,
      by_action: [
        {
          action: "voice_call",
          quantity: 10,
          unit: "minutes",
          rate: 1.45,
          credits: 14.5,
          share: 1,
        },
      ],
      history: [
        {
          at: "2026-12-04T10:15:00.000Z",
          event: "Initial simulation run",
          credits: 14.5,
        },
      ],
    };
    const FINAL_COST_AFTER = {
      ...FINAL_COST_BEFORE,
      credits_total: 18.25,
      by_action: [
        {
          action: "voice_call",
          quantity: 10,
          unit: "minutes",
          rate: 1.45,
          credits: 14.5,
          share: 14.5 / 18.25,
        },
        {
          action: "evals",
          quantity: 2,
          unit: "evaluations",
          rate: 1.875,
          credits: 3.75,
          share: 3.75 / 18.25,
        },
      ],
      history: [
        ...FINAL_COST_BEFORE.history,
        {
          at: "2026-12-04T10:20:00.000Z",
          event: "Re-graded evaluations",
          credits: 3.75,
        },
      ],
    };

    let phase = "initial";
    let liveFetchCount = 0;
    let costFetchCount = 0;

    useRunDetail.mockImplementation((_runTestId, executionId) => {
      const summaryQuery = useQuery({
        queryKey: runSummaryKey(executionId),
        queryFn: async () => {
          if (phase === "evaluating") {
            return {
              executionStatus: "evaluating",
              status: "running",
              runState: "grading",
              scoringPending: true,
            };
          }
          return {
            executionStatus: "completed",
            status: "completed",
            runState: "completed",
            scoringPending: false,
          };
        },
      });
      const state = summaryQuery.data ?? {
        executionStatus: "completed",
        status: "completed",
        runState: "completed",
        scoringPending: false,
      };
      return {
        identity: {
          id: executionId,
          ordinal: 3,
          letter: "C",
          color: "#0066CC",
          status: state.status,
          executionStatus: state.executionStatus,
          runState: state.runState,
          scoringPending: state.scoringPending,
          agentVersion: "v4",
          environmentVersion: "v3",
          stoppable: false,
          trials: 1,
          resume: { resumable: false, unfinished: 0, finished: 2, history: [] },
        },
        stats: {
          total: 2,
          connected: 2,
          failingCalls: phase === "settled" ? 0 : 1,
          failed: phase === "settled" ? 0 : 1,
          agentType: "voice",
        },
        isLoading: false,
      };
    });

    axiosGet.mockImplementation(async (url) => {
      if (String(url).includes("/live/")) {
        liveFetchCount += 1;
        return {
          data: phase === "settled" ? COMPLETED_AFTER : COMPLETED_BEFORE,
        };
      }
      if (String(url).includes("/cost/")) {
        costFetchCount += 1;
        return {
          data: phase === "settled" ? FINAL_COST_AFTER : FINAL_COST_BEFORE,
        };
      }
      return { data: {} };
    });
    axiosPost.mockImplementation(async () => {
      phase = "evaluating";
      return { data: { call_execution_count: 2 } };
    });

    const { queryClient } = renderRealRunDetail();

    await waitFor(() => {
      expect(screen.getByTestId("run-results-header")).toBeInTheDocument();
      expect(screen.getByTestId("run-results-cost-button")).toHaveTextContent(
        "14.5 credits · final",
      );
    });
    expect(screen.getByTestId("run-results-status-chip")).toHaveTextContent(
      "Completed",
    );
    expect(screen.getByTestId("run-results-pass-rate")).toHaveTextContent(
      "50% passed",
    );
    expect(liveFetchCount).toBe(1);
    expect(costFetchCount).toBe(1);

    fireEvent.click(screen.getByRole("button", { name: /Run evals/i }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Select eval to regrade" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Confirm run evals" }),
    );

    await waitFor(() => {
      expect(axiosPost).toHaveBeenCalledWith(
        expect.stringContaining(`/runs/${EXECUTION_ID}/evaluations/run/`),
        { eval_config_ids: ["eval-1"] },
      );
      expect(screen.queryByTestId("run-results-header")).toBeNull();
      expect(screen.getByText("Grading")).toBeInTheDocument();
    });
    expect(liveFetchCount).toBeGreaterThanOrEqual(2);

    const liveFetchesBeforeSettle = liveFetchCount;
    const costFetchesBeforeSettle = costFetchCount;
    phase = "settled";
    await queryClient.invalidateQueries({
      queryKey: runSummaryKey(EXECUTION_ID),
    });

    await waitFor(() => {
      expect(screen.getByTestId("run-results-header")).toBeInTheDocument();
      expect(screen.getByTestId("run-results-pass-rate")).toHaveTextContent(
        "100% passed",
      );
      expect(screen.getByTestId("run-results-cost-button")).toHaveTextContent(
        "18.25 credits · final",
      );
    });
    expect(liveFetchCount).toBeGreaterThan(liveFetchesBeforeSettle);
    expect(costFetchCount).toBeGreaterThan(costFetchesBeforeSettle);

    fireEvent.click(screen.getByTestId("run-results-cost-button"));
    await waitFor(() => {
      expect(screen.getByTestId("run-cost-drawer")).toBeInTheDocument();
      expect(screen.getByTestId("run-cost-drawer-total")).toHaveTextContent(
        "18.25",
      );
    });
    expect(screen.getAllByText("Re-graded evaluations").length).toBeGreaterThan(
      0,
    );
  });

  it("Run evals ambiguous 504 error still invalidates liveRunKey and runCostKey so status and final cost refresh", async () => {
    const COMPLETED_BEFORE = {
      ...STOPPED_SNAPSHOT,
      run: {
        ...STOPPED_SNAPSHOT.run,
        status: LIVE_RUN_STATUS.COMPLETED,
        stops: [],
        counts: {
          ...STOPPED_SNAPSHOT.run.counts,
          total: 2,
          done: 2,
          passed: 1,
          failed: 1,
          interrupted: 0,
        },
      },
    };
    const FINAL_COST_BEFORE = {
      ...COST_PAYLOAD,
      state: RUN_COST_STATE.FINAL,
      credits_total: 14.5,
    };
    const FINAL_COST_AFTER = {
      ...FINAL_COST_BEFORE,
      credits_total: 18.25,
    };

    let phase = "initial";
    let liveFetchCount = 0;
    let costFetchCount = 0;

    useRunDetail.mockImplementation((_runTestId, executionId) => {
      const summaryQuery = useQuery({
        queryKey: runSummaryKey(executionId),
        queryFn: async () =>
          phase === "evaluating"
            ? {
                executionStatus: "evaluating",
                status: "running",
                runState: "grading",
                scoringPending: true,
              }
            : {
                executionStatus: "completed",
                status: "completed",
                runState: "completed",
                scoringPending: false,
              },
      });
      const state = summaryQuery.data ?? {
        executionStatus: "completed",
        status: "completed",
        runState: "completed",
        scoringPending: false,
      };
      return {
        identity: {
          id: executionId,
          ordinal: 3,
          letter: "C",
          color: "#0066CC",
          status: state.status,
          executionStatus: state.executionStatus,
          runState: state.runState,
          scoringPending: state.scoringPending,
          agentVersion: "v4",
          environmentVersion: "v3",
          stoppable: false,
          trials: 1,
          resume: { resumable: false, unfinished: 0, finished: 2, history: [] },
        },
        stats: { total: 2, connected: 2, failingCalls: 1, agentType: "voice" },
        isLoading: false,
      };
    });

    axiosGet.mockImplementation(async (url) => {
      if (String(url).includes("/live/")) {
        liveFetchCount += 1;
        return { data: COMPLETED_BEFORE };
      }
      if (String(url).includes("/cost/")) {
        costFetchCount += 1;
        return {
          data: phase === "settled" ? FINAL_COST_AFTER : FINAL_COST_BEFORE,
        };
      }
      return { data: {} };
    });
    axiosPost.mockImplementation(async () => {
      phase = "evaluating";
      throw { statusCode: 504, message: "Gateway Timeout" };
    });

    const { queryClient } = renderRealRunDetail();

    await waitFor(() => {
      expect(screen.getByTestId("run-results-cost-button")).toHaveTextContent(
        "14.5 credits · final",
      );
    });

    fireEvent.click(screen.getByRole("button", { name: /Run evals/i }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Select eval to regrade" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Confirm run evals" }),
    );

    await waitFor(() => {
      expect(screen.queryByTestId("run-results-header")).toBeNull();
      expect(screen.getByText("Grading")).toBeInTheDocument();
      expect(liveFetchCount).toBeGreaterThanOrEqual(2);
    });

    phase = "settled";
    await queryClient.invalidateQueries({
      queryKey: runSummaryKey(EXECUTION_ID),
    });

    await waitFor(() => {
      expect(screen.getByTestId("run-results-cost-button")).toHaveTextContent(
        "18.25 credits · final",
      );
    });
    expect(costFetchCount).toBeGreaterThanOrEqual(2);
  });
});
