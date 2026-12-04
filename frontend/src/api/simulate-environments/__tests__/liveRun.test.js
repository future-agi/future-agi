import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import { runSummaryKey } from "src/api/simulate-environments/runCalls";

const authState = vi.hoisted(() => ({
  authenticated: true,
  user: { accessToken: "jwt-live-token" },
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => authState,
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: vi.fn(),
    },
  };
});

vi.mock("src/utils/logger", () => ({
  default: {
    debug: vi.fn(),
    info: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
  },
}));

const axios = (await import("src/utils/axios")).default;
const {
  LIVE_LISTEN_UNAVAILABLE_REASON,
  LIVE_POLL_INTERVAL_MS,
  LIVE_RUN_STATUS,
  LIVE_SOCKET_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_VIEW_EVENT_TYPE,
  LIVE_WS_FRAME_TYPE,
  applyLiveEventsToSnapshot,
  applyLiveEventsToTrial,
  computeLiveRunCounts,
  fetchAllLiveRunEvents,
  fetchLiveRunEvents,
  fetchLiveRunSnapshot,
  fetchLiveTrialEvidence,
  isTerminalLiveRunStatus,
  liveRunEventsPath,
  liveRunKey,
  liveRunSnapshotPath,
  liveTrialEvidenceKey,
  liveTrialEvidencePath,
  parseLiveCursor,
  useLiveRun,
  useLiveTrialEvidence,
} = await import("../liveRun");

const clone = (value) => JSON.parse(JSON.stringify(value));

class FakeWebSocket {
  static CONNECTING = 0;

  static OPEN = 1;

  static CLOSING = 2;

  static CLOSED = 3;

  static instances = [];

  constructor(url) {
    this.url = url;
    this.readyState = FakeWebSocket.CONNECTING;
    this.onopen = null;
    this.onmessage = null;
    this.onerror = null;
    this.onclose = null;
    this.close = vi.fn(() => {
      this.readyState = FakeWebSocket.CLOSED;
    });
    FakeWebSocket.instances.push(this);
  }

  emitOpen() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  emitMessage(frame) {
    this.onmessage?.({
      data: typeof frame === "string" ? frame : JSON.stringify(frame),
    });
  }

  emitError() {
    this.onerror?.(new Event("error"));
  }

  emitClose(code = 1006, reason = "") {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code, reason });
  }
}

function createQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        gcTime: 1000 * 60 * 5,
      },
    },
  });
}

function createWrapper(queryClient) {
  function QueryWrapper({ children }) {
    return createElement(
      QueryClientProvider,
      { client: queryClient },
      children,
    );
  }
  QueryWrapper.propTypes = {
    children: PropTypes.node.isRequired,
  };
  return QueryWrapper;
}

function assertCountInvariants(snapshot) {
  const { counts, critical } = snapshot.run;
  expect(counts.done).toBe(counts.passed + counts.failed + counts.not_scored);
  expect(counts.total).toBe(
    counts.queued +
      counts.running +
      counts.grading +
      counts.done +
      counts.interrupted +
      counts.not_started,
  );
  expect(critical.passed + critical.failed).toBeLessThanOrEqual(critical.total);
}

