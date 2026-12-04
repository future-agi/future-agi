/* eslint-disable react/prop-types */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { palette } from "src/theme/palette";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import RunDetail from "../RunDetail";

const SIMULATE_LIVE_VIEW_CAPABILITY = "simulate.liveView";
const RUN_SUMMARY_KEY = (executionId) => [
  "simulation-run-results-v3",
  executionId,
  "summary",
];

const mockUseFeatureAllowed = vi.fn();
vi.mock("../fixmyagent/OptimizationRunsList", () => ({ default: () => null }));

vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: {
    FIX_MY_AGENT: "fix_my_agent",
    SIMULATE_LIVE_VIEW: "simulate.liveView",
  },
  useCapabilities: () => ({
    data: { coding_agent_attempts_enabled: false },
    isLoading: false,
    isError: false,
  }),
  useFeatureAllowed: (feature) => mockUseFeatureAllowed(feature),
}));

const mockUseLiveRun = vi.fn();
const mockUseLiveTrialEvidence = vi.fn();
vi.mock("src/api/simulate-environments/liveRun", () => ({
  useLiveRun: (...args) => mockUseLiveRun(...args),
  useLiveTrialEvidence: (...args) => mockUseLiveTrialEvidence(...args),
}));

const mockUseRunDetail = vi.fn();
vi.mock("src/api/simulate-environments/runDetail", () => ({
  useRunDetail: (...args) => mockUseRunDetail(...args),
  useOptimizationRuns: () => ({ runs: [], isLoading: false }),
  useDebugAnalysis: () => ({
    analysis: {
      status: "not_requested",
      isWorking: false,
      cost: null,
      scoringWarning: null,
    },
    isLoading: false,
    loadError: null,
  }),
}));

vi.mock("src/api/simulate-environments/runCalls", () => ({
  runSummaryKey: (executionId) => [
    "simulation-run-results-v3",
    executionId,
    "summary",
  ],
}));

vi.mock("src/api/simulate-environments/runEvals", () => ({
  callDetailKeyPrefix: ["simulation-call-detail-v3"],
  compareRunsKeyPrefix: ["simulation-compare-runs"],
  runAnalyticsKey: (executionId) => ["simulation-run-analytics", executionId],
}));

vi.mock("src/hooks/useKpis", () => ({
  kpisQueryOptions: (executionId) => ({
    queryKey: ["simulation-kpis", executionId],
  }),
}));

vi.mock("src/api/simulate-environments/fixRuns", () => ({
  epochTargets: () => ({ imported: [], keys: [] }),
  epochTargetsNote: () => "",
  useFixLaunchOptions: () => ({ options: null }),
}));

vi.mock("src/api/simulate-environments/runAnalytics", () => ({
  exportRunResults: vi.fn(),
}));

vi.mock("src/api/simulate-environments/rerunScenarios", () => ({
  useRerunCallsInRun: () => ({ mutate: vi.fn(), isPending: false }),
  useResumeRun: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("src/api/simulate-environments/codingAgent", () => ({
  useCodingAgentAttemptsEnabled: () => false,
}));

vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true, canRun: true, canUnlockVersion: true }),
}));

vi.mock("src/sections/common/simulation/hooks/useCancelExecution", () => ({
  useCancelExecution: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../trace/RunTraceTable", () => ({
  default: () => <div data-testid="legacy-run-trace-table">Trace table</div>,
}));

