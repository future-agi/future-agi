/* eslint-disable react/prop-types */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { palette } from "src/theme/palette";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import { LIVE_RUN_STATUS } from "src/api/simulate-environments/liveRun.constants";
import RunDetail from "../RunDetail";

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
vi.mock("src/api/simulate-environments/liveRun", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    liveRunKey: (executionId) => ["simulate-live-run", executionId],
    useLiveRun: (...args) => mockUseLiveRun(...args),
    useLiveTrialEvidence: (...args) => mockUseLiveTrialEvidence(...args),
  };
});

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

vi.mock("src/api/simulate-environments/runCalls", async (importOriginal) => ({
  ...(await importOriginal()),
  runSummaryKey: (executionId) => [
    "simulation-run-results-v3",
    executionId,
    "summary",
  ],
}));

vi.mock("src/api/simulate-environments/runEvals", async (importOriginal) => ({
  ...(await importOriginal()),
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
  useRunReliability: () => ({ data: null }),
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

vi.mock("src/hooks/use-stereo-channels", () => ({
  default: () => ({
    assistantUrl: "",
    customerUrl: "",
    assistantPeaks: null,
    customerPeaks: null,
    loading: false,
    error: null,
  }),
}));

vi.mock(
  "src/components/multi-track-audio-player/MultiTrackAudioPlayer",
  () => ({
    default: () => <div data-testid="mock-multi-track-audio-player" />,
    MemoizedBarsIcon: () => <span data-testid="mock-bars-icon" />,
  }),
);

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
    new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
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

describe("RunDetail liveView feature gate and production mounts", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUseLiveTrialEvidence.mockReturnValue({
      evidence: LIVE_VIEW_FIXTURES.trialEvidenceLive,
      turns: LIVE_VIEW_FIXTURES.trialEvidenceLive.turns,
      subgoals: LIVE_VIEW_FIXTURES.trialEvidenceLive.subgoals,
      evals: LIVE_VIEW_FIXTURES.trialEvidenceLive.evals,
      recording: null,
      listen: LIVE_VIEW_FIXTURES.trialEvidenceLive.listen,
      isFinal: false,
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    });
  });

  it("keeps existing RunDetail unchanged and renders LiveStopBanner under run-stop-notice when simulate.liveView is OFF (E2E-17)", () => {
    mockUseFeatureAllowed.mockReturnValue({
      allowed: false,
      isLoading: false,
      isError: false,
    });
    mockUseRunDetail.mockReturnValue({
      identity: {
        ...COMPLETED_IDENTITY,
        status: "cancelled",
        runState: "stop_requested",
        stop: {
          status: "requested",
          kind: "endpoint",
          requested_at: "2026-12-04T10:03:00Z",
          confirmed_at: null,
          confirmed_by: null,
        },
      },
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
    const stopNotice = screen.getByTestId("run-stop-notice");
    expect(stopNotice).toHaveTextContent(
      "This agent runs at its own URL, so we can't see it stop.",
    );
    expect(
      within(stopNotice).getByTestId("live-stop-banner"),
    ).toBeInTheDocument();
  });

  it("mounts real CallPlayer, LiveScenarioList, LiveEpochBar, and LiveStopBanner on the normal RunDetail route without liveSlots", async () => {
    const snapshotWithMounts = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        status: LIVE_RUN_STATUS.STOP_REQUESTED,
        epoch: {
          fix_run_id: LIVE_VIEW_IDS.fixRunId,
          issue_id: "ISS-4603",
          step: "reproduce",
          url: `/dashboard/simulate/environments/${LIVE_VIEW_IDS.environmentId}/improvements/${LIVE_VIEW_IDS.fixRunId}`,
        },
        stop: {
          status: "requested",
          kind: "provider",
          provider: "Vapi",
          requested_at: "2026-12-04T10:15:25.000Z",
          confirmed_at: null,
          confirmed_by: null,
        },
      },
    };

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
      snapshot: snapshotWithMounts,
      run: snapshotWithMounts.run,
      trials: snapshotWithMounts.trials,
      serverNow: snapshotWithMounts.server_now,
      isTerminal: false,
      isLoading: false,
      isPollingFallback: false,
      error: null,
    });

    renderRunDetail();

    expect(mockUseLiveRun).toHaveBeenCalledWith(LIVE_VIEW_IDS.testExecutionId, {
      enabled: true,
    });
    expect(
      await screen.findByTestId("live-run-view", {}, { timeout: 10000 }),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("legacy-run-trace-table")).toBeNull();

    expect(screen.getByTestId("live-call-player")).toBeInTheDocument();
    expect(screen.queryByTestId("live-stage-slot-call")).toBeNull();

    expect(screen.getByTestId("live-scenario-list")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("Search scenarios")).toBeInTheDocument();

    const notesRow = screen.getByTestId("live-notes-row");
    expect(within(notesRow).getByTestId("live-epoch-bar")).toHaveTextContent(
      "Epoch for ISS-4603",
    );
    expect(
      within(notesRow).getByTestId("live-epoch-progress-link"),
    ).toBeInTheDocument();

    expect(screen.getByTestId("live-stop-banner")).toHaveAttribute(
      "data-stop-status",
      "requested",
    );
    expect(
      screen.getByRole("button", { name: "Stop simulation" }),
    ).toBeDisabled();
  });

  it("renders real ThreadView for chat agents and real ToolLog for MCP tool_log agents via production stage registration", async () => {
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

    const chatSnapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        agent: {
          connector: "github",
          type_stage: "chat",
          provider: null,
          multi_agent: false,
        },
      },
    };

    mockUseLiveRun.mockReturnValue({
      snapshot: chatSnapshot,
      run: chatSnapshot.run,
      trials: chatSnapshot.trials,
      serverNow: chatSnapshot.server_now,
      isTerminal: false,
      isLoading: false,
      isPollingFallback: false,
      error: null,
    });

    const { rerender, queryClient } = renderRunDetail();
    expect(
      await screen.findByTestId("live-stage-chat", {}, { timeout: 10000 }),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("live-stage-slot-chat")).toBeNull();

    const mcpSnapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        agent: {
          connector: "mcp_client",
          type_stage: "tool_log",
          provider: null,
          multi_agent: false,
        },
      },
    };

    mockUseLiveRun.mockReturnValue({
      snapshot: mcpSnapshot,
      run: mcpSnapshot.run,
      trials: mcpSnapshot.trials,
      serverNow: mcpSnapshot.server_now,
      isTerminal: false,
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

    expect(screen.getByTestId("live-stage-tool-log")).toBeInTheDocument();
    expect(screen.queryByTestId("live-stage-slot-tool_log")).toBeNull();
  });

  it("transitions in place to results and invalidates shared runSummaryKey when the live run becomes terminal", async () => {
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
    expect(
      await screen.findByTestId("live-run-view", {}, { timeout: 10000 }),
    ).toBeInTheDocument();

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

  it("lazy-loads LiveRunView without statically importing live/stages or livekit-client in RunDetail", async () => {
    const fs = await import("node:fs");
    const path = await import("node:path");
    const { fileURLToPath } = await import("node:url");
    const testDir = path.dirname(fileURLToPath(import.meta.url));
    const runDetailSource = fs.readFileSync(
      path.resolve(testDir, "../RunDetail.jsx"),
      "utf8",
    );
    const livekitClientSource = fs.readFileSync(
      path.resolve(testDir, "../live/stages/livekitListenClient.js"),
      "utf8",
    );

    expect(runDetailSource).not.toMatch(/import\s+["']\.\/live\/stages["']/);
    expect(runDetailSource).not.toMatch(
      /import\s+LiveRunView\s+from\s+["']\.\/live\/LiveRunView["']/,
    );
    expect(runDetailSource).toMatch(
      /lazy\(\s*\(\)\s*=>\s*import\(["']\.\/live\/LiveRunView["']\)\s*\)/,
    );
    expect(livekitClientSource).not.toMatch(
      /^\s*import\s+.*from\s+["']livekit-client["']/m,
    );
    expect(livekitClientSource).toMatch(/import\(["']livekit-client["']\)/);
  });

  it("stays on the results view when liveRun.snapshot lacks run.status instead of rendering a blank LiveRunView", () => {
    mockUseFeatureAllowed.mockReturnValue({
      allowed: true,
      isLoading: false,
      isError: false,
    });
    mockUseRunDetail.mockReturnValue({
      identity: COMPLETED_IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    mockUseLiveRun.mockReturnValue({
      snapshot: { results: [] },
      run: null,
      trials: [],
      serverNow: null,
      isTerminal: false,
      isLoading: false,
      isPollingFallback: false,
      error: null,
    });

    renderRunDetail();

    expect(screen.queryByTestId("live-run-view")).toBeNull();
    expect(screen.queryByTestId("live-run-view-loading")).toBeNull();
    expect(screen.getByTestId("legacy-run-trace-table")).toBeInTheDocument();
  });

  it("renders a neutral loading skeleton without flashing legacy or live views while capabilities are loading", () => {
    mockUseFeatureAllowed.mockReturnValue({
      allowed: false,
      isLoading: true,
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
      error: null,
    });

    const { container } = renderRunDetail();

    expect(screen.getByTestId("run-detail-loading")).toBeInTheDocument();
    expect(screen.getByTestId("run-title-skeleton")).toBeInTheDocument();
    expect(screen.queryByTestId("legacy-run-trace-table")).toBeNull();
    expect(screen.queryByRole("tab", { name: /Test runs/i })).toBeNull();
    expect(screen.queryByTestId("live-run-view")).toBeNull();
    expect(container.querySelectorAll("[data-testid^=\"live-\"]")).toHaveLength(
      0,
    );
    expect(
      container.querySelectorAll("[data-testid^=\"run-results-\"]"),
    ).toHaveLength(0);
    expect(mockUseLiveRun).toHaveBeenCalledWith(
      LIVE_VIEW_IDS.testExecutionId,
      expect.objectContaining({ enabled: false }),
    );
  });

  it("transitions from capability loading skeleton directly into LiveRunView without flashing legacy UI", async () => {
    mockUseFeatureAllowed.mockReturnValue({
      allowed: false,
      isLoading: true,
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

    const { rerender } = renderRunDetail();
    expect(screen.getByTestId("run-detail-loading")).toBeInTheDocument();
    expect(screen.queryByTestId("legacy-run-trace-table")).toBeNull();

    mockUseFeatureAllowed.mockReturnValue({
      allowed: true,
      isLoading: false,
      isError: false,
    });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    rerender(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={queryClient}>
          <MemoryRouter>
            <RunDetail
              env={ENV}
              testId={LIVE_VIEW_IDS.runTestId}
              executionId={LIVE_VIEW_IDS.testExecutionId}
              backed
            />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    expect(await screen.findByTestId("live-run-view")).toBeInTheDocument();
    expect(screen.queryByTestId("run-detail-loading")).toBeNull();
    expect(screen.queryByTestId("legacy-run-trace-table")).toBeNull();
  });
});