describe("liveRun paths, keys, and fetchers", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("builds contracted apiPath URLs and separate query keys without forking runSummaryKey", () => {
    const executionId = LIVE_VIEW_IDS.testExecutionId;
    const callExecutionId = LIVE_VIEW_IDS.callExecutionRunningId;

    expect(liveRunSnapshotPath(executionId)).toBe(
      `/simulate/v3/test-executions/${executionId}/live/`,
    );
    expect(liveRunEventsPath(executionId)).toBe(
      `/simulate/v3/test-executions/${executionId}/live/events/`,
    );
    expect(liveTrialEvidencePath(executionId, callExecutionId)).toBe(
      `/simulate/v3/test-executions/${executionId}/live/trials/${callExecutionId}/`,
    );

    expect(liveRunKey(executionId)).not.toEqual(runSummaryKey(executionId));
    expect(liveTrialEvidenceKey(executionId, callExecutionId)).toEqual([
      "simulation-live-trial",
      executionId,
      callExecutionId,
    ]);
  });

  it("fetches snapshot, events with query params, and trial evidence", async () => {
    const executionId = LIVE_VIEW_IDS.testExecutionId;
    const callExecutionId = LIVE_VIEW_IDS.callExecutionRunningId;

    axios.get
      .mockResolvedValueOnce({ data: LIVE_VIEW_FIXTURES.snapshotRunning })
      .mockResolvedValueOnce({ data: LIVE_VIEW_FIXTURES.eventsPage })
      .mockResolvedValueOnce({ data: LIVE_VIEW_FIXTURES.trialEvidenceLive });

    const snapshot = await fetchLiveRunSnapshot(executionId);
    expect(snapshot).toEqual(LIVE_VIEW_FIXTURES.snapshotRunning);
    expect(axios.get).toHaveBeenNthCalledWith(
      1,
      liveRunSnapshotPath(executionId),
      { signal: undefined },
    );

    const events = await fetchLiveRunEvents(executionId, {
      after: "18",
      limit: 50,
      scenarioKey: "cancel-subscription__t1",
    });
    expect(events).toEqual(LIVE_VIEW_FIXTURES.eventsPage);
    expect(axios.get).toHaveBeenNthCalledWith(
      2,
      liveRunEventsPath(executionId),
      {
        params: {
          limit: 50,
          after: "18",
          scenario_key: "cancel-subscription__t1",
        },
        signal: undefined,
      },
    );

    const evidence = await fetchLiveTrialEvidence(executionId, callExecutionId);
    expect(evidence).toEqual(LIVE_VIEW_FIXTURES.trialEvidenceLive);
    expect(axios.get).toHaveBeenNthCalledWith(
      3,
      liveTrialEvidencePath(executionId, callExecutionId),
      { signal: undefined },
    );
  });

  it("drains fetchAllLiveRunEvents across pages while has_more is true and stops on stagnant cursor", async () => {
    const executionId = LIVE_VIEW_IDS.testExecutionId;

    axios.get
      .mockResolvedValueOnce({
        data: {
          events: [
            {
              seq: 19,
              type: LIVE_VIEW_EVENT_TYPE.HEARTBEAT,
              at: "2026-12-04T10:15:31Z",
              scenario_key: null,
              payload: { active: [], queued: 1 },
            },
          ],
          cursor: "19",
          has_more: true,
        },
      })
      .mockResolvedValueOnce({
        data: {
          events: [
            {
              seq: 20,
              type: LIVE_VIEW_EVENT_TYPE.HEARTBEAT,
              at: "2026-12-04T10:15:32Z",
              scenario_key: null,
              payload: { active: [], queued: 1 },
            },
          ],
          cursor: "20",
          has_more: false,
        },
      });

    const result = await fetchAllLiveRunEvents(executionId, { after: "18" });
    expect(result.events.map((item) => item.seq)).toEqual([19, 20]);
    expect(result.cursor).toBe("20");
    expect(result.hasMore).toBe(false);
    expect(axios.get).toHaveBeenCalledTimes(2);

    // Non-advancing cursor guard prevents infinite loop
    axios.get.mockReset();
    axios.get.mockResolvedValue({
      data: { events: [], cursor: "20", has_more: true },
    });
    const guarded = await fetchAllLiveRunEvents(executionId, { after: "20" });
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(guarded.cursor).toBe("20");
  });

  it("parses cursors and identifies terminal run statuses", () => {
    expect(parseLiveCursor("18")).toBe(18);
    expect(parseLiveCursor(24)).toBe(24);
    expect(parseLiveCursor("")).toBe(0);
    expect(parseLiveCursor(null)).toBe(0);

    expect(isTerminalLiveRunStatus(LIVE_RUN_STATUS.RUNNING)).toBe(false);
    expect(isTerminalLiveRunStatus(LIVE_RUN_STATUS.QUEUED)).toBe(false);
    expect(isTerminalLiveRunStatus(LIVE_RUN_STATUS.STOP_REQUESTED)).toBe(false);
    expect(isTerminalLiveRunStatus(LIVE_RUN_STATUS.COMPLETED)).toBe(true);
    expect(isTerminalLiveRunStatus(LIVE_RUN_STATUS.STOPPED)).toBe(true);
    expect(isTerminalLiveRunStatus(LIVE_RUN_STATUS.STOP_UNCONFIRMED)).toBe(
      true,
    );
    expect(isTerminalLiveRunStatus(LIVE_RUN_STATUS.CLEANUP_FAILED)).toBe(true);
    expect(isTerminalLiveRunStatus(LIVE_RUN_STATUS.FAILED)).toBe(true);
    expect(isTerminalLiveRunStatus(LIVE_RUN_STATUS.INTERRUPTED)).toBe(true);
  });
});