vi.mock("../RunAnalytics", () => ({ default: () => null }));
vi.mock("../RunReport", () => ({ default: () => null }));
vi.mock("../RunAgainMenu", () => ({ default: () => null }));
vi.mock("../ReliabilityHeadline", () => ({ default: () => null }));
vi.mock("../TestRepairedBanner", () => ({ default: () => null }));
vi.mock("../CallDrawer", () => ({ default: () => null }));
vi.mock("../AllEvaluationsDrawer", () => ({ default: () => null }));
vi.mock("../RunEvalDialogs", () => ({ default: () => null }));
vi.mock("../fixmyagent/CodingAgentBriefDrawer", () => ({
  default: () => null,
}));
vi.mock("../fixmyagent/FixMyAgentDrawer", () => ({ default: () => null }));
vi.mock("../fixmyagent/LaunchOptimizationDrawer", () => ({
  default: () => null,
}));
vi.mock("../fixmyagent/selfImprovement", () => ({
  useSelfImprovementOpen: () => false,
}));
vi.mock("../../../improvements/LaunchFixDialog", () => ({
  default: () => null,
}));
vi.mock("../../../evals/AddEvaluationDrawer", () => ({ default: () => null }));
vi.mock("../../../evals/AddEvalsDrawer", () => ({ default: () => null }));
vi.mock("../useRunEvalActions", () => ({
  useRunEvalActions: () => ({
    isPending: false,
    editOpen: false,
    requestRerun: vi.fn(),
    requestEdit: vi.fn(),
    dialogProps: {},
  }),
}));
vi.mock("../useCallListNavigation", () => ({
  default: () => ({
    rows: [],
    openRow: null,
    hasPrev: false,
    hasNext: false,
    onPrev: vi.fn(),
    onNext: vi.fn(),
  }),
}));
vi.mock("../useOpenCallParam", () => ({
  default: () => ({
    openCall: null,
    showCall: vi.fn(),
    openById: vi.fn(),
  }),
}));

const theme = createTheme({ palette: palette("light") });

const ENV = {
  id: LIVE_VIEW_IDS.environmentId,
  name: "Customer Support Line",
};

const RUNNING_IDENTITY = {
  id: LIVE_VIEW_IDS.testExecutionId,
  executionId: LIVE_VIEW_IDS.testExecutionId,
  ordinal: 3,
  letter: "3",
  color: "data.2",
  status: "running",
  runState: "running",
  executionStatus: "running",
  stoppable: true,
  agentVersion: "v4",
};

const COMPLETED_IDENTITY = {
  ...RUNNING_IDENTITY,
  status: "passed",
  runState: "finished",
  executionStatus: "completed",
  stoppable: false,
};

const STATS = {
  total: 4,
  passed: 2,
  failed: 1,
  passRate: 0.67,
  scores: {},
};

function renderRunDetail(queryClient) {
  const client =
    queryClient ||
    new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return {
    queryClient: client,
    ...render(
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <RunDetail
              env={ENV}
              backed
              testId={LIVE_VIEW_IDS.runTestId}
              executionId={LIVE_VIEW_IDS.testExecutionId}
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    ),
  };
}

