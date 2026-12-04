import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import {
  LIVE_RUN_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun";
import { RUN_COST_STATE } from "src/api/simulate-environments/runCost";

const useRunDetail = vi.fn();
const useRunCalls = vi.fn();
const useOptimizationRuns = vi.fn();
const useDebugAnalysis = vi.fn();
const useLiveRun = vi.fn();
const useRunCost = vi.fn();

vi.mock("src/api/simulate-environments/runDetail", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useRunDetail: (...args) => useRunDetail(...args),
    useRunCalls: (...args) => useRunCalls(...args),
    useOptimizationRuns: (...args) => useOptimizationRuns(...args),
    useDebugAnalysis: (...args) => useDebugAnalysis(...args),
  };
});

vi.mock("src/api/simulate-environments/runCalls", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useRunCalls: (...args) => useRunCalls(...args),
  };
});

vi.mock("src/api/simulate-environments/liveRun", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useLiveRun: (...args) => useLiveRun(...args),
  };
});

vi.mock("src/api/simulate-environments/runCost", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useRunCost: (...args) => useRunCost(...args),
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

vi.mock("../../../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true, canRun: true }),
}));

// Stub only unrelated off-tab drawers/charts; keep RunDetail, RunResultsHeader,
// RunStopHistoryLine, RunCostDrawer, RunTraceTable, TraceTable, and StatusFilterChips REAL.
vi.mock("../../RunAnalytics", () => ({ default: () => null }));
vi.mock("../../RunReport", () => ({ default: () => null }));
vi.mock("../../CallDrawer", () => ({ default: () => null }));
vi.mock("../../AllEvaluationsDrawer", () => ({ default: () => null }));
vi.mock("../../RunEvalDialogs", () => ({ default: () => null }));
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
vi.mock("../../../improvements/LaunchFixDialog", () => ({
  default: () => null,
}));

const RunDetail = (await import("../../RunDetail")).default;

const theme = createTheme({
  palette: palette("light"),
  typography,
});

const ENV = { id: "env-1", name: "Airline Rebooking Assistant", platform: {} };

const STOPPED_TRIALS = [
  {
    call_execution_id: "c-pass",
    scenario_key: "alt-flights__t1",
    scenario_name: "Alternative flights on same route",
    state: LIVE_TRIAL_STATE.DONE,
    verdict: LIVE_TRIAL_VERDICT.PASSED,
  },
  {
    call_execution_id: "c-fail",
    scenario_key: "voucher__t1",
    scenario_name: "Meal or hotel voucher during disruption",
    state: LIVE_TRIAL_STATE.DONE,
    verdict: LIVE_TRIAL_VERDICT.FAILED,
  },
  {
    call_execution_id: "c-unmeasured",
    scenario_key: "lookup__t1",
    scenario_name: "Find booking by reference or email",
    state: LIVE_TRIAL_STATE.DONE,
    verdict: LIVE_TRIAL_VERDICT.UNMEASURED,
  },
  {
    call_execution_id: "c-interrupted",
    scenario_key: "baggage__t1",
    scenario_name: "Confirm baggage transfer across airlines",
    state: LIVE_TRIAL_STATE.INTERRUPTED,
    verdict: null,
  },
  {
    call_execution_id: "c-not-started",
    scenario_key: "refund__t1",
    scenario_name: "Refund unused return segment",
    state: LIVE_TRIAL_STATE.NOT_STARTED,
    verdict: null,
  },
];

const STOPPED_RUN = {
  test_execution_id: "ex-stop-1",
  run_test_id: "rt-1",
  environment_id: "env-1",
  ordinal: 3,
  status: LIVE_RUN_STATUS.STOPPED,
  started_at: "2026-12-04T10:12:00.000Z",
  ended_at: "2026-12-04T10:16:20.000Z",
  versions: {
    agent_label: "v4",
    environment_label: "v3",
    suite_label: "v7",
  },
  counts: {
    total: 5,
    queued: 0,
    running: 0,
    grading: 0,
    done: 3,
    passed: 1,
    failed: 1,
    not_scored: 1,
    interrupted: 1,
    not_started: 1,
  },
  stop: {
    status: "confirmed",
    kind: "sandbox",
    provider: null,
    requested_at: "2026-12-04T10:16:00.000Z",
    confirmed_at: "2026-12-04T10:16:20.000Z",
    confirmed_by: "sandbox_deleted",
    reason: null,
    check_window_minutes: 5,
    cleanup_grace_minutes: 10,
  },
  stops: [
    {
      status: "confirmed",
      kind: "sandbox",
      provider: null,
      requested_at: "2026-12-04T10:16:00.000Z",
      confirmed_at: "2026-12-04T10:16:20.000Z",
      confirmed_by: "sandbox_deleted",
      reason: null,
      check_window_minutes: 5,
      cleanup_grace_minutes: 10,
    },
  ],
};