describe("applyLiveEventsToSnapshot reducer", () => {
  it("merges lifecycle, turn, pause/resume, monitor, and terminal events while preserving count invariants", () => {
    const initial = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    assertCountInvariants(initial);

    const events = [
      {
        seq: 19,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_STARTED,
        at: "2026-12-04T10:15:31.000Z",
        scenario_key: "address-change__t1",
        payload: {
          scenario_key: "address-change__t1",
          world_index: 1,
          scenario_attempt: 1,
        },
      },
      {
        seq: 20,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
        at: "2026-12-04T10:15:32.000Z",
        scenario_key: "cancel-subscription__t1",
        payload: {
          ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
          turn: 2,
        },
      },
      {
        seq: 21,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_GRADING,
        at: "2026-12-04T10:15:35.000Z",
        scenario_key: "cancel-subscription__t1",
        payload: { scenario_key: "cancel-subscription__t1" },
      },
      {
        seq: 22,
        type: LIVE_VIEW_EVENT_TYPE.PROVIDER_PAUSED,
        at: "2026-12-04T10:15:36.000Z",
        scenario_key: null,
        payload: LIVE_VIEW_FIXTURES.alkV14Events.provider_paused,
      },
      {
        seq: 23,
        type: LIVE_VIEW_EVENT_TYPE.CALL_MONITOR,
        at: "2026-12-04T10:15:37.000Z",
        scenario_key: "address-change__t1",
        payload: {
          scenario_key: "address-change__t1",
          provider: "vapi",
          expires_at: "2026-12-04T10:45:00.000Z",
          redacted: true,
        },
      },
    ];

    const updated = applyLiveEventsToSnapshot(initial, events);
    assertCountInvariants(updated);

    // Input snapshot was not mutated
    expect(initial.cursor).toBe("18");
    expect(initial.run.counts.queued).toBe(1);

    expect(updated.cursor).toBe("23");
    expect(updated.run.last_event_at).toBe("2026-12-04T10:15:37.000Z");
    expect(updated.run.counts).toEqual({
      total: 4,
      queued: 0,
      running: 1,
      grading: 1,
      done: 2,
      passed: 1,
      failed: 1,
      not_scored: 0,
      interrupted: 0,
      not_started: 0,
    });
    expect(updated.run.pause).toEqual({
      provider: "vapi",
      status_code: 429,
      retry_after_s: 30,
      since: "2026-12-04T10:15:36.000Z",
    });
    expect(updated.run.listen_live).toEqual({ available: true, reason: null });

    const cancelTrial = updated.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    expect(cancelTrial.state).toBe(LIVE_TRIAL_STATE.GRADING);
    expect(cancelTrial.turn_count).toBe(3);

    const addressTrial = updated.trials.find(
      (trial) => trial.scenario_key === "address-change__t1",
    );
    expect(addressTrial.state).toBe(LIVE_TRIAL_STATE.RUNNING);
    expect(addressTrial.started_at).toBe("2026-12-04T10:15:31.000Z");

    // Provider resumed clears pause; terminal closes listen and completes run
    const finished = applyLiveEventsToSnapshot(updated, [
      {
        seq: 24,
        type: LIVE_VIEW_EVENT_TYPE.PROVIDER_RESUMED,
        at: "2026-12-04T10:16:00.000Z",
        scenario_key: null,
        payload: { provider: "vapi" },
      },
      {
        seq: 25,
        type: LIVE_VIEW_EVENT_TYPE.TERMINAL,
        at: "2026-12-04T10:16:10.000Z",
        scenario_key: null,
        payload: {
          stage: "completed",
          reason: null,
          failure: null,
          scenario_counts: { passed: 3, failed: 1, errored: 0, skipped: 0 },
        },
      },
    ]);
    assertCountInvariants(finished);
    expect(finished.run.pause).toBeNull();
    expect(finished.run.status).toBe(LIVE_RUN_STATUS.COMPLETED);
    expect(finished.run.ended_at).toBe("2026-12-04T10:16:10.000Z");
    expect(finished.run.listen_live).toEqual({
      available: false,
      reason: LIVE_LISTEN_UNAVAILABLE_REASON.CALL_ENDED,
    });
  });

  it("preserves finalized trial receipts and never reverts done trials to running", () => {
    const initial = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    const updated = applyLiveEventsToSnapshot(initial, [
      {
        seq: 19,
        type: LIVE_VIEW_EVENT_TYPE.HEARTBEAT,
        at: "2026-12-04T10:15:31.000Z",
        scenario_key: null,
        payload: {
          active: ["billing-refund-eligible__t1", "address-change__t1"],
          queued: 0,
        },
      },
      {
        seq: 20,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
        at: "2026-12-04T10:15:32.000Z",
        scenario_key: "billing-refund-eligible__t1",
        payload: {
          ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
          scenario_key: "billing-refund-eligible__t1",
          turn: 9,
        },
      },
    ]);

    const doneTrial = updated.trials.find(
      (trial) => trial.scenario_key === "billing-refund-eligible__t1",
    );
    expect(doneTrial.state).toBe(LIVE_TRIAL_STATE.DONE);
    expect(doneTrial.verdict).toBe("passed");
    expect(doneTrial.turn_count).toBe(6);
    assertCountInvariants(updated);
  });

  it("deduplicates by seq and (scenario_key, turn) across out-of-order and overlapping events", () => {
    const initial = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    const events = [
      // Stale seq <= 18 is ignored
      {
        seq: 18,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
        at: "2026-12-04T10:15:29.000Z",
        scenario_key: "cancel-subscription__t1",
        payload: { ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn, turn: 1 },
      },
      // Out of order seq 20 before seq 19
      {
        seq: 20,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
        at: "2026-12-04T10:15:33.000Z",
        scenario_key: "cancel-subscription__t1",
        payload: { ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn, turn: 2 },
      },
      // Duplicate turn 1 at new seq 19 must not inflate turn_count beyond 2
      {
        seq: 19,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
        at: "2026-12-04T10:15:31.000Z",
        scenario_key: "cancel-subscription__t1",
        payload: { ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn, turn: 1 },
      },
      // Duplicate seq 20
      {
        seq: 20,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
        at: "2026-12-04T10:15:33.000Z",
        scenario_key: "cancel-subscription__t1",
        payload: { ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn, turn: 2 },
      },
    ];

    const updated = applyLiveEventsToSnapshot(initial, events);
    const cancelTrial = updated.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    expect(updated.cursor).toBe("20");
    expect(cancelTrial.turn_count).toBe(3);

    // Re-applying already-applied seqs returns original reference unchanged
    expect(applyLiveEventsToSnapshot(updated, events)).toBe(updated);
  });

  it("does not prematurely flip stop_requested to stopped on canceled terminal event", () => {
    const stopping = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    stopping.run.status = LIVE_RUN_STATUS.STOP_REQUESTED;

    const afterCancelTerminal = applyLiveEventsToSnapshot(stopping, [
      {
        seq: 19,
        type: LIVE_VIEW_EVENT_TYPE.TERMINAL,
        at: "2026-12-04T10:16:00.000Z",
        scenario_key: null,
        payload: {
          stage: "canceled",
          reason: "user_canceled",
          failure: null,
          scenario_counts: { passed: 1, failed: 1, errored: 0, skipped: 2 },
        },
      },
    ]);

    expect(afterCancelTerminal.run.status).toBe(LIVE_RUN_STATUS.STOP_REQUESTED);
  });

  it("ignores provider_paused on terminal runs and tolerates unknown future event types", () => {
    const terminal = clone(LIVE_VIEW_FIXTURES.snapshotStopped);
    const updated = applyLiveEventsToSnapshot(terminal, [
      {
        seq: 32,
        type: LIVE_VIEW_EVENT_TYPE.PROVIDER_PAUSED,
        at: "2026-12-04T10:18:10.000Z",
        scenario_key: null,
        payload: LIVE_VIEW_FIXTURES.alkV14Events.provider_paused,
      },
      {
        seq: 33,
        type: "future_v15_custom_event",
        at: "2026-12-04T10:18:12.000Z",
        scenario_key: null,
        payload: { extra: true },
      },
    ]);

    expect(updated.cursor).toBe("33");
    expect(updated.run.pause).toBeNull();
    expect(updated.run.last_event_at).toBe("2026-12-04T10:18:12.000Z");
  });

  it("computes counts including unmeasured not_scored trials", () => {
    const { counts, critical } = computeLiveRunCounts([
      { critical: true, state: LIVE_TRIAL_STATE.DONE, verdict: "passed" },
      { critical: true, state: LIVE_TRIAL_STATE.DONE, verdict: "unmeasured" },
      { critical: false, state: LIVE_TRIAL_STATE.INTERRUPTED, verdict: null },
      { critical: false, state: LIVE_TRIAL_STATE.NOT_STARTED, verdict: null },
    ]);
    expect(counts).toEqual({
      total: 4,
      queued: 0,
      running: 0,
      grading: 0,
      done: 2,
      passed: 1,
      failed: 0,
      not_scored: 1,
      interrupted: 1,
      not_started: 1,
    });
    expect(critical).toEqual({ total: 2, passed: 1, failed: 0 });
  });
});