describe("RunDetail simulate.liveView gating", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUseLiveTrialEvidence.mockReturnValue({
      evidence: LIVE_VIEW_FIXTURES.trialEvidenceLive,
      turns: LIVE_VIEW_FIXTURES.trialEvidenceLive.turns,
      subgoals: [],
      evals: [],
      recording: null,
      listen: LIVE_VIEW_FIXTURES.trialEvidenceLive.listen,
      isFinal: false,
      isLoading: false,
      error: null,
    });
  });

  it("E2E-17: renders existing RunDetail unchanged and disables useLiveRun when simulate.liveView is OFF", () => {
    mockUseFeatureAllowed.mockImplementation((feature) => ({
      allowed: feature === SIMULATE_LIVE_VIEW_CAPABILITY ? false : true,
      isLoading: false,
      isError: false,
    }));
    mockUseRunDetail.mockReturnValue({
      identity: RUNNING_IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    mockUseLiveRun.mockReturnValue({
      snapshot: null,
      run: null,
      trials: [],
      serverNow: null,
      isTerminal: false,
      isLoading: false,
      isPollingFallback: false,
      error: null,
    });

    renderRunDetail();

    expect(mockUseLiveRun).toHaveBeenCalledWith(LIVE_VIEW_IDS.testExecutionId, {
      enabled: false,
    });
    expect(screen.queryByTestId("live-run-view")).toBeNull();
    expect(screen.getByTestId("legacy-run-trace-table")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Stop simulation" }),
    ).toHaveTextContent("Stop simulation");
  });

  it("renders LiveRunView when simulate.liveView is ON and the run is active without polling runSummaryKey", () => {
    mockUseFeatureAllowed.mockReturnValue({
      allowed: true,
      isLoading: false,
      isError: false,
    });
    mockUseRunDetail.mockReturnValue({
      identity: RUNNING_IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    mockUseLiveRun.mockReturnValue({
      snapshot: LIVE_VIEW_FIXTURES.snapshotRunning,
      run: LIVE_VIEW_FIXTURES.snapshotRunning.run,
      trials: LIVE_VIEW_FIXTURES.snapshotRunning.trials,
      serverNow: LIVE_VIEW_FIXTURES.snapshotRunning.server_now,
      isTerminal: false,
      isLoading: false,
      isPollingFallback: false,
      error: null,
    });

    renderRunDetail();

    expect(mockUseLiveRun).toHaveBeenCalledWith(LIVE_VIEW_IDS.testExecutionId, {
      enabled: true,
    });
    expect(mockUseRunDetail).toHaveBeenCalledWith(
      LIVE_VIEW_IDS.runTestId,
      LIVE_VIEW_IDS.testExecutionId,
      { envName: ENV.name, callsShown: true },
    );
    expect(screen.getByTestId("live-run-view")).toBeInTheDocument();
    expect(screen.queryByTestId("legacy-run-trace-table")).toBeNull();
  });

  it("transitions in place to results and invalidates shared runSummaryKey when the live run becomes terminal", () => {
    mockUseFeatureAllowed.mockReturnValue({
      allowed: true,
      isLoading: false,
      isError: false,
    });
    mockUseRunDetail.mockReturnValue({
      identity: RUNNING_IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    mockUseLiveRun.mockReturnValue({
      snapshot: LIVE_VIEW_FIXTURES.snapshotRunning,
      run: LIVE_VIEW_FIXTURES.snapshotRunning.run,
      trials: LIVE_VIEW_FIXTURES.snapshotRunning.trials,
      serverNow: LIVE_VIEW_FIXTURES.snapshotRunning.server_now,
      isTerminal: false,
      isLoading: false,
      isPollingFallback: false,
      error: null,
    });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

    const { rerender } = renderRunDetail(queryClient);
    expect(screen.getByTestId("live-run-view")).toBeInTheDocument();

    mockUseRunDetail.mockReturnValue({
      identity: COMPLETED_IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    mockUseLiveRun.mockReturnValue({
      snapshot: LIVE_VIEW_FIXTURES.snapshotStopped,
      run: LIVE_VIEW_FIXTURES.snapshotStopped.run,
      trials: LIVE_VIEW_FIXTURES.snapshotStopped.trials,
      serverNow: LIVE_VIEW_FIXTURES.snapshotStopped.server_now,
      isTerminal: true,
      isLoading: false,
      isPollingFallback: false,
      error: null,
    });

    rerender(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <RunDetail
              env={ENV}
              backed
              testId={LIVE_VIEW_IDS.runTestId}
              executionId={LIVE_VIEW_IDS.testExecutionId}
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );

    expect(screen.queryByTestId("live-run-view")).toBeNull();
    expect(screen.getByTestId("legacy-run-trace-table")).toBeInTheDocument();
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: RUN_SUMMARY_KEY(LIVE_VIEW_IDS.testExecutionId),
    });
  });

  it("falls back cleanly to existing RunDetail if /live/ errors", () => {
    mockUseFeatureAllowed.mockReturnValue({
      allowed: true,
      isLoading: false,
      isError: false,
    });
    mockUseRunDetail.mockReturnValue({
      identity: RUNNING_IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    mockUseLiveRun.mockReturnValue({
      snapshot: null,
      run: null,
      trials: [],
      serverNow: null,
      isTerminal: false,
      isLoading: false,
      isPollingFallback: false,
      error: new Error("404"),
    });

    renderRunDetail();

    expect(screen.queryByTestId("live-run-view")).toBeNull();
    expect(screen.getByTestId("legacy-run-trace-table")).toBeInTheDocument();
  });
});
