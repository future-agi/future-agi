/* eslint-disable react/prop-types */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { palette } from "src/theme/palette";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import {
  LIVE_RUN_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";
import { registerParticipantsWrapper, resetStageRegistry } from "../stageFor";
import { registerBuiltInLiveStages } from "../stages";
import LiveRunView from "../LiveRunView";

const mockUseLiveTrialEvidence = vi.fn();
vi.mock("src/api/simulate-environments/liveRun", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useLiveTrialEvidence: (...args) => mockUseLiveTrialEvidence(...args),
  };
});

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

const theme = createTheme({ palette: palette("light") });

function buildLiveRun(snapshot, overrides = {}) {
  return {
    snapshot,
    run: snapshot?.run ?? null,
    trials: snapshot?.trials ?? [],
    cursor: snapshot?.cursor ?? null,
    serverNow: snapshot?.server_now ?? null,
    isTerminal: false,
    isLoading: false,
    isPollingFallback: false,
    error: null,
    ...overrides,
  };
}

function renderLiveRunView(props, { initialEntries = ["/"] } = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={initialEntries}>
          <LiveRunView
            env={{
              id: LIVE_VIEW_IDS.environmentId,
              name: "Customer Support Line",
            }}
            executionId={LIVE_VIEW_IDS.testExecutionId}
            onBack={vi.fn()}
            {...props}
          />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("LiveRunView", () => {
  let mockRefetch;

  beforeEach(() => {
    vi.clearAllMocks();
    resetStageRegistry();
    registerBuiltInLiveStages();
    mockRefetch = vi.fn();
    mockUseLiveTrialEvidence.mockImplementation((_executionId, callId) => {
      const evidence =
        callId === LIVE_VIEW_IDS.callExecutionPassedId
          ? LIVE_VIEW_FIXTURES.trialEvidenceFinal
          : LIVE_VIEW_FIXTURES.trialEvidenceLive;
      return {
        evidence,
        turns: evidence.turns,
        subgoals: evidence.subgoals,
        evals: evidence.evals,
        recording: evidence.recording,
        listen: evidence.listen,
        isFinal: evidence.final,
        isLoading: false,
        isRetrying: false,
        error: null,
        refetch: mockRefetch,
      };
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    resetStageRegistry();
    registerBuiltInLiveStages();
  });

  it("renders the 3-column live layout with real LiveScenarioList, CallPlayer, additive counts, outcome bar, and Critical bar", () => {
    renderLiveRunView({
      liveRun: buildLiveRun(LIVE_VIEW_FIXTURES.snapshotRunning),
    });

    expect(screen.getByTestId("live-run-view")).toBeInTheDocument();
    expect(screen.getByTestId("live-column-scenarios")).toBeInTheDocument();
    expect(screen.getByTestId("live-scenario-list")).toBeInTheDocument();
    expect(screen.getByTestId("live-column-stage")).toBeInTheDocument();
    expect(screen.getByTestId("live-call-player")).toBeInTheDocument();
    expect(screen.getByTestId("live-column-evals")).toBeInTheDocument();

    const header = screen.getByTestId("live-run-header");
    expect(within(header).getByText("Run 3")).toBeInTheDocument();
    expect(within(header).getByText("Running")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Stop simulation" }),
    ).toHaveTextContent("Stop run");

    const summary = screen.getByTestId("live-header-summary");
    expect(summary).toHaveTextContent(
      "2/4 done · 1 passed · 1 failed · 0 not scored · 3:30 · Customer Support Line · environment v2 · suite v7 · agent v4 · Vapi",
    );

    expect(screen.getByTestId("live-outcome-bar")).toBeInTheDocument();
    expect(
      screen.getByTestId("live-outcome-segment-passed"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("live-outcome-segment-failed"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("live-outcome-segment-not_scored")).toBeNull();

    const criticalBar = screen.getByTestId("live-critical-bar");
    expect(criticalBar).toHaveTextContent("Critical scenarios · 1 of 2 passed");
    expect(criticalBar).toHaveAttribute("data-has-failures", "false");
    expect(screen.queryByTestId("live-critical-failed")).toBeNull();
  });

  it("ticks the stalled line client-side after >15s and clears immediately on a fresh event (T15)", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-04T10:15:40.000Z"));

    const initialSnapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      server_now: "2026-12-04T10:15:40.000Z",
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        last_event_at: "2026-12-04T10:15:26.000Z",
      },
    };

    const { rerender } = renderLiveRunView({
      liveRun: buildLiveRun(initialSnapshot),
    });

    expect(screen.queryByTestId("live-stalled-banner")).toBeNull();

    act(() => {
      vi.advanceTimersByTime(2000);
    });
    expect(screen.getByTestId("live-stalled-banner")).toHaveTextContent(
      "No heartbeat for 16s — the run may be stalled",
    );

    act(() => {
      vi.advanceTimersByTime(3000);
    });
    expect(screen.getByTestId("live-stalled-banner")).toHaveTextContent(
      "No heartbeat for 19s — the run may be stalled",
    );

    const refreshedSnapshot = {
      ...initialSnapshot,
      server_now: "2026-12-04T10:15:45.000Z",
      run: {
        ...initialSnapshot.run,
        last_event_at: "2026-12-04T10:15:44.000Z",
      },
    };

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    rerender(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <LiveRunView
              env={{
                id: LIVE_VIEW_IDS.environmentId,
                name: "Customer Support Line",
              }}
              executionId={LIVE_VIEW_IDS.testExecutionId}
              liveRun={buildLiveRun(refreshedSnapshot)}
              onBack={vi.fn()}
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );

    expect(screen.queryByTestId("live-stalled-banner")).toBeNull();
  });

  it("shows provider 429 pause banner with countdown and clears when run.pause returns to null (T14)", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-04T10:16:00.000Z"));

    const pausedSnapshot = LIVE_VIEW_FIXTURES.snapshotPaused;
    const { rerender } = renderLiveRunView({
      liveRun: buildLiveRun(pausedSnapshot),
    });

    expect(screen.getByTestId("live-provider-pause-banner")).toHaveTextContent(
      "Paused — Vapi returned 429 (rate limited). Retrying in 20 s; queued calls hold. Not counted against the agent.",
    );

    act(() => {
      vi.advanceTimersByTime(3000);
    });
    expect(screen.getByTestId("live-provider-pause-banner")).toHaveTextContent(
      "Paused — Vapi returned 429 (rate limited). Retrying in 17 s; queued calls hold. Not counted against the agent.",
    );

    act(() => {
      vi.advanceTimersByTime(17000);
    });
    expect(screen.getByTestId("live-provider-pause-banner")).toHaveTextContent(
      "Paused — Vapi returned 429 (rate limited). Retrying now…; queued calls hold. Not counted against the agent.",
    );
    expect(
      screen.getByTestId("live-provider-pause-banner").textContent,
    ).not.toContain("Retrying in 0 s");

    const resumedSnapshot = {
      ...pausedSnapshot,
      server_now: "2026-12-04T10:16:20.000Z",
      run: {
        ...pausedSnapshot.run,
        pause: null,
        last_event_at: "2026-12-04T10:16:19.000Z",
      },
    };

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    rerender(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <LiveRunView
              env={{
                id: LIVE_VIEW_IDS.environmentId,
                name: "Customer Support Line",
              }}
              executionId={LIVE_VIEW_IDS.testExecutionId}
              liveRun={buildLiveRun(resumedSnapshot)}
              onBack={vi.fn()}
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );

    expect(screen.queryByTestId("live-provider-pause-banner")).toBeNull();
  });

  it("mounts LiveEpochBar inline in the notes row when run.epoch is present and LiveStopBanner when run.stop is present", () => {
    const epochAndStopSnapshot = {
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
        critical: {
          total: 2,
          passed: 1,
          failed: 1,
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

    renderLiveRunView({
      liveRun: buildLiveRun(epochAndStopSnapshot),
    });

    const notesRow = screen.getByTestId("live-notes-row");
    const epochBar = within(notesRow).getByTestId("live-epoch-bar");
    expect(epochBar).toHaveTextContent(
      "Epoch for ISS-4603 · step 1, reproduce on today's agent",
    );
    expect(
      within(epochBar).getByTestId("live-epoch-progress-link"),
    ).toHaveAttribute(
      "href",
      `/dashboard/simulate/environments/${LIVE_VIEW_IDS.environmentId}/improvements/${LIVE_VIEW_IDS.fixRunId}`,
    );

    const stopBanner = screen.getByTestId("live-stop-banner");
    expect(stopBanner).toHaveAttribute("data-stop-status", "requested");
    expect(stopBanner).toHaveAttribute("data-stop-kind", "provider");

    expect(screen.getByTestId("live-critical-bar")).toHaveAttribute(
      "data-has-failures",
      "true",
    );
    expect(screen.getByTestId("live-critical-failed")).toHaveTextContent(
      "1 failed",
    );
    expect(
      screen.getByRole("button", { name: "Stop simulation" }),
    ).toBeDisabled();
  });

  it("allows selecting a finished scenario row in LiveScenarioList and returning to the running call", () => {
    renderLiveRunView({
      liveRun: buildLiveRun(LIVE_VIEW_FIXTURES.snapshotRunning),
    });

    expect(screen.getByTestId("live-stage-trial-header")).toHaveTextContent(
      "Cancel annual subscription",
    );

    fireEvent.click(
      screen.getByTestId(
        `live-scenario-row-${LIVE_VIEW_IDS.callExecutionPassedId}`,
      ),
    );

    expect(screen.getByTestId("live-stage-trial-header")).toHaveTextContent(
      "Eligible refund request",
    );
    expect(screen.getByTestId("live-subgoals-section")).toHaveTextContent(
      "Verify account ownership",
    );
    expect(screen.getByTestId("live-evals-section")).toHaveTextContent(
      "Policy adherence",
    );

    const returnBanner = screen.getByTestId("back-to-running-banner");
    fireEvent.click(within(returnBanner).getByRole("button"));

    expect(screen.getByTestId("live-stage-trial-header")).toHaveTextContent(
      "Cancel annual subscription",
    );
  });

  it("shows loading skeletons and never claims empty results while evidence is pending", () => {
    mockUseLiveTrialEvidence.mockReturnValue({
      evidence: null,
      turns: [],
      subgoals: [],
      evals: [],
      recording: null,
      listen: null,
      isFinal: false,
      isLoading: true,
      isRetrying: false,
      error: null,
      refetch: mockRefetch,
    });

    renderLiveRunView({
      liveRun: buildLiveRun(LIVE_VIEW_FIXTURES.snapshotRunning),
      selectedTrialId: LIVE_VIEW_IDS.callExecutionPassedId,
    });

    expect(screen.getByTestId("live-right-pane-loading")).toBeInTheDocument();
    expect(
      screen.queryByText("No sub-goals configured for this scenario."),
    ).toBeNull();
    expect(screen.queryByText("No evals applied")).toBeNull();
  });

  it("shows an error state with Retry invoking refetch when evidence fails and never claims empty results", () => {
    mockUseLiveTrialEvidence.mockReturnValue({
      evidence: null,
      turns: [],
      subgoals: [],
      evals: [],
      recording: null,
      listen: null,
      isFinal: false,
      isLoading: false,
      isRetrying: false,
      error: new Error("503 Service Unavailable"),
      refetch: mockRefetch,
    });

    renderLiveRunView({
      liveRun: buildLiveRun(LIVE_VIEW_FIXTURES.snapshotRunning),
      selectedTrialId: LIVE_VIEW_IDS.callExecutionPassedId,
    });

    const errorPanel = screen.getByTestId("live-right-pane-error");
    expect(errorPanel).toHaveTextContent("Couldn't load scenario evidence");
    expect(
      screen.queryByText("No sub-goals configured for this scenario."),
    ).toBeNull();
    expect(screen.queryByText("No evals applied")).toBeNull();

    fireEvent.click(screen.getByTestId("live-right-pane-retry"));
    expect(mockRefetch).toHaveBeenCalledTimes(1);
  });

  it("shows empty sub-goals and evals copy only after a successful empty evidence response", () => {
    mockUseLiveTrialEvidence.mockReturnValue({
      evidence: {
        turns: [],
        subgoals: [],
        evals: [],
        recording: null,
        listen: null,
        final: true,
      },
      turns: [],
      subgoals: [],
      evals: [],
      recording: null,
      listen: null,
      isFinal: true,
      isLoading: false,
      isRetrying: false,
      error: null,
      refetch: mockRefetch,
    });

    renderLiveRunView({
      liveRun: buildLiveRun(LIVE_VIEW_FIXTURES.snapshotRunning),
      selectedTrialId: LIVE_VIEW_IDS.callExecutionPassedId,
    });

    expect(screen.queryByTestId("live-right-pane-loading")).toBeNull();
    expect(screen.queryByTestId("live-right-pane-error")).toBeNull();
    expect(
      screen.getByText("No sub-goals configured for this scenario."),
    ).toBeInTheDocument();
    expect(screen.getByText("No evals applied")).toBeInTheDocument();
  });

  it("wraps the stage in ParticipantsWrapper when multi_agent is true and supports slot overrides", () => {
    registerParticipantsWrapper(function MockParticipants({
      children,
      stageType,
    }) {
      return (
        <div data-testid="mock-participants" data-stage-type={stageType}>
          {children}
        </div>
      );
    });

    const multiAgentSnapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        agent: {
          ...LIVE_VIEW_FIXTURES.snapshotRunning.run.agent,
          multi_agent: true,
        },
        counts: {
          total: 5,
          done: 3,
          passed: 2,
          failed: 0,
          not_scored: 1,
          remaining: 2,
        },
      },
    };

    renderLiveRunView({
      liveRun: buildLiveRun(multiAgentSnapshot),
      groupBarSlot: <div data-testid="slot-group-bar">Group bar</div>,
      epochBarSlot: <div data-testid="slot-epoch-bar">Epoch bar</div>,
    });

    expect(screen.getByTestId("mock-participants")).toHaveAttribute(
      "data-stage-type",
      "call",
    );
    expect(screen.getByTestId("live-call-player")).toBeInTheDocument();
    expect(screen.getByTestId("slot-group-bar")).toBeInTheDocument();
    expect(screen.getByTestId("slot-epoch-bar")).toBeInTheDocument();
    expect(
      screen.getByTestId("live-outcome-segment-not_scored"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("live-header-summary")).toHaveTextContent(
      "3/5 done · 2 passed · 0 failed · 1 not scored",
    );
  });

  it("renders a loading shell before the initial snapshot resolves", () => {
    renderLiveRunView({
      liveRun: {
        snapshot: null,
        run: null,
        trials: [],
        serverNow: null,
        isTerminal: false,
        isLoading: true,
        isPollingFallback: false,
        error: null,
      },
    });

    expect(screen.getByTestId("live-run-loading")).toBeInTheDocument();
  });

  it("refetches trial evidence automatically when the viewed trial transitions through grading to done", () => {
    const runningTrialId = LIVE_VIEW_IDS.callExecutionRunningId;
    const baseSnapshot = LIVE_VIEW_FIXTURES.snapshotRunning;

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const renderTree = (snapshot) => (
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={["/"]}>
            <LiveRunView
              env={{
                id: LIVE_VIEW_IDS.environmentId,
                name: "Customer Support Line",
              }}
              executionId={LIVE_VIEW_IDS.testExecutionId}
              liveRun={buildLiveRun(snapshot)}
              selectedTrialId={runningTrialId}
              onBack={vi.fn()}
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    );

    const { rerender } = render(renderTree(baseSnapshot));
    expect(mockRefetch).not.toHaveBeenCalled();

    const gradingSnapshot = {
      ...baseSnapshot,
      trials: baseSnapshot.trials.map((trial) =>
        trial.call_execution_id === runningTrialId
          ? { ...trial, state: LIVE_TRIAL_STATE.GRADING }
          : trial,
      ),
    };
    rerender(renderTree(gradingSnapshot));
    expect(mockRefetch).toHaveBeenCalledTimes(1);

    const doneSnapshot = {
      ...baseSnapshot,
      trials: baseSnapshot.trials.map((trial) =>
        trial.call_execution_id === runningTrialId
          ? {
              ...trial,
              state: LIVE_TRIAL_STATE.DONE,
              verdict: LIVE_TRIAL_VERDICT.PASSED,
            }
          : trial,
      ),
    };
    rerender(renderTree(doneSnapshot));
    expect(mockRefetch).toHaveBeenCalledTimes(2);
  });

  it("shows a Finishing header chip and hides the red Stop run button once all trials are terminal", () => {
    const allTrialsDoneSnapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        status: LIVE_RUN_STATUS.RUNNING,
        counts: {
          total: 4,
          queued: 0,
          running: 0,
          grading: 0,
          done: 4,
          passed: 3,
          failed: 1,
          not_scored: 0,
          interrupted: 0,
          not_started: 0,
        },
      },
    };

    renderLiveRunView({
      liveRun: buildLiveRun(allTrialsDoneSnapshot),
    });

    const header = screen.getByTestId("live-run-header");
    expect(within(header).getByText("Finishing")).toBeInTheDocument();
    expect(within(header).queryByText("Running")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Stop simulation" }),
    ).toBeNull();
  });

  it("uses warning/amber tone for the stalled header dot and warning/amber Paused chip when provider pause is active", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-04T10:16:00.000Z"));

    const stalledSnapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      server_now: "2026-12-04T10:16:00.000Z",
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        last_event_at: "2026-12-04T10:15:40.000Z",
      },
    };

    const { unmount } = renderLiveRunView({
      liveRun: buildLiveRun(stalledSnapshot),
    });

    expect(screen.getByTestId("live-stalled-banner")).toBeInTheDocument();
    expect(screen.getByTestId("live-liveness-dot")).toHaveAttribute(
      "data-liveness-tone",
      "warning",
    );
    unmount();

    renderLiveRunView({
      liveRun: buildLiveRun(LIVE_VIEW_FIXTURES.snapshotPaused),
    });

    const header = screen.getByTestId("live-run-header");
    expect(within(header).getByText("Paused")).toBeInTheDocument();
    expect(within(header).queryByText("Running")).toBeNull();
    expect(screen.getByTestId("live-liveness-dot")).toHaveAttribute(
      "data-liveness-tone",
      "warning",
    );
  });

  it("passes evidence error state and retry callback into ThreadView when evidence fails with empty cache", () => {
    const refetch = vi.fn();
    mockUseLiveTrialEvidence.mockReturnValue({
      evidence: null,
      turns: [],
      subgoals: [],
      evals: [],
      recording: null,
      listen: null,
      isFinal: false,
      isLoading: false,
      isRetrying: false,
      error: new Error("Network failure"),
      refetch,
    });

    const chatSnapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        agent: {
          ...LIVE_VIEW_FIXTURES.snapshotRunning.run.agent,
          type_stage: "chat",
          connector: "hosted_agent",
        },
      },
    };

    renderLiveRunView({
      liveRun: buildLiveRun(chatSnapshot),
    });

    const stage = screen.getByTestId("live-column-stage");
    expect(
      within(stage).getByTestId("thread-evidence-error"),
    ).toBeInTheDocument();
    expect(
      within(stage).getByText("Couldn't load conversation"),
    ).toBeInTheDocument();
    expect(
      within(stage).queryByText("No messages captured for this conversation."),
    ).toBeNull();

    fireEvent.click(within(stage).getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("counts agent turns only in the trial header for voice runs", () => {
    const fourMixedTurns = [
      {
        ...LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[0],
        turn: 0,
        role: "caller",
      },
      {
        ...LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[1],
        turn: 1,
        role: "agent",
      },
      {
        ...LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[0],
        turn: 2,
        role: "caller",
      },
      {
        ...LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[1],
        turn: 3,
        role: "agent",
      },
    ];
    mockUseLiveTrialEvidence.mockReturnValue({
      evidence: {
        ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
        turns: fourMixedTurns,
      },
      turns: fourMixedTurns,
      subgoals: [],
      evals: [],
      recording: null,
      listen: null,
      isFinal: false,
      isLoading: false,
      isRetrying: false,
      error: null,
      refetch: vi.fn(),
    });

    renderLiveRunView({
      liveRun: buildLiveRun(LIVE_VIEW_FIXTURES.snapshotRunning),
    });

    const trialHeader = screen.getByTestId("live-stage-trial-header");
    expect(within(trialHeader).getByText(/2 turns/i)).toBeInTheDocument();
    expect(within(trialHeader).queryByText(/4 turns/i)).toBeNull();
  });

  describe("while the clock ticks", () => {
    const START = new Date("2026-12-04T10:15:40.000Z");
    const snapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      server_now: START.toISOString(),
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        started_at: "2026-12-04T10:15:00.000Z",
        last_event_at: START.toISOString(),
      },
    };
    const renderTicking = (liveRun = buildLiveRun(snapshot)) => {
      vi.useFakeTimers();
      vi.setSystemTime(START);
      const renders = {
        list: vi.fn(() => null),
        rightPane: vi.fn(() => null),
        groupBar: vi.fn(() => null),
        header: vi.fn(() => null),
      };
      renderLiveRunView({
        liveRun,
        scenarioListSlot: renders.list,
        rightPaneSlot: renders.rightPane,
        groupBarSlot: renders.groupBar,
        stopControlSlot: renders.header,
      });
      return renders;
    };
    const summary = () => screen.getByTestId("live-header-summary").textContent;

    it("counts the run's time up without rendering the header, the columns or the banners again", () => {
      const renders = renderTicking();
      expect(summary()).toContain(" · 0:40 · ");
      const before = Object.values(renders).map((r) => r.mock.calls.length);

      act(() => vi.advanceTimersByTime(5000));

      expect(summary()).toContain(" · 0:45 · ");
      expect(Object.values(renders).map((r) => r.mock.calls.length)).toEqual(
        before,
      );
    });

    it("shows the real time after the browser held its timers back", () => {
      renderTicking();
      // A tab in the background: the clock moves on, no timer fires.
      vi.setSystemTime(new Date("2026-12-04T10:25:40.000Z"));
      act(() => vi.advanceTimersByTime(1000));
      expect(summary()).toContain(" · 10:41 · ");
      expect(screen.getByTestId("live-stalled-banner")).toHaveTextContent(
        "No heartbeat for 601s",
      );
    });

    it("counts on from the server's clock when the browser's is wrong", () => {
      renderTicking(
        buildLiveRun({ ...snapshot, server_now: "2026-12-04T10:16:00.000Z" }),
      );
      expect(summary()).toContain(" · 1:00 · ");
      act(() => vi.advanceTimersByTime(2000));
      expect(summary()).toContain(" · 1:02 · ");
    });

    it("runs no timer once the run has ended", () => {
      renderTicking(
        buildLiveRun(
          {
            ...snapshot,
            run: { ...snapshot.run, ended_at: "2026-12-04T10:15:30.000Z" },
          },
          { isTerminal: true },
        ),
      );
      act(() => vi.advanceTimersByTime(5000));
      expect(summary()).toContain(" · 0:30 · ");
      expect(vi.getTimerCount()).toBe(0);
    });
  });
});