describe("applyLiveEventsToTrial reducer", () => {
  it("merges turns sorted by turn index, deduplicates (scenario_key, turn), and ignores other scenarios", () => {
    const evidence = clone(LIVE_VIEW_FIXTURES.trialEvidenceLive);
    const turn2 = {
      ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
      turn: 2,
      role: "caller",
      text: "Yes, please cancel and refund.",
    };
    const otherScenarioTurn = {
      ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
      scenario_key: "address-change__t1",
      turn: 0,
      text: "Different scenario.",
    };

    const updated = applyLiveEventsToTrial(
      evidence,
      [
        // Duplicate of existing turn 1
        {
          seq: 19,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:31Z",
          scenario_key: "cancel-subscription__t1",
          payload: LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
        },
        {
          seq: 20,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:35Z",
          scenario_key: "address-change__t1",
          payload: otherScenarioTurn,
        },
        {
          seq: 21,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:36Z",
          scenario_key: "cancel-subscription__t1",
          payload: turn2,
        },
        // Duplicate turn 2 at higher seq
        {
          seq: 22,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:37Z",
          scenario_key: "cancel-subscription__t1",
          payload: turn2,
        },
        {
          seq: 23,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_GRADING,
          at: "2026-12-04T10:15:40Z",
          scenario_key: "cancel-subscription__t1",
          payload: { scenario_key: "cancel-subscription__t1" },
        },
      ],
      "cancel-subscription__t1",
    );

    expect(updated.turns.map((turn) => turn.turn)).toEqual([0, 1, 2]);
    expect(updated.listen).toEqual({
      available: false,
      url: null,
      reason: LIVE_LISTEN_UNAVAILABLE_REASON.CALL_ENDED,
    });
  });

  it("never copies listen_url from call_monitor events into trial evidence", () => {
    const evidence = clone(LIVE_VIEW_FIXTURES.trialEvidenceLive);
    evidence.listen = {
      available: false,
      url: null,
      reason: LIVE_LISTEN_UNAVAILABLE_REASON.NOT_CONNECTED,
    };
    const result = applyLiveEventsToTrial(
      evidence,
      [
        {
          seq: 20,
          type: LIVE_VIEW_EVENT_TYPE.CALL_MONITOR,
          at: "2026-12-04T10:15:32Z",
          scenario_key: "cancel-subscription__t1",
          payload: LIVE_VIEW_FIXTURES.alkV14Events.call_monitor,
        },
      ],
      "cancel-subscription__t1",
    );
    expect(result.listen.url).toBeNull();
  });

  it("never mutates finalized trial evidence when final is true", () => {
    const finalEvidence = clone(LIVE_VIEW_FIXTURES.trialEvidenceFinal);
    const result = applyLiveEventsToTrial(
      finalEvidence,
      [
        {
          seq: 30,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:16:00Z",
          scenario_key: "billing-refund-eligible__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            scenario_key: "billing-refund-eligible__t1",
            turn: 5,
          },
        },
      ],
      "billing-refund-eligible__t1",
    );
    expect(result).toBe(finalEvidence);
    expect(result.turns).toHaveLength(1);
  });
});