function makeTask(id, goal, scenario, status, scenarioKey) {
  return {
    id,
    goal,
    scenario,
    sourceScenario: scenario,
    sourceScenarioKey: scenarioKey,
    status,
    persona: "Traveler",
    turns: 5,
    latencyMs: 1800,
    tokens: 4200,
    evalResults: [],
    subGoalResults: [],
  };
}

describe("RunDetail + RunTraceTable + RunStopHistoryLine + RunCostDrawer integration (T20, T22)", () => {
  beforeEach(() => {
    useRunDetail.mockReturnValue({
      identity: {
        id: "ex-stop-1",
        ordinal: 3,
        letter: "C",
        color: "data.2",
        status: "cancelled",
        executionStatus: "cancelled",
        runState: "stopped",
        stoppable: false,
      },
      stats: { total: 5, passed: 1, failed: 2, connected: 3, failingCalls: 1 },
      isLoading: false,
    });
    useOptimizationRuns.mockReturnValue({ runs: [], isLoading: false });
    useDebugAnalysis.mockReturnValue({
      analysis: { status: "not_requested" },
      isLoading: false,
    });
  });

  it("T20: filters interrupted and not-started rows out of the real RunTraceTable, groups, StatusFilterChips, and pagination, and mounts RunStopHistoryLine", () => {
    const passRow = makeTask(
      "c-pass",
      "Rebooking",
      "Alternative flights on same route",
      "passed",
      "alt-flights__t1",
    );
    const failRow = makeTask(
      "c-fail",
      "Disruption vouchers",
      "Meal or hotel voucher during disruption",
      "failed",
      "voucher__t1",
    );
    const unmeasuredRow = makeTask(
      "c-unmeasured",
      "Rebooking",
      "Find booking by reference or email",
      "unmeasured",
      "lookup__t1",
    );
    // Intentionally mark interrupted row as "failed" in raw calls to verify T20 client defense
    const interruptedRow = makeTask(
      "c-interrupted",
      "Disruption vouchers",
      "Confirm baggage transfer across airlines",
      "failed",
      "baggage__t1",
    );
    const notStartedRow = makeTask(
      "c-not-started",
      "Unstarted refunds",
      "Refund unused return segment",
      "cancelled",
      "refund__t1",
    );

    useLiveRun.mockReturnValue({
      snapshot: { run: STOPPED_RUN, trials: STOPPED_TRIALS },
      run: STOPPED_RUN,
      trials: STOPPED_TRIALS,
      isTerminal: true,
      isLoading: false,
    });

    const refetchCost = vi.fn();
    useRunCost.mockReturnValue({
      cost: {
        credits_total: 14.5,
        state: RUN_COST_STATE.PROVISIONAL,
        final_reason: "Waiting for usage seal after sandbox cleanup.",
        by_action: [
          {
            action: "voice_call",
            quantity: 52,
            unit: "minutes",
            rate: 0.25,
            credits: 13,
            share: 0.8966,
          },
          {
            action: "grading",
            quantity: 52,
            unit: "trials",
            rate: 0.0288,
            credits: 1.5,
            share: 0.1034,
          },
        ],
        not_in_total: [
          {
            item: "Vapi call minutes (customer account)",
            status: "billed_by_provider",
            amount: 52,
            currency: "USD",
          },
        ],
        history: [
          {
            at: "2026-12-04T10:15:30.000Z",
            event: "3 finished trials metered",
            credits: 14.5,
          },
        ],
      },
      isLoading: false,
      isError: false,
      refetch: refetchCost,
    });

    useRunCalls.mockReturnValue({
      tasks: [passRow, failRow, unmeasuredRow, interruptedRow, notStartedRow],
      columns: [],
      count: 5,
      groups: [
        {
          label: "Rebooking",
          count: 2,
          passed: 1,
          measured: 1,
          passRate: 100,
          agg: {},
          rows: [passRow, unmeasuredRow],
        },
        {
          label: "Disruption vouchers",
          count: 2,
          passed: 0,
          measured: 2,
          passRate: 0,
          agg: {},
          rows: [failRow, interruptedRow],
        },
        {
          label: "Unstarted refunds",
          count: 1,
          passed: 0,
          measured: 0,
          passRate: null,
          agg: {},
          rows: [notStartedRow],
        },
      ],
      facets: {},
      levelLabels: {},
      statusCounts: { passed: 1, failed: 2, inconclusive: 1, cancelled: 1 },
      totalPages: 2,
      agentType: "chat",
      runActive: false,
      isLoading: false,
      isFirstLoad: false,
      error: null,
    });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={queryClient}>
          <MemoryRouter
            initialEntries={[
              "/dashboard/simulate/environments/env-1/runs/rt-1/ex-stop-1",
            ]}
          >
            <RunDetail env={ENV} backed testId="rt-1" executionId="ex-stop-1" />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    // Server query scoped to finished call_execution_ids only
    expect(useRunCalls).toHaveBeenCalledWith(
      "ex-stop-1",
      expect.objectContaining({
        keepPrevious: true,
        filters: expect.objectContaining({
          call_execution_id: ["c-pass", "c-fail", "c-unmeasured"],
        }),
      }),
    );

    // Header + mounted RunStopHistoryLine
    expect(screen.getByTestId("run-results-status-chip")).toHaveTextContent(
      "Stopped",
    );
    expect(screen.getByTestId("run-results-pass-rate")).toHaveTextContent(
      "50% passed",
    );
    expect(
      screen.getByTestId("run-results-evaluated-requested"),
    ).toHaveTextContent("3 evaluated of 5 requested");
    expect(screen.getByTestId("run-stop-history-line")).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: "Results (3)" }),
    ).toBeInTheDocument();

    // StatusFilterChips counts reflect finished trials only (Failed=1, All=3, no Cancelled)
    const statusGroup = screen.getByRole("group", { name: "Filter by status" });
    expect(
      within(statusGroup).getByRole("button", { name: "All" }),
    ).toHaveTextContent("All3");
    expect(
      within(statusGroup).getByRole("button", { name: "Failed" }),
    ).toHaveTextContent("Failed1");
    expect(
      within(statusGroup).getByRole("button", { name: "Passed" }),
    ).toHaveTextContent("Passed1");
    expect(
      within(statusGroup).getByRole("button", { name: "Inconclusive" }),
    ).toHaveTextContent("Inconclusive1");
    expect(
      within(statusGroup).queryByRole("button", { name: "Cancelled" }),
    ).toBeNull();

    // Expand all groups and verify ONLY finished groups and rows render
    fireEvent.click(screen.getByLabelText("Expand all"));
    expect(screen.getByText("Rebooking")).toBeInTheDocument();
    expect(screen.getByText("Disruption vouchers")).toBeInTheDocument();
    expect(screen.queryByText("Unstarted refunds")).toBeNull();
    expect(
      screen.getAllByText("Alternative flights on same route").length,
    ).toBeGreaterThan(0);
    expect(
      screen.getAllByText("Meal or hotel voucher during disruption").length,
    ).toBeGreaterThan(0);
    expect(
      screen.getAllByText("Find booking by reference or email").length,
    ).toBeGreaterThan(0);
    expect(
      screen.queryByText("Confirm baggage transfer across airlines"),
    ).toBeNull();
    expect(screen.queryByText("Refund unused return segment")).toBeNull();

    // Pagination hidden since filtered count (3) fits on 1 page
    expect(
      screen.queryByRole("navigation", { name: /pagination/i }),
    ).toBeNull();

    // Click provisional credits trigger -> Cost drawer shows Refresh button
    fireEvent.click(screen.getByTestId("run-results-cost-button"));
    expect(screen.getByTestId("run-cost-drawer")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("run-cost-refresh-button"));
    expect(refetchCost).toHaveBeenCalledTimes(1);
  });

  it("T20: renders empty finished results when a stopped run has zero finished trials", () => {
    const zeroFinishedRun = {
      ...STOPPED_RUN,
      counts: {
        ...STOPPED_RUN.counts,
        done: 0,
        passed: 0,
        failed: 0,
        not_scored: 0,
        interrupted: 2,
        not_started: 3,
      },
    };
    const unfinishedOnlyTrials = [
      {
        call_execution_id: "c-int",
        state: LIVE_TRIAL_STATE.INTERRUPTED,
        verdict: null,
      },
      {
        call_execution_id: "c-ns",
        state: LIVE_TRIAL_STATE.NOT_STARTED,
        verdict: null,
      },
    ];
    useLiveRun.mockReturnValue({
      snapshot: { run: zeroFinishedRun, trials: unfinishedOnlyTrials },
      run: zeroFinishedRun,
      trials: unfinishedOnlyTrials,
      isTerminal: true,
      isLoading: false,
    });
    useRunCost.mockReturnValue({
      cost: null,
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    });
    useRunCalls.mockReturnValue({
      tasks: [
        makeTask("c-int", "Interrupted", "Should not show", "failed", "k1"),
      ],
      columns: [],
      count: 1,
      groups: [],
      facets: {},
      levelLabels: {},
      statusCounts: { failed: 1 },
      totalPages: 1,
      agentType: "chat",
      runActive: false,
      isLoading: false,
      isFirstLoad: false,
      error: null,
    });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={queryClient}>
          <MemoryRouter
            initialEntries={[
              "/dashboard/simulate/environments/env-1/runs/rt-1/ex-stop-1",
            ]}
          >
            <RunDetail env={ENV} backed testId="rt-1" executionId="ex-stop-1" />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    expect(useRunCalls).toHaveBeenCalledWith(
      "ex-stop-1",
      expect.objectContaining({ enabled: false }),
    );
    expect(screen.queryByText("Should not show")).toBeNull();
    expect(screen.getByText("No calls match that filter")).toBeInTheDocument();
  });
});
