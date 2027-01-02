import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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
const listMatchingCalls = vi.fn();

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

vi.mock(
  "src/api/simulate-environments/rerunScenarios",
  async (importOriginal) => {
    const actual = await importOriginal();
    return {
      ...actual,
      listMatchingCalls: (...args) => listMatchingCalls(...args),
    };
  },
);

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

vi.mock("../../../../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true, canRun: true }),
}));

// Stub only unrelated off-tab drawers/charts; keep RunDetail, RunResultsHeader,
// LiveStopBanner, RunCostDrawer, RunTraceTable, TraceTable, and StatusFilterChips REAL.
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
vi.mock("../../../../improvements/LaunchFixDialog", () => ({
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

describe("RunDetail + RunTraceTable + LiveStopBanner + RunCostDrawer integration (T20, T22)", () => {
  beforeEach(() => {
    useRunCalls.mockReset();
    useLiveRun.mockReset();
    useRunCost.mockReset();
    listMatchingCalls.mockReset();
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

  it("T20: filters interrupted and not-started rows out of the real RunTraceTable, groups, StatusFilterChips, and pagination, and puts stop history in the status chip tooltip", async () => {
    const user = userEvent.setup();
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
    // Finished done/unmeasured grading-error receipt (backend outcome="error") — must be KEPT
    const unmeasuredRow = makeTask(
      "c-unmeasured",
      "Rebooking",
      "Find booking by reference or email",
      "error",
      "lookup__t1",
    );
    // Unfinished interrupted infrastructure error (backend outcome="error") — must be STRIPPED
    const interruptedRow = makeTask(
      "c-interrupted",
      "Disruption vouchers",
      "Confirm baggage transfer across airlines",
      "error",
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
      statusCounts: { passed: 1, failed: 1, error: 2, cancelled: 1 },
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
          trial_scope: ["finished"],
          call_execution_id: ["c-pass", "c-fail", "c-unmeasured"],
        }),
      }),
    );

    // 2-line Results Header with stop history folded into the status chip tooltip
    const statusChip = screen.getByTestId("run-results-status-chip");
    expect(statusChip).toHaveTextContent("Stopped");
    expect(screen.getByTestId("run-results-pass-rate")).toHaveTextContent(
      "50% passed",
    );
    expect(
      screen.getByTestId("run-results-evaluated-requested"),
    ).toHaveTextContent("3 evaluated of 5 requested");
    expect(screen.queryByTestId("run-stop-history-line")).toBeNull();
    expect(screen.queryByTestId("run-results-stop-history-slot")).toBeNull();
    await user.hover(statusChip);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Stopped at .+ \(sandbox verified gone at .+\)$/,
    );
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
      within(statusGroup).getByRole("button", { name: "Error" }),
    ).toHaveTextContent("Error1");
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
    expect(screen.getByText("No scenarios match that filter")).toBeInTheDocument();
  });

  it("T20: filters >100 finished trials via trial_scope=finished preserving done/unmeasured error receipts while excluding interrupted errors across pages and Select all matching", async () => {
    const interruptedErrorRows = Array.from({ length: 20 }, (_, index) => ({
      ...makeTask(
        `c-int-err-${index + 1}`,
        "Interrupted infra",
        `Interrupted error scenario ${index + 1}`,
        "error",
        `int-err-key-${index + 1}`,
      ),
      finishedReceipt: false,
    }));
    const cancelledRows = Array.from({ length: 30 }, (_, index) => ({
      ...makeTask(
        `c-cancel-${index + 1}`,
        "Cancelled queue",
        `Cancelled scenario ${index + 1}`,
        "cancelled",
        `cancel-key-${index + 1}`,
      ),
      finishedReceipt: false,
    }));
    const finishedRows = Array.from({ length: 101 }, (_, index) => ({
      ...makeTask(
        `c-done-${index + 1}`,
        "Rebooking",
        index === 100
          ? "Finished grading-error scenario 101"
          : `Finished scenario ${index + 1}`,
        index === 100 ? "error" : index < 60 ? "passed" : "failed",
        index === 100 ? "done-error-key-101" : `done-key-${index + 1}`,
      ),
      finishedReceipt: true,
    }));
    const unfinishedRows = [...interruptedErrorRows, ...cancelledRows];
    const allServerRows = [...unfinishedRows, ...finishedRows];

    const largeStoppedTrials = [
      ...interruptedErrorRows.map((row) => ({
        call_execution_id: row.id,
        scenario_key: row.sourceScenarioKey,
        scenario_name: row.sourceScenario,
        state: LIVE_TRIAL_STATE.INTERRUPTED,
        verdict: null,
      })),
      ...cancelledRows.map((row) => ({
        call_execution_id: row.id,
        scenario_key: row.sourceScenarioKey,
        scenario_name: row.sourceScenario,
        state: LIVE_TRIAL_STATE.NOT_STARTED,
        verdict: null,
      })),
      ...finishedRows.map((row, index) => ({
        call_execution_id: row.id,
        scenario_key: row.sourceScenarioKey,
        scenario_name: row.sourceScenario,
        state: LIVE_TRIAL_STATE.DONE,
        verdict:
          index === 100
            ? LIVE_TRIAL_VERDICT.UNMEASURED
            : row.status === "passed"
              ? LIVE_TRIAL_VERDICT.PASSED
              : LIVE_TRIAL_VERDICT.FAILED,
      })),
    ];

    useLiveRun.mockReturnValue({
      run: {
        ...STOPPED_RUN,
        counts: {
          total: 151,
          done: 101,
          passed: 60,
          failed: 40,
          not_scored: 1,
          interrupted: 20,
          not_started: 30,
          queued: 0,
          running: 0,
          grading: 0,
        },
      },
      trials: largeStoppedTrials,
      isLoading: false,
    });
    useRunCost.mockReturnValue({
      cost: null,
      isLoading: false,
      isFetching: false,
      isError: false,
      refetch: vi.fn(),
    });

    const applyServerFilter = (rows, filters = {}) => {
      const finishedOnlyScope = (filters.trial_scope ?? []).includes(
        "finished",
      );
      const excludedStatuses = new Set(filters.status_not ?? []);
      const includedStatuses = filters.status?.length
        ? new Set(filters.status)
        : null;
      const includedIds = filters.call_execution_id?.length
        ? new Set(filters.call_execution_id)
        : null;
      return rows.filter((row) => {
        if (finishedOnlyScope && !row.finishedReceipt) return false;
        if (excludedStatuses.has(row.status)) return false;
        if (includedStatuses && !includedStatuses.has(row.status)) return false;
        if (includedIds && !includedIds.has(row.id)) return false;
        return true;
      });
    };

    useRunCalls.mockImplementation((_execId, opts = {}) => {
      const page = opts.page ?? 1;
      const limit = opts.limit ?? 50;
      const matching = applyServerFilter(allServerRows, opts.filters);
      const statusBase = applyServerFilter(allServerRows, {
        trial_scope: opts.filters?.trial_scope,
        call_execution_id: opts.filters?.call_execution_id,
      });
      const start = (page - 1) * limit;
      const pageRows = matching.slice(start, start + limit);
      const passedCount = matching.filter(
        (row) => row.status === "passed",
      ).length;
      const failedCount = matching.filter(
        (row) => row.status === "failed",
      ).length;
      const measuredCount = passedCount + failedCount;
      const statusCounts = statusBase.reduce((acc, row) => {
        acc[row.status] = (acc[row.status] || 0) + 1;
        return acc;
      }, {});
      return {
        tasks: pageRows,
        columns: [],
        count: matching.length,
        groups:
          pageRows.length > 0
            ? [
                {
                  label: "Rebooking",
                  count: matching.length,
                  passed: passedCount,
                  measured: measuredCount,
                  passRate:
                    measuredCount > 0
                      ? Math.round((passedCount / measuredCount) * 100)
                      : null,
                  agg: { evals: {} },
                  rows: pageRows,
                },
              ]
            : [],
        facets: {},
        levelLabels: {},
        statusCounts,
        totalPages: Math.max(1, Math.ceil(matching.length / limit)),
        agentType: "chat",
        runActive: false,
        isLoading: false,
        isFirstLoad: false,
        error: null,
      };
    });

    listMatchingCalls.mockImplementation(
      async (_execId, filters = {}, excludedIds = []) => {
        const excludedSet = new Set(excludedIds);
        return applyServerFilter(allServerRows, filters)
          .filter((row) => !excludedSet.has(row.id))
          .map((row) => ({
            id: row.id,
            sourceScenarioKey: row.sourceScenarioKey,
          }));
      },
    );

    const onStartRun = vi.fn().mockResolvedValue(undefined);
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
            <RunDetail
              env={ENV}
              backed
              testId="rt-1"
              executionId="ex-stop-1"
              onStartRun={onStartRun}
            />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    expect(useRunCalls).toHaveBeenCalledWith(
      "ex-stop-1",
      expect.objectContaining({
        page: 1,
        filters: expect.objectContaining({
          trial_scope: ["finished"],
        }),
      }),
    );
    const firstQueryFilters = useRunCalls.mock.calls.find(
      ([, opts]) => opts?.filters?.trial_scope,
    )?.[1]?.filters;
    expect(firstQueryFilters.status_not).toBeUndefined();

    const statusGroup = screen.getByRole("group", {
      name: "Filter by status",
    });
    expect(
      within(statusGroup).getByRole("button", { name: "All" }),
    ).toHaveTextContent("All101");
    expect(
      within(statusGroup).getByRole("button", { name: "Passed" }),
    ).toHaveTextContent("Passed60");
    expect(
      within(statusGroup).getByRole("button", { name: "Failed" }),
    ).toHaveTextContent("Failed40");
    expect(
      within(statusGroup).getByRole("button", { name: "Error" }),
    ).toHaveTextContent("Error1");
    expect(
      within(statusGroup).queryByRole("button", { name: "Cancelled" }),
    ).toBeNull();

    expect(screen.getByText("Showing 1–50 of 101")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Expand all"));
    expect(screen.getAllByText("Finished scenario 1").length).toBeGreaterThan(
      0,
    );
    expect(screen.queryByText("Interrupted error scenario 1")).toBeNull();
    expect(screen.queryByText("Cancelled scenario 1")).toBeNull();

    // Page 3 reaches the 101st finished call: the done/unmeasured grading-error receipt
    fireEvent.click(screen.getByRole("button", { name: "Go to page 3" }));
    expect(screen.getByText("Showing 101–101 of 101")).toBeInTheDocument();
    expect(
      screen.getAllByText("Finished grading-error scenario 101").length,
    ).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole("button", { name: "Go to page 1" }));
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Select all calls on this page" }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Select all 101 matching scenarios" }),
    );
    fireEvent.click(screen.getByRole("button", { name: /^Re-run/ }));
    await waitFor(() => {
      expect(listMatchingCalls).toHaveBeenCalledTimes(1);
    });
    await waitFor(() => {
      expect(
        screen.getByRole("menuitem", { name: /Run as a new simulation/ }),
      ).not.toHaveAttribute("aria-disabled", "true");
    });
    fireEvent.click(
      screen.getByRole("menuitem", { name: /Run as a new simulation/ }),
    );
    const [calledExecId, calledFilters, calledExcluded] =
      listMatchingCalls.mock.calls[0];
    expect(calledExecId).toBe("ex-stop-1");
    expect(calledFilters).toEqual(
      expect.objectContaining({
        trial_scope: ["finished"],
      }),
    );
    expect(calledFilters.status_not).toBeUndefined();
    expect(calledExcluded).toContain("c-int-err-1");
    expect(calledExcluded).toContain("c-cancel-30");
    await waitFor(() => {
      expect(onStartRun).toHaveBeenCalledTimes(1);
    });
    const [selectedScenarioKeys] = onStartRun.mock.calls[0];
    expect(selectedScenarioKeys).toHaveLength(101);
    expect(selectedScenarioKeys).toContain("done-error-key-101");
    expect(
      selectedScenarioKeys.some(
        (key) => key.startsWith("cancel-") || key.startsWith("int-err-"),
      ),
    ).toBe(false);
  });

  it.each([
    [
      "Stop not confirmed",
      {
        status: LIVE_RUN_STATUS.STOP_UNCONFIRMED,
        stop: {
          status: "unconfirmed",
          kind: "provider",
          provider: "Vapi",
          requested_at: "2026-12-04T10:16:00.000Z",
          confirmed_at: null,
          confirmed_by: "provider_call_open",
          check_window_minutes: 5,
          cleanup_grace_minutes: 10,
        },
      },
      /Vapi didn't confirm/,
    ],
    [
      "Cleanup failed",
      {
        status: LIVE_RUN_STATUS.CLEANUP_FAILED,
        stop: {
          status: "cleanup_failed",
          kind: "sandbox",
          provider: null,
          requested_at: "2026-12-04T10:16:00.000Z",
          confirmed_at: null,
          confirmed_by: "cleanup_failed",
          check_window_minutes: 5,
          cleanup_grace_minutes: 10,
        },
      },
      /cleanup failed/i,
    ],
    [
      "Stop requested",
      {
        status: LIVE_RUN_STATUS.STOP_UNCONFIRMED,
        stop: {
          status: "requested",
          kind: "endpoint",
          provider: null,
          requested_at: "2026-12-04T10:16:00.000Z",
          confirmed_at: null,
          confirmed_by: null,
          check_window_minutes: null,
          cleanup_grace_minutes: null,
        },
      },
      /can't be confirmed/i,
    ],
  ])(
    "keeps %s visible as a warning banner under RunResultsHeader instead of hiding it in a tooltip",
    (_label, runOverrides, expectedBannerPattern) => {
      const warningRun = {
        ...STOPPED_RUN,
        ...runOverrides,
        stops: [runOverrides.stop],
      };
      useLiveRun.mockReturnValue({
        snapshot: { run: warningRun, trials: STOPPED_TRIALS },
        run: warningRun,
        trials: STOPPED_TRIALS,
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
        tasks: [],
        columns: [],
        count: 0,
        groups: [],
        facets: {},
        levelLabels: {},
        statusCounts: {},
        totalPages: 1,
        agentType: "voice",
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

      expect(screen.queryByTestId("run-stop-history-line")).toBeNull();
      const notice = screen.getByTestId("run-stop-notice");
      expect(within(notice).getByTestId("live-stop-banner")).toHaveTextContent(
        expectedBannerPattern,
      );
    },
  );
});
