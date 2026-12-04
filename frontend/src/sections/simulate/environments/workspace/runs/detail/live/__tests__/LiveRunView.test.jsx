/* eslint-disable react/prop-types */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { palette } from "src/theme/palette";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import { LIVE_RUN_STATUS } from "src/api/simulate-environments/liveRun.constants";
import {
  registerParticipantsWrapper,
  registerStage,
  resetStageRegistry,
} from "../stageFor";
import { LIVE_STAGE_TYPE } from "../stageRegistry.constants";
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

function renderLiveRunView(props) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={theme}>
        <LiveRunView
          env={{
            id: LIVE_VIEW_IDS.environmentId,
            name: "Customer Support Line",
          }}
          executionId={LIVE_VIEW_IDS.testExecutionId}
          onBack={vi.fn()}
          {...props}
        />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("LiveRunView", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetStageRegistry();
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
        error: null,
      };
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    resetStageRegistry();
  });

  it("renders the 3-column live layout, additive header counts, outcome bar, and Critical bar", () => {
    renderLiveRunView({
      liveRun: buildLiveRun(LIVE_VIEW_FIXTURES.snapshotRunning),
    });

    expect(screen.getByTestId("live-run-view")).toBeInTheDocument();
    expect(screen.getByTestId("live-column-scenarios")).toBeInTheDocument();
    expect(screen.getByTestId("live-column-stage")).toBeInTheDocument();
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

  it("enforces additive count invariants even when snapshot done disagrees with breakdown", () => {
    const skewedSnapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        counts: {
          total: 10,
          queued: 2,
          running: 1,
          grading: 0,
          done: 99,
          passed: 4,
          failed: 2,
          not_scored: 1,
          interrupted: 0,
          not_started: 0,
        },
      },
    };

    renderLiveRunView({ liveRun: buildLiveRun(skewedSnapshot) });

    expect(screen.getByTestId("live-header-summary")).toHaveTextContent(
      "7/10 done · 4 passed · 2 failed · 1 not scored",
    );
    expect(
      screen.getByTestId("live-outcome-segment-not_scored"),
    ).toBeInTheDocument();
  });

  it("highlights failed critical scenarios when critical.failed > 0 and hides bar when total is 0", () => {
    const failedCriticalSnapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        critical: { total: 5, passed: 2, failed: 1 },
      },
    };
    const { rerender } = renderLiveRunView({
      liveRun: buildLiveRun(failedCriticalSnapshot),
    });

    const criticalBar = screen.getByTestId("live-critical-bar");
    expect(criticalBar).toHaveAttribute("data-has-failures", "true");
    expect(criticalBar).toHaveTextContent(
      "Critical scenarios · 2 of 5 passed · 1 failed",
    );
    expect(screen.getByTestId("live-critical-failed")).toHaveTextContent(
      "1 failed",
    );

    const noCriticalSnapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        critical: { total: 0, passed: 0, failed: 0 },
      },
    };
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    rerender(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={theme}>
          <LiveRunView
            env={{
              id: LIVE_VIEW_IDS.environmentId,
              name: "Customer Support Line",
            }}
            executionId={LIVE_VIEW_IDS.testExecutionId}
            onBack={vi.fn()}
            liveRun={buildLiveRun(noCriticalSnapshot)}
          />
        </ThemeProvider>
      </QueryClientProvider>,
    );
    expect(screen.queryByTestId("live-critical-bar")).toBeNull();
  });

  it("renders registered stage via stageFor(run.agent), supports multi-agent wrapper, and switches trials on click", () => {
    const stageSpy = vi.fn();
    function MockCallStage(props) {
      stageSpy(props);
      return (
        <div data-testid="registered-call-stage">
          {`Stage for ${props.trial?.scenario_name} (${props.isLive ? "live" : "settled"})`}
        </div>
      );
    }
    function MockParticipantsWrapper({ stageType, children }) {
      return (
        <div data-testid="participants-wrapper" data-stage-type={stageType}>
          {children}
        </div>
      );
    }

    registerStage(LIVE_STAGE_TYPE.CALL, MockCallStage);
    registerParticipantsWrapper(MockParticipantsWrapper);

    const multiAgentSnapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        agent: {
          ...LIVE_VIEW_FIXTURES.snapshotRunning.run.agent,
          multi_agent: true,
        },
      },
    };

    renderLiveRunView({ liveRun: buildLiveRun(multiAgentSnapshot) });

    expect(screen.getByTestId("participants-wrapper")).toHaveAttribute(
      "data-stage-type",
      LIVE_STAGE_TYPE.CALL,
    );
    expect(screen.getByTestId("registered-call-stage")).toHaveTextContent(
      "Stage for Cancel annual subscription (live)",
    );
    expect(screen.getByTestId("live-header-summary")).toHaveTextContent(
      "Vapi · multi-agent",
    );

    fireEvent.click(
      screen.getByTestId(
        `live-trial-row-${LIVE_VIEW_IDS.callExecutionPassedId}`,
      ),
    );

    expect(screen.getByTestId("registered-call-stage")).toHaveTextContent(
      "Stage for Eligible refund request (settled)",
    );
    expect(screen.getByTestId("live-subgoals-section")).toHaveTextContent(
      "Sub-goals · 1 of 1",
    );
    expect(screen.getByTestId("live-subgoals-section")).toHaveTextContent(
      "Verify account ownership",
    );
    expect(screen.getByTestId("live-evals-section")).toHaveTextContent(
      "Policy adherence",
    );
    expect(screen.getByTestId("live-evals-section")).toHaveTextContent("92");
    expect(screen.queryByText(/Hit the turn limit/i)).toBeNull();
  });

  it("T15: ticks stalled heartbeat line client-side after 15s (skew-safe) and clears on fresh last_event_at", () => {
    vi.useFakeTimers();
    // Client clock intentionally skewed +10 minutes ahead of server_now.
    vi.setSystemTime(new Date("2026-12-04T10:25:30.000Z"));

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const renderWithSnapshot = (snapshot, rerenderFn = null) => {
      const tree = (
        <QueryClientProvider client={queryClient}>
          <ThemeProvider theme={theme}>
            <LiveRunView
              env={{
                id: LIVE_VIEW_IDS.environmentId,
                name: "Customer Support Line",
              }}
              executionId={LIVE_VIEW_IDS.testExecutionId}
              onBack={vi.fn()}
              liveRun={buildLiveRun(snapshot)}
            />
          </ThemeProvider>
        </QueryClientProvider>
      );
      return rerenderFn ? rerenderFn(tree) : render(tree);
    };

    // snapshotRunning: server_now = 10:15:30Z, last_event_at = 10:15:27Z (3s ago)
    const { rerender } = renderWithSnapshot(LIVE_VIEW_FIXTURES.snapshotRunning);
    expect(screen.queryByTestId("live-stalled-banner")).toBeNull();
    expect(screen.getByTestId("live-header-summary")).toHaveTextContent("3:30");

    // +12s -> 15s total silence (boundary: must NOT show stalled yet)
    act(() => {
      vi.advanceTimersByTime(12_000);
    });
    expect(screen.queryByTestId("live-stalled-banner")).toBeNull();
    expect(screen.getByTestId("live-header-summary")).toHaveTextContent("3:42");

    // +1s -> 16s total silence (> 15s -> stalled banner appears)
    act(() => {
      vi.advanceTimersByTime(1_000);
    });
    expect(screen.getByTestId("live-stalled-banner")).toHaveTextContent(
      "No heartbeat for 16s — the run may be stalled",
    );

    // +4s -> 20s total silence (ticks every 1s)
    act(() => {
      vi.advanceTimersByTime(4_000);
    });
    expect(screen.getByTestId("live-stalled-banner")).toHaveTextContent(
      "No heartbeat for 20s — the run may be stalled",
    );

    // Fresh heartbeat event arrives -> clears immediately
    const resumedHeartbeatSnapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      server_now: "2026-12-04T10:15:47.000Z",
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        last_event_at: "2026-12-04T10:15:47.000Z",
      },
    };
    renderWithSnapshot(resumedHeartbeatSnapshot, rerender);
    expect(screen.queryByTestId("live-stalled-banner")).toBeNull();
  });

  it("T14: shows provider 429 pause banner with countdown, preserves non-failed counts, and clears on resume", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-04T10:16:00.000Z"));

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const renderWithSnapshot = (snapshot, rerenderFn = null) => {
      const tree = (
        <QueryClientProvider client={queryClient}>
          <ThemeProvider theme={theme}>
            <LiveRunView
              env={{
                id: LIVE_VIEW_IDS.environmentId,
                name: "Customer Support Line",
              }}
              executionId={LIVE_VIEW_IDS.testExecutionId}
              onBack={vi.fn()}
              liveRun={buildLiveRun(snapshot)}
            />
          </ThemeProvider>
        </QueryClientProvider>
      );
      return rerenderFn ? rerenderFn(tree) : render(tree);
    };

    // snapshotPaused: since=10:15:50Z, server_now=10:16:00Z, retry_after_s=30 -> 20 s remaining
    const { rerender } = renderWithSnapshot(LIVE_VIEW_FIXTURES.snapshotPaused);
    expect(screen.getByTestId("live-provider-pause-banner")).toHaveTextContent(
      "Paused — Vapi returned 429 (rate limited). Retrying in 20 s; queued calls hold. Not counted against the agent.",
    );
    expect(screen.getByTestId("live-header-summary")).toHaveTextContent(
      "2/4 done · 1 passed · 1 failed · 0 not scored",
    );

    act(() => {
      vi.advanceTimersByTime(5_000);
    });
    expect(screen.getByTestId("live-provider-pause-banner")).toHaveTextContent(
      "Paused — Vapi returned 429 (rate limited). Retrying in 15 s; queued calls hold. Not counted against the agent.",
    );

    // Pause clears on provider_resumed (run.pause === null)
    const unpausedSnapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotPaused,
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotPaused.run,
        pause: null,
      },
    };
    renderWithSnapshot(unpausedSnapshot, rerender);
    expect(screen.queryByTestId("live-provider-pause-banner")).toBeNull();
  });

  it("supports clean slot integration for scenario list, stop controls, group bar, and epoch bar", () => {
    const snapshotWithContext = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        status: LIVE_RUN_STATUS.STOP_REQUESTED,
        group: { id: LIVE_VIEW_IDS.groupId, member_count: 2, position: 1 },
        epoch: {
          fix_run_id: LIVE_VIEW_IDS.fixRunId,
          issue_id: "ISS-402",
          step: "reproduce",
          url: "/dashboard/simulate/environments/env/improvements/fix",
        },
      },
    };

    renderLiveRunView({
      liveRun: buildLiveRun(snapshotWithContext),
      scenarioListSlot: ({ trials, selectedTrialId }) => (
        <div data-testid="custom-scenario-list">
          {`Custom list: ${trials.length} trials, selected=${selectedTrialId}`}
        </div>
      ),
      stopControlSlot: ({ stoppable }) => (
        <button type="button" data-testid="custom-stop" disabled={!stoppable}>
          Custom stop
        </button>
      ),
      stopBannerSlot: () => (
        <div data-testid="custom-stop-banner">Stopping</div>
      ),
      groupBarSlot: ({ group }) => (
        <div data-testid="custom-group-bar">{`Group ${group.position}/${group.member_count}`}</div>
      ),
      epochBarSlot: ({ epoch }) => (
        <div data-testid="custom-epoch-bar">{`Epoch ${epoch.issue_id}`}</div>
      ),
    });

    expect(screen.getByTestId("custom-scenario-list")).toHaveTextContent(
      `Custom list: 4 trials, selected=${LIVE_VIEW_IDS.callExecutionRunningId}`,
    );
    expect(screen.getByTestId("custom-stop")).toBeDisabled();
    expect(screen.getByTestId("custom-stop-banner")).toHaveTextContent(
      "Stopping",
    );
    expect(screen.getByTestId("custom-group-bar")).toHaveTextContent(
      "Group 1/2",
    );
    expect(screen.getByTestId("custom-epoch-bar")).toHaveTextContent(
      "Epoch ISS-402",
    );
  });
});