describe("useLiveRun and useLiveTrialEvidence hooks", () => {
  const originalWebSocket = globalThis.WebSocket;
  const executionId = LIVE_VIEW_IDS.testExecutionId;
  const runningCallId = LIVE_VIEW_IDS.callExecutionRunningId;

  beforeEach(() => {
    FakeWebSocket.instances = [];
    globalThis.WebSocket = FakeWebSocket;
    localStorage.clear();
    authState.authenticated = true;
    authState.user = { accessToken: "jwt-live-token" };
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
    globalThis.WebSocket = originalWebSocket;
    localStorage.clear();
  });

  it("T5: handles legacy guests with no scenario_turn events cleanly at trial level", async () => {
    const legacySnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    legacySnapshot.trials[2].turn_count = 0;

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        return Promise.resolve({ data: legacySnapshot });
      }
      if (url === liveRunEventsPath(executionId)) {
        return Promise.resolve({
          data: { events: [], cursor: legacySnapshot.cursor, has_more: false },
        });
      }
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        return Promise.resolve({
          data: {
            turns: [],
            subgoals: [],
            evals: [],
            recording: null,
            listen: {
              available: false,
              url: null,
              reason: LIVE_LISTEN_UNAVAILABLE_REASON.UNAVAILABLE,
            },
            final: false,
          },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const wrapper = createWrapper(queryClient);

    const { result } = renderHook(
      () => ({
        liveRun: useLiveRun(executionId),
        trialEvidence: useLiveTrialEvidence(executionId, runningCallId),
      }),
      { wrapper },
    );

    await waitFor(() => {
      expect(result.current.liveRun.run).not.toBeNull();
      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    const socket = FakeWebSocket.instances[0];
    act(() => {
      socket.emitOpen();
    });

    // Legacy guest sends scenario_started + heartbeat, never scenario_turn
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 19,
        event: {
          seq: 19,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_STARTED,
          at: "2026-12-04T10:15:35.000Z",
          scenario_key: "address-change__t1",
          payload: {
            scenario_key: "address-change__t1",
            world_index: 1,
            scenario_attempt: 1,
          },
        },
      });
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 20,
        event: {
          seq: 20,
          type: LIVE_VIEW_EVENT_TYPE.HEARTBEAT,
          at: "2026-12-04T10:15:40.000Z",
          scenario_key: null,
          payload: {
            active: ["cancel-subscription__t1", "address-change__t1"],
            queued: 0,
          },
        },
      });
    });

    await waitFor(() => {
      expect(result.current.liveRun.cursor).toBe("20");
    });

    expect(result.current.liveRun.error).toBeNull();
    expect(result.current.liveRun.run.counts.running).toBe(2);
    expect(result.current.liveRun.run.counts.queued).toBe(0);
    assertCountInvariants(result.current.liveRun.snapshot);
    expect(result.current.trialEvidence.turns).toEqual([]);
    expect(result.current.trialEvidence.error).toBeNull();
  });

  it("T6: detects WS sequence gap, catches up across paginated /live/events without duplicate turns, and handles resync frames", async () => {
    const initialSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    const updatedSnapshotWithReceipt = clone(
      LIVE_VIEW_FIXTURES.snapshotRunning,
    );
    updatedSnapshotWithReceipt.cursor = "21";
    updatedSnapshotWithReceipt.trials[2].state = LIVE_TRIAL_STATE.DONE;
    updatedSnapshotWithReceipt.trials[2].verdict = "passed";
    updatedSnapshotWithReceipt.run.counts.running = 0;
    updatedSnapshotWithReceipt.run.counts.done = 3;
    updatedSnapshotWithReceipt.run.counts.passed = 2;

    let snapshotCalls = 0;
    let eventsCalls = 0;

    axios.get.mockImplementation((url, config) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotCalls += 1;
        return Promise.resolve({
          data:
            snapshotCalls === 1 ? initialSnapshot : updatedSnapshotWithReceipt,
        });
      }
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        return Promise.resolve({
          data: clone(LIVE_VIEW_FIXTURES.trialEvidenceLive),
        });
      }
      if (url === liveRunEventsPath(executionId)) {
        eventsCalls += 1;
        const after = config?.params?.after;
        // Initial open catch-up returns empty
        if (eventsCalls === 1) {
          return Promise.resolve({
            data: { events: [], cursor: "18", has_more: false },
          });
        }
        // Gap catch-up page 1 (after=18): seq 19 (duplicate turn 1) + seq 20 (turn 2), has_more: true
        if (after === "18") {
          return Promise.resolve({
            data: {
              events: [
                {
                  seq: 19,
                  type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
                  at: "2026-12-04T10:15:31.000Z",
                  scenario_key: "cancel-subscription__t1",
                  payload: {
                    ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
                    turn: 1,
                  },
                },
                {
                  seq: 20,
                  type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
                  at: "2026-12-04T10:15:34.000Z",
                  scenario_key: "cancel-subscription__t1",
                  payload: {
                    ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
                    turn: 2,
                    role: "caller",
                    text: "Please proceed with cancellation.",
                  },
                },
              ],
              cursor: "20",
              has_more: true,
            },
          });
        }
        // Gap catch-up page 2 (after=20): seq 21 (turn 3), has_more: false
        if (after === "20") {
          return Promise.resolve({
            data: {
              events: [
                {
                  seq: 21,
                  type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
                  at: "2026-12-04T10:15:38.000Z",
                  scenario_key: "cancel-subscription__t1",
                  payload: {
                    ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
                    turn: 3,
                    role: "agent",
                    text: "Your subscription is now canceled.",
                  },
                },
              ],
              cursor: "21",
              has_more: false,
            },
          });
        }
        // Resync frame catch-up after=21 returns empty -> triggers snapshot refresh
        return Promise.resolve({
          data: { events: [], cursor: "21", has_more: false },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const wrapper = createWrapper(queryClient);

    const { result } = renderHook(
      () => ({
        liveRun: useLiveRun(executionId),
        trialEvidence: useLiveTrialEvidence(executionId, runningCallId),
      }),
      { wrapper },
    );

    await waitFor(() => {
      expect(result.current.liveRun.cursor).toBe("18");
      expect(result.current.trialEvidence.turns).toHaveLength(2);
      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    const socket = FakeWebSocket.instances[0];
    act(() => {
      socket.emitOpen();
    });

    await waitFor(() => {
      expect(eventsCalls).toBe(1);
    });

    // Drop seq 19 & 20 and deliver seq 21 directly -> triggers cursor catch-up
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 21,
        event: {
          seq: 21,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:38.000Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            turn: 3,
            role: "agent",
            text: "Your subscription is now canceled.",
          },
        },
      });
    });

    await waitFor(() => {
      expect(result.current.liveRun.cursor).toBe("21");
      expect(
        result.current.trialEvidence.turns.map((turn) => turn.turn),
      ).toEqual([0, 1, 2, 3]);
    });

    const runningTrial = result.current.liveRun.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    expect(runningTrial.turn_count).toBe(4);

    // Duplicate WS frame seq 21 is ignored with no extra network requests
    const callsBeforeDuplicate = eventsCalls;
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 21,
        event: {
          seq: 21,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:38.000Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            turn: 3,
          },
        },
      });
    });
    expect(eventsCalls).toBe(callsBeforeDuplicate);
    expect(result.current.trialEvidence.turns).toHaveLength(4);

    // Resync frame with no new events triggers authoritative snapshot refresh (e.g. receipt landed)
    act(() => {
      socket.emitMessage({ type: LIVE_WS_FRAME_TYPE.RESYNC });
    });

    await waitFor(() => {
      expect(result.current.liveRun.run.counts.passed).toBe(2);
    });
    assertCountInvariants(result.current.liveRun.snapshot);
  });

  it("T7: falls back to 3 s snapshot and trial polling when WS is blocked and stops polling on terminal status", async () => {
    vi.useFakeTimers();

    const poll1 = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    const poll2 = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    poll2.cursor = "19";
    poll2.trials[2].turn_count = 3;
    const poll3Terminal = clone(LIVE_VIEW_FIXTURES.snapshotStopped);

    const trialPoll1 = clone(LIVE_VIEW_FIXTURES.trialEvidenceLive);
    const trialPoll2Final = clone(LIVE_VIEW_FIXTURES.trialEvidenceFinal);

    let snapshotFetchCount = 0;
    let trialFetchCount = 0;
    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotFetchCount += 1;
        if (snapshotFetchCount === 1) return Promise.resolve({ data: poll1 });
        if (snapshotFetchCount === 2) return Promise.resolve({ data: poll2 });
        return Promise.resolve({ data: poll3Terminal });
      }
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        trialFetchCount += 1;
        return Promise.resolve({
          data: trialFetchCount === 1 ? trialPoll1 : trialPoll2Final,
        });
      }
      return Promise.resolve({
        data: { events: [], cursor: "18", has_more: false },
      });
    });

    const queryClient = createQueryClient();
    const wrapper = createWrapper(queryClient);

    const { result } = renderHook(
      () => {
        const liveRun = useLiveRun(executionId);
        const trialEvidence = useLiveTrialEvidence(executionId, runningCallId, {
          pollFallback: liveRun.isPollingFallback,
        });
        return { liveRun, trialEvidence };
      },
      { wrapper },
    );

    // Flush initial snapshot and trial queries
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(snapshotFetchCount).toBe(1);
    expect(trialFetchCount).toBe(1);
    expect(result.current.liveRun.cursor).toBe("18");
    expect(FakeWebSocket.instances).toHaveLength(1);

    // Block/fail WebSocket (non-auth 1006)
    await act(async () => {
      FakeWebSocket.instances[0].emitError();
      FakeWebSocket.instances[0].emitClose(1006);
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(result.current.liveRun.isPollingFallback).toBe(true);

    // Advance 3 s -> first fallback poll fires for both snapshot and trial evidence
    await act(async () => {
      await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(snapshotFetchCount).toBe(2);
    expect(result.current.liveRun.cursor).toBe("19");
    expect(trialFetchCount).toBe(2);
    expect(result.current.trialEvidence.isFinal).toBe(true);

    // Advance another 3 s -> terminal snapshot arrives -> polling & WS both stop; final trial does not re-poll
    await act(async () => {
      await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(snapshotFetchCount).toBe(3);
    expect(trialFetchCount).toBe(2);
    expect(result.current.liveRun.isTerminal).toBe(true);
    expect(result.current.liveRun.run.status).toBe(LIVE_RUN_STATUS.STOPPED);
    expect(result.current.liveRun.isPollingFallback).toBe(false);

    // Further timer advancement causes zero additional polls or sockets
    const socketCountAtTerminal = FakeWebSocket.instances.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS * 5);
    });
    expect(snapshotFetchCount).toBe(3);
    expect(trialFetchCount).toBe(2);
    expect(FakeWebSocket.instances).toHaveLength(socketCountAtTerminal);
  });

  it("stops fallback polling and catches up from cursor once WS reconnects", async () => {
    vi.useFakeTimers();

    const poll1 = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    const poll2 = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    poll2.cursor = "19";
    let snapshotCalls = 0;
    let eventsCalls = 0;

    axios.get.mockImplementation((url, config) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotCalls += 1;
        return Promise.resolve({ data: snapshotCalls === 1 ? poll1 : poll2 });
      }
      if (url === liveRunEventsPath(executionId)) {
        eventsCalls += 1;
        expect(config?.params?.after).toBe("19");
        return Promise.resolve({
          data: {
            events: [
              {
                seq: 20,
                type: LIVE_VIEW_EVENT_TYPE.HEARTBEAT,
                at: "2026-12-04T10:15:45.000Z",
                scenario_key: null,
                payload: { active: ["cancel-subscription__t1"], queued: 1 },
              },
            ],
            cursor: "20",
            has_more: false,
          },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const { result, unmount } = renderHook(() => useLiveRun(executionId), {
      wrapper: createWrapper(queryClient),
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(FakeWebSocket.instances).toHaveLength(1);

    await act(async () => {
      FakeWebSocket.instances[0].emitClose(1006);
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(result.current.isPollingFallback).toBe(true);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(snapshotCalls).toBe(2);
    expect(result.current.cursor).toBe("19");
    expect(FakeWebSocket.instances.length).toBeGreaterThanOrEqual(2);

    const latestSocket =
      FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
    await act(async () => {
      latestSocket.emitOpen();
      await vi.advanceTimersByTimeAsync(1);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });

    expect(result.current.isConnected).toBe(true);
    expect(result.current.isPollingFallback).toBe(false);
    expect(eventsCalls).toBe(1);
    expect(result.current.cursor).toBe("20");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS * 3);
    });
    expect(snapshotCalls).toBe(2);
    unmount();
  });

  it("does not fall back to 3 s polling or retry WS on 4401/4403 auth close", async () => {
    vi.useFakeTimers();

    let snapshotFetchCount = 0;
    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotFetchCount += 1;
        return Promise.resolve({
          data: clone(LIVE_VIEW_FIXTURES.snapshotRunning),
        });
      }
      return Promise.resolve({
        data: { events: [], cursor: "18", has_more: false },
      });
    });

    const queryClient = createQueryClient();
    const wrapper = createWrapper(queryClient);

    const { result } = renderHook(() => useLiveRun(executionId), { wrapper });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(snapshotFetchCount).toBe(1);
    expect(FakeWebSocket.instances).toHaveLength(1);

    await act(async () => {
      FakeWebSocket.instances[0].emitClose(4403);
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(result.current.socketStatus).toBe(LIVE_SOCKET_STATUS.AUTH_ERROR);
    expect(result.current.authErrorCode).toBe(4403);
    expect(result.current.isPollingFallback).toBe(false);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS * 4);
    });
    expect(snapshotFetchCount).toBe(1);
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it("T8: rehydrates running state cleanly across unmount/remount and fresh-client reload without resetting", async () => {
    const runningSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        return Promise.resolve({ data: clone(runningSnapshot) });
      }
      if (url === liveRunEventsPath(executionId)) {
        return Promise.resolve({
          data: { events: [], cursor: runningSnapshot.cursor, has_more: false },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    // 1. Remount with shared QueryClient
    const sharedQueryClient = createQueryClient();
    const sharedWrapper = createWrapper(sharedQueryClient);

    const firstMount = renderHook(() => useLiveRun(executionId), {
      wrapper: sharedWrapper,
    });
    await waitFor(() => {
      expect(firstMount.result.current.run?.status).toBe(
        LIVE_RUN_STATUS.RUNNING,
      );
      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    const firstSocket = FakeWebSocket.instances[0];
    act(() => {
      firstSocket.emitOpen();
    });

    firstMount.unmount();
    expect(firstSocket.close).toHaveBeenCalledTimes(1);

    const remount = renderHook(() => useLiveRun(executionId), {
      wrapper: sharedWrapper,
    });
    // Immediately retains running snapshot from cache on remount without reset
    expect(remount.result.current.run?.status).toBe(LIVE_RUN_STATUS.RUNNING);
    expect(remount.result.current.run?.counts.done).toBe(2);
    expect(remount.result.current.isTerminal).toBe(false);
    await waitFor(() => {
      expect(FakeWebSocket.instances).toHaveLength(2);
    });
    remount.unmount();

    // 2. Full reload with brand-new QueryClient
    const reloadedQueryClient = createQueryClient();
    const reloaded = renderHook(() => useLiveRun(executionId), {
      wrapper: createWrapper(reloadedQueryClient),
    });
    await waitFor(() => {
      expect(reloaded.result.current.run?.status).toBe(LIVE_RUN_STATUS.RUNNING);
      expect(reloaded.result.current.cursor).toBe("18");
      expect(reloaded.result.current.isTerminal).toBe(false);
    });
    reloaded.unmount();
  });

  it("never opens a WebSocket for an already-terminal run and closes WS immediately on terminal event", async () => {
    // 1. Already-terminal snapshot
    axios.get.mockResolvedValueOnce({
      data: clone(LIVE_VIEW_FIXTURES.snapshotStopped),
    });

    const terminalClient = createQueryClient();
    const terminalHook = renderHook(() => useLiveRun(executionId), {
      wrapper: createWrapper(terminalClient),
    });

    await waitFor(() => {
      expect(terminalHook.result.current.isTerminal).toBe(true);
    });
    expect(FakeWebSocket.instances).toHaveLength(0);
    terminalHook.unmount();

    // 2. Active run transitions to terminal via WS frame
    const finalSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotStopped);
    finalSnapshot.run.status = LIVE_RUN_STATUS.COMPLETED;
    let snapshotCalls = 0;

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotCalls += 1;
        return Promise.resolve({
          data:
            snapshotCalls === 1
              ? clone(LIVE_VIEW_FIXTURES.snapshotRunning)
              : finalSnapshot,
        });
      }
      return Promise.resolve({
        data: { events: [], cursor: "18", has_more: false },
      });
    });

    const activeClient = createQueryClient();
    const activeHook = renderHook(() => useLiveRun(executionId), {
      wrapper: createWrapper(activeClient),
    });

    await waitFor(() => {
      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    const socket = FakeWebSocket.instances[0];
    act(() => {
      socket.emitOpen();
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 19,
        event: {
          seq: 19,
          type: LIVE_VIEW_EVENT_TYPE.TERMINAL,
          at: "2026-12-04T10:17:15.000Z",
          scenario_key: null,
          payload: {
            stage: "completed",
            reason: null,
            failure: null,
            scenario_counts: { passed: 3, failed: 1, errored: 0, skipped: 0 },
          },
        },
      });
    });

    await waitFor(() => {
      expect(activeHook.result.current.isTerminal).toBe(true);
      expect(socket.close).toHaveBeenCalledTimes(1);
    });
    activeHook.unmount();
  });

  it("refreshes mounted trial evidence via REST when redacted call_monitor event arrives over WS", async () => {
    let trialEvidenceCalls = 0;
    const evidenceBeforeMonitor = clone(LIVE_VIEW_FIXTURES.trialEvidenceLive);
    evidenceBeforeMonitor.listen = {
      available: false,
      url: null,
      reason: LIVE_LISTEN_UNAVAILABLE_REASON.NOT_CONNECTED,
    };
    const evidenceAfterMonitor = clone(LIVE_VIEW_FIXTURES.trialEvidenceLive);

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        return Promise.resolve({
          data: clone(LIVE_VIEW_FIXTURES.snapshotRunning),
        });
      }
      if (url === liveRunEventsPath(executionId)) {
        return Promise.resolve({
          data: { events: [], cursor: "18", has_more: false },
        });
      }
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        trialEvidenceCalls += 1;
        return Promise.resolve({
          data:
            trialEvidenceCalls === 1
              ? evidenceBeforeMonitor
              : evidenceAfterMonitor,
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const { result } = renderHook(
      () => ({
        liveRun: useLiveRun(executionId),
        trialEvidence: useLiveTrialEvidence(executionId, runningCallId),
      }),
      { wrapper: createWrapper(queryClient) },
    );

    await waitFor(() => {
      expect(FakeWebSocket.instances).toHaveLength(1);
      expect(result.current.trialEvidence.listen?.available).toBe(false);
    });

    const socket = FakeWebSocket.instances[0];
    act(() => {
      socket.emitOpen();
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 19,
        event: {
          seq: 19,
          type: LIVE_VIEW_EVENT_TYPE.CALL_MONITOR,
          at: "2026-12-04T10:15:32.000Z",
          scenario_key: "cancel-subscription__t1",
          payload: LIVE_VIEW_FIXTURES.alkV14Events.call_monitor_redacted,
        },
      });
    });

    await waitFor(() => {
      expect(result.current.trialEvidence.listen?.available).toBe(true);
      expect(result.current.trialEvidence.listen?.url).toBe(
        evidenceAfterMonitor.listen.url,
      );
    });
    expect(trialEvidenceCalls).toBe(2);
  });
});
