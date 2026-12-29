import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import { StrictMode, createElement } from "react";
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
const logger = (await import("src/utils/logger")).default;
const {
  LIVE_AGENT_STAGE_TYPE,
  LIVE_EVENTS_MAX_PAGES,
  LIVE_LISTEN_UNAVAILABLE_REASON,
  LIVE_EVAL_STATUS,
  LIVE_POLL_INTERVAL_MS,
  LIVE_RUN_STATUS,
  LIVE_SOCKET_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_TURN_ROLE,
  LIVE_VIEW_EVENT_TYPE,
  LIVE_WS_FRAME_TYPE,
  applyLiveEventsToSnapshot,
  applyLiveEventsToTrial,
  computeLiveRunCounts,
  countTrialTurnsForRun,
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

  it("fetches snapshot, events with opaque cursor query params, and trial evidence", async () => {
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
      after: "cur_abc_18",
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
          after: "cur_abc_18",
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

  it("drains fetchAllLiveRunEvents across pages with opaque cursors and stops on stagnant cursor", async () => {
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
          cursor: "cur_abc_19",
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
          cursor: "cur_abc_20",
          has_more: false,
        },
      });

    const result = await fetchAllLiveRunEvents(executionId, {
      after: "cur_abc_18",
    });
    expect(result.events.map((item) => item.seq)).toEqual([19, 20]);
    expect(result.cursor).toBe("cur_abc_20");
    expect(result.hasMore).toBe(false);
    expect(axios.get).toHaveBeenCalledTimes(2);

    // Non-advancing cursor guard prevents infinite loop
    axios.get.mockReset();
    axios.get.mockResolvedValue({
      data: { events: [], cursor: "cur_abc_20", has_more: true },
    });
    const guarded = await fetchAllLiveRunEvents(executionId, {
      after: "cur_abc_20",
    });
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(guarded.cursor).toBe("cur_abc_20");
    expect(guarded.hasMore).toBe(false);
  });

  it("identifies terminal and non-terminal run statuses", () => {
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
  it("merges lifecycle, turn, pause/resume, monitor, and advisory terminal events while preserving opaque cursors and count invariants", () => {
    const initial = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    initial.cursor = "cur_opaque_18";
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

    // Input snapshot was not mutated, and opaque cursor was NOT synthesized from event.seq
    expect(initial.cursor).toBe("cur_opaque_18");
    expect(initial.run.counts.queued).toBe(1);
    expect(updated.cursor).toBe("cur_opaque_18");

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

    // Provider resumed clears pause; guest terminal clears pause & listen_live
    // but leaves terminal run.status and ended_at to platform finalization.
    const afterGuestTerminal = applyLiveEventsToSnapshot(
      updated,
      [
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
      ],
      { lastAppliedSeq: 23, cursor: "cur_opaque_25" },
    );
    assertCountInvariants(afterGuestTerminal);
    expect(afterGuestTerminal.cursor).toBe("cur_opaque_25");
    expect(afterGuestTerminal.run.pause).toBeNull();
    expect(afterGuestTerminal.run.status).toBe(LIVE_RUN_STATUS.RUNNING);
    expect(afterGuestTerminal.run.ended_at).toBeNull();
    expect(afterGuestTerminal.run.listen_live).toEqual({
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

  it("deduplicates by lastAppliedSeq, seq, and (scenario_key, turn) while keeping opaque cursor intact", () => {
    const initial = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    initial.cursor = "cur_opaque_18";
    const events = [
      // Stale seq <= 18 is ignored via lastAppliedSeq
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

    const updated = applyLiveEventsToSnapshot(initial, events, {
      lastAppliedSeq: 18,
    });
    const cancelTrial = updated.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    expect(updated.cursor).toBe("cur_opaque_18");
    expect(cancelTrial.turn_count).toBe(3);

    // Re-applying already-applied seqs returns original reference unchanged
    expect(
      applyLiveEventsToSnapshot(updated, events, { lastAppliedSeq: 20 }),
    ).toBe(updated);
  });

  it("keeps stop_requested unchanged when guest emits terminal with stage completed or canceled", () => {
    const stopping = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    stopping.run.status = LIVE_RUN_STATUS.STOP_REQUESTED;

    const afterCompletedTerminal = applyLiveEventsToSnapshot(stopping, [
      {
        seq: 19,
        type: LIVE_VIEW_EVENT_TYPE.TERMINAL,
        at: "2026-12-04T10:16:00.000Z",
        scenario_key: null,
        payload: {
          stage: "completed",
          reason: null,
          failure: null,
          scenario_counts: { passed: 2, failed: 1, errored: 0, skipped: 1 },
        },
      },
    ]);

    expect(afterCompletedTerminal.run.status).toBe(
      LIVE_RUN_STATUS.STOP_REQUESTED,
    );
  });

  it("ignores provider_paused on terminal runs and tolerates unknown future event types", () => {
    const terminal = clone(LIVE_VIEW_FIXTURES.snapshotStopped);
    terminal.cursor = "cur_stopped_31";
    const updated = applyLiveEventsToSnapshot(
      terminal,
      [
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
      ],
      { lastAppliedSeq: 31, cursor: "cur_stopped_33" },
    );

    expect(updated.cursor).toBe("cur_stopped_33");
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

  it("resets trial turn_count and seen turns on scenario_retried so retried turns start fresh from 0", () => {
    const base = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    const updated = applyLiveEventsToSnapshot(base, [
      {
        seq: 19,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
        at: "2026-12-04T10:15:31Z",
        scenario_key: "cancel-subscription__t1",
        payload: {
          ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
          turn: 2,
          text: "Attempt 1 turn 2",
        },
      },
      {
        seq: 20,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_GRADING,
        at: "2026-12-04T10:15:32Z",
        scenario_key: "cancel-subscription__t1",
        payload: { scenario_key: "cancel-subscription__t1" },
      },
      {
        seq: 21,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_RETRIED,
        at: "2026-12-04T10:15:35Z",
        scenario_key: "cancel-subscription__t1",
        payload: { scenario_key: "cancel-subscription__t1", attempt: 2 },
      },
      {
        seq: 22,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
        at: "2026-12-04T10:15:37Z",
        scenario_key: "cancel-subscription__t1",
        payload: {
          ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
          turn: 0,
          text: "Attempt 2 turn 0",
        },
      },
      {
        seq: 23,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
        at: "2026-12-04T10:15:39Z",
        scenario_key: "cancel-subscription__t1",
        payload: {
          ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
          turn: 1,
          text: "Attempt 2 turn 1",
        },
      },
    ]);

    const retriedTrial = updated.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    expect(retriedTrial.state).toBe(LIVE_TRIAL_STATE.RUNNING);
    expect(retriedTrial.turn_count).toBe(2);
    expect(retriedTrial.attempt_number).toBe(2);
    assertCountInvariants(updated);
  });

  it("updates attempt_number immediately on scenario_retried with explicit attempt_number or implicit ALK increment", () => {
    const base = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    const targetTrial = base.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    targetTrial.state = LIVE_TRIAL_STATE.RUNNING;
    targetTrial.turn_count = 0;
    targetTrial.attempt_number = 1;

    // ALK scenario_retried payload carries from_world/to_world/cause with no explicit attempt number.
    const afterImplicitRetry = applyLiveEventsToSnapshot(base, [
      {
        seq: 30,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_RETRIED,
        at: "2026-12-04T10:15:35Z",
        scenario_key: "cancel-subscription__t1",
        payload: {
          scenario_key: "cancel-subscription__t1",
          from_world: 0,
          to_world: 1,
          cause: "provider_rate_limited",
        },
      },
    ]);
    const implicitTrial = afterImplicitRetry.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    expect(implicitTrial.attempt_number).toBe(2);
    expect(implicitTrial.state).toBe(LIVE_TRIAL_STATE.RUNNING);

    // Explicit attempt_number advances directly even when turn_count is already 0.
    const afterExplicitRetry = applyLiveEventsToSnapshot(afterImplicitRetry, [
      {
        seq: 31,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_RETRIED,
        at: "2026-12-04T10:15:40Z",
        scenario_key: "cancel-subscription__t1",
        payload: {
          scenario_key: "cancel-subscription__t1",
          attempt_number: 4,
        },
      },
    ]);
    const explicitTrial = afterExplicitRetry.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    expect(explicitTrial.attempt_number).toBe(4);
  });

  it("counts distinct turn indices across gaps instead of max(turn_count, turn + 1)", () => {
    const base = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    base.run.agent.type_stage = LIVE_AGENT_STAGE_TYPE.CHAT;
    base.trials = base.trials.map((trial) =>
      trial.scenario_key === "address-change__t1"
        ? { ...trial, state: LIVE_TRIAL_STATE.RUNNING, turn_count: 0 }
        : trial,
    );

    const afterTurn0 = applyLiveEventsToSnapshot(base, [
      {
        seq: 19,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
        at: "2026-12-04T10:15:31.000Z",
        scenario_key: "address-change__t1",
        payload: {
          ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
          scenario_key: "address-change__t1",
          turn: 0,
          role: LIVE_TURN_ROLE.CALLER,
        },
      },
    ]);
    // Turn 1 rejected by server ingest -> turn 2 arrives next
    const afterTurn2 = applyLiveEventsToSnapshot(afterTurn0, [
      {
        seq: 20,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
        at: "2026-12-04T10:15:33.000Z",
        scenario_key: "address-change__t1",
        payload: {
          ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
          scenario_key: "address-change__t1",
          turn: 2,
          role: LIVE_TURN_ROLE.AGENT,
        },
      },
    ]);
    // Duplicate turn 2 at a later seq must not increment distinct count
    const afterDupTurn2 = applyLiveEventsToSnapshot(afterTurn2, [
      {
        seq: 21,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
        at: "2026-12-04T10:15:34.000Z",
        scenario_key: "address-change__t1",
        payload: {
          ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
          scenario_key: "address-change__t1",
          turn: 2,
          role: LIVE_TURN_ROLE.AGENT,
        },
      },
    ]);

    const trial = afterDupTurn2.trials.find(
      (item) => item.scenario_key === "address-change__t1",
    );
    expect(trial.turn_count).toBe(2);
  });

  it("counts agent and worker turns only for voice runs while counting all turns for chat runs", () => {
    const turnEvents = [
      { seq: 19, turn: 0, role: LIVE_TURN_ROLE.CALLER },
      { seq: 20, turn: 1, role: LIVE_TURN_ROLE.AGENT },
      { seq: 21, turn: 2, role: LIVE_TURN_ROLE.USER },
      { seq: 22, turn: 3, role: LIVE_TURN_ROLE.SYSTEM },
      { seq: 23, turn: 4, role: LIVE_TURN_ROLE.WORKER },
    ].map(({ seq, turn, role }) => ({
      seq,
      type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
      at: `2026-12-04T10:15:3${seq - 18}.000Z`,
      scenario_key: "address-change__t1",
      payload: {
        ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
        scenario_key: "address-change__t1",
        turn,
        role,
      },
    }));

    const voiceBase = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    voiceBase.run.agent.type_stage = LIVE_AGENT_STAGE_TYPE.CALL;
    const voiceUpdated = applyLiveEventsToSnapshot(voiceBase, turnEvents);
    const voiceTrial = voiceUpdated.trials.find(
      (trial) => trial.scenario_key === "address-change__t1",
    );
    expect(voiceTrial.state).toBe(LIVE_TRIAL_STATE.RUNNING);
    expect(voiceTrial.turn_count).toBe(2);
    expect(
      countTrialTurnsForRun(
        voiceUpdated.run,
        turnEvents.map((event) => event.payload),
      ),
    ).toBe(2);

    const chatBase = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    chatBase.run.agent.type_stage = LIVE_AGENT_STAGE_TYPE.CHAT;
    const chatUpdated = applyLiveEventsToSnapshot(chatBase, turnEvents);
    const chatTrial = chatUpdated.trials.find(
      (trial) => trial.scenario_key === "address-change__t1",
    );
    expect(chatTrial.turn_count).toBe(5);
    expect(
      countTrialTurnsForRun(
        chatUpdated.run,
        turnEvents.map((event) => event.payload),
      ),
    ).toBe(5);
  });

  it("never mutates server_now from untrusted guest event.at even when skewed 10 minutes ahead", () => {
    const base = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    base.server_now = "2026-12-04T10:15:30.000Z";

    const updated = applyLiveEventsToSnapshot(base, [
      {
        seq: 19,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
        at: "2026-12-04T10:25:30.000Z",
        scenario_key: "cancel-subscription__t1",
        payload: {
          ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
          turn: 3,
          role: LIVE_TURN_ROLE.AGENT,
        },
      },
    ]);

    expect(updated.server_now).toBe("2026-12-04T10:15:30.000Z");
    expect(updated.run.last_event_at).toBe("2026-12-04T10:25:30.000Z");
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

  it("drops cached turns and clears listen state on scenario_retried before merging retried attempt turns", () => {
    const evidence = clone(LIVE_VIEW_FIXTURES.trialEvidenceLive);
    evidence.listen = {
      available: true,
      mode: "livekit",
      provider: "vapi",
      url: "wss://monitor.vapi.example/calls/attempt1/listen?sig=old",
      livekit_url: "wss://lk.example",
      livekit_token: "old-token",
      expires_at: "2026-12-04T10:45:00.000Z",
      reason: null,
    };

    const updated = applyLiveEventsToTrial(
      evidence,
      [
        // Retry for another scenario must not wipe this trial.
        {
          seq: 19,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_RETRIED,
          at: "2026-12-04T10:15:31Z",
          scenario_key: "other-scenario__t1",
          payload: { scenario_key: "other-scenario__t1", attempt: 2 },
        },
        // Retry for this trial drops attempt 1 turns 0 & 1 and clears cached listen.
        {
          seq: 20,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_RETRIED,
          at: "2026-12-04T10:15:32Z",
          scenario_key: "cancel-subscription__t1",
          payload: { scenario_key: "cancel-subscription__t1", attempt: 2 },
        },
        // Attempt 2 restarts turn numbering at 0 and 1.
        {
          seq: 21,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:34Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            turn: 0,
            role: "caller",
            text: "Retried attempt turn 0",
          },
        },
        {
          seq: 22,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:36Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            turn: 1,
            role: "agent",
            text: "Retried attempt turn 1",
          },
        },
      ],
      "cancel-subscription__t1",
    );

    expect(updated.turns).toHaveLength(2);
    expect(updated.turns.map((turn) => [turn.turn, turn.text])).toEqual([
      [0, "Retried attempt turn 0"],
      [1, "Retried attempt turn 1"],
    ]);
    expect(updated.listen).toEqual({
      available: false,
      mode: null,
      provider: null,
      url: null,
      livekit_url: null,
      livekit_token: null,
      expires_at: null,
      reason: LIVE_LISTEN_UNAVAILABLE_REASON.NOT_CONNECTED,
    });
  });
});

describe("useLiveRun and useLiveTrialEvidence hooks", () => {
  const originalWebSocket = globalThis.WebSocket;
  const executionId = LIVE_VIEW_IDS.testExecutionId;
  const runningCallId = LIVE_VIEW_IDS.callExecutionRunningId;

  beforeEach(() => {
    FakeWebSocket.instances = [];
    // Sockets open only once the tab knows its account (open-authenticated-socket).
    sessionStorage.setItem(SS_KEY_USER_ID, "user-live-run-test");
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
    legacySnapshot.cursor = "cur_legacy_18";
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
      expect(result.current.liveRun.run.counts.running).toBe(2);
    });

    // Opaque server cursor is preserved verbatim (never synthesized to "20")
    expect(result.current.liveRun.cursor).toBe("cur_legacy_18");
    expect(result.current.liveRun.error).toBeNull();
    expect(result.current.liveRun.run.counts.queued).toBe(0);
    assertCountInvariants(result.current.liveRun.snapshot);
    expect(result.current.trialEvidence.turns).toEqual([]);
    expect(result.current.trialEvidence.error).toBeNull();
  });

  it("T6: preserves opaque non-numeric cursors across WS gap resync without duplicate turns", async () => {
    const initialSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    initialSnapshot.cursor = "cur_abc_18";

    const requestedAfterCursors = [];
    let eventsCalls = 0;

    axios.get.mockImplementation((url, config) => {
      if (url === liveRunSnapshotPath(executionId)) {
        return Promise.resolve({ data: clone(initialSnapshot) });
      }
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        return Promise.resolve({
          data: clone(LIVE_VIEW_FIXTURES.trialEvidenceLive),
        });
      }
      if (url === liveRunEventsPath(executionId)) {
        eventsCalls += 1;
        const after = config?.params?.after;
        requestedAfterCursors.push(after);
        // Initial open catch-up returns empty with same opaque cursor
        if (eventsCalls === 1) {
          return Promise.resolve({
            data: { events: [], cursor: "cur_abc_18", has_more: false },
          });
        }
        // Gap catch-up page 1 (after=cur_abc_18): seq 19 (already seen via WS!) + seq 20 (turn 2), has_more: true
        if (after === "cur_abc_18") {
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
              cursor: "cur_abc_20",
              has_more: true,
            },
          });
        }
        // Gap catch-up page 2 (after=cur_abc_20): seq 21 (turn 3), has_more: false
        if (after === "cur_abc_20") {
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
              cursor: "cur_abc_21",
              has_more: false,
            },
          });
        }
        return Promise.resolve({
          data: { events: [], cursor: after, has_more: false },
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
      expect(result.current.liveRun.cursor).toBe("cur_abc_18");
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

    // Deliver seq 19 over WS -> opaque cursor remains "cur_abc_18" (NOT "19")
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 19,
        event: {
          seq: 19,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:31.000Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            turn: 1,
          },
        },
      });
    });
    expect(result.current.liveRun.cursor).toBe("cur_abc_18");

    // Drop seq 20 and deliver seq 21 -> gap detected against WS seq 19 -> fetches after=cur_abc_18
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
      expect(result.current.liveRun.cursor).toBe("cur_abc_21");
      expect(
        result.current.trialEvidence.turns.map((turn) => turn.turn),
      ).toEqual([0, 1, 2, 3]);
    });

    expect(requestedAfterCursors).toEqual([
      "cur_abc_18",
      "cur_abc_18",
      "cur_abc_20",
    ]);

    const runningTrial = result.current.liveRun.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    // Voice call counts agent turns only (initial 2 + turn 3 agent; turn 2 caller excluded).
    expect(runningTrial.turn_count).toBe(3);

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
  });

  it("refreshes authoritative snapshot and mounted trial evidence on resync even when pending events also arrive", async () => {
    const initialSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    initialSnapshot.cursor = "cur_r_18";

    // Receipt landed for cancel-subscription__t1 at the same time address-change__t1 emitted an event
    const snapshotAfterReceipt = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    snapshotAfterReceipt.cursor = "cur_r_18";
    snapshotAfterReceipt.trials[2].state = LIVE_TRIAL_STATE.DONE;
    snapshotAfterReceipt.trials[2].verdict = "passed";
    snapshotAfterReceipt.run.counts.running = 0;
    snapshotAfterReceipt.run.counts.done = 3;
    snapshotAfterReceipt.run.counts.passed = 2;

    const finalCancelEvidence = clone(LIVE_VIEW_FIXTURES.trialEvidenceFinal);
    finalCancelEvidence.turns[0].scenario_key = "cancel-subscription__t1";

    let snapshotCalls = 0;
    let trialEvidenceCalls = 0;
    let eventsCalls = 0;

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotCalls += 1;
        return Promise.resolve({
          data: snapshotCalls === 1 ? initialSnapshot : snapshotAfterReceipt,
        });
      }
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        trialEvidenceCalls += 1;
        return Promise.resolve({
          data:
            trialEvidenceCalls === 1
              ? clone(LIVE_VIEW_FIXTURES.trialEvidenceLive)
              : finalCancelEvidence,
        });
      }
      if (url === liveRunEventsPath(executionId)) {
        eventsCalls += 1;
        if (eventsCalls === 1) {
          return Promise.resolve({
            data: { events: [], cursor: "cur_r_18", has_more: false },
          });
        }
        // Pending event on another trial alongside the receipt!
        return Promise.resolve({
          data: {
            events: [
              {
                seq: 19,
                type: LIVE_VIEW_EVENT_TYPE.SCENARIO_STARTED,
                at: "2026-12-04T10:15:40.000Z",
                scenario_key: "address-change__t1",
                payload: {
                  scenario_key: "address-change__t1",
                  world_index: 2,
                  scenario_attempt: 1,
                },
              },
            ],
            cursor: "cur_r_19",
            has_more: false,
          },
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
      expect(result.current.trialEvidence.isFinal).toBe(false);
    });

    const socket = FakeWebSocket.instances[0];
    act(() => {
      socket.emitOpen();
    });
    await waitFor(() => {
      expect(eventsCalls).toBe(1);
    });

    act(() => {
      socket.emitMessage({ type: LIVE_WS_FRAME_TYPE.RESYNC });
    });

    await waitFor(() => {
      // Authoritative receipt verdict, counts, and final trial evidence ALL updated
      expect(result.current.liveRun.run.counts.passed).toBe(2);
      expect(result.current.trialEvidence.isFinal).toBe(true);
      // Pending event on the other trial was ALSO applied
      expect(result.current.liveRun.run.counts.running).toBe(1);
      expect(result.current.liveRun.cursor).toBe("cur_r_19");
    });

    const finishedTrial = result.current.liveRun.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    expect(finishedTrial.state).toBe(LIVE_TRIAL_STATE.DONE);
    expect(finishedTrial.verdict).toBe("passed");
    assertCountInvariants(result.current.liveRun.snapshot);
  });

  it("continues bounded catch-up batches beyond 25 pages while has_more is true with no further WS frames", async () => {
    const totalPages = LIVE_EVENTS_MAX_PAGES + 3; // 28 pages (> 25)
    const initialSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    initialSnapshot.cursor = "cur_page_0";
    initialSnapshot.trials[2].turn_count = 0;

    const terminalSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotStopped);
    terminalSnapshot.run.status = LIVE_RUN_STATUS.COMPLETED;
    terminalSnapshot.cursor = `cur_page_${totalPages}`;

    let snapshotCalls = 0;
    const seenCursors = [];

    axios.get.mockImplementation((url, config) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotCalls += 1;
        return Promise.resolve({
          data: snapshotCalls === 1 ? initialSnapshot : terminalSnapshot,
        });
      }
      if (url === liveRunEventsPath(executionId)) {
        const after = config?.params?.after ?? "cur_page_0";
        seenCursors.push(after);
        const match = /^cur_page_(\d+)$/.exec(after);
        const pageIndex = match ? Number.parseInt(match[1], 10) + 1 : 1;
        if (pageIndex > totalPages) {
          return Promise.resolve({
            data: {
              events: [],
              cursor: `cur_page_${totalPages}`,
              has_more: false,
            },
          });
        }
        const isLastPage = pageIndex === totalPages;
        const pageEvents = [
          {
            seq: pageIndex,
            type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
            at: `2026-12-04T10:16:${String(pageIndex).padStart(2, "0")}.000Z`,
            scenario_key: "cancel-subscription__t1",
            payload: {
              ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
              turn: pageIndex - 1,
              text: `Turn ${pageIndex - 1}`,
            },
          },
        ];
        if (isLastPage) {
          pageEvents.push({
            seq: pageIndex + 1,
            type: LIVE_VIEW_EVENT_TYPE.TERMINAL,
            at: "2026-12-04T10:17:00.000Z",
            scenario_key: null,
            payload: {
              stage: "completed",
              reason: null,
              failure: null,
              scenario_counts: { passed: 3, failed: 1, errored: 0, skipped: 0 },
            },
          });
        }
        return Promise.resolve({
          data: {
            events: pageEvents,
            cursor: `cur_page_${pageIndex}`,
            has_more: !isLastPage,
          },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const { result, unmount } = renderHook(() => useLiveRun(executionId), {
      wrapper: createWrapper(queryClient),
    });

    await waitFor(() => {
      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    // Open socket and send ZERO WS frames; all 28 pages must drain automatically
    const socket = FakeWebSocket.instances[0];
    act(() => {
      socket.emitOpen();
    });

    await waitFor(() => {
      expect(result.current.isTerminal).toBe(true);
      expect(result.current.cursor).toBe(`cur_page_${totalPages}`);
    });

    expect(seenCursors).toHaveLength(totalPages);
    expect(seenCursors[0]).toBe("cur_page_0");
    expect(seenCursors[totalPages - 1]).toBe(`cur_page_${totalPages - 1}`);
    expect(snapshotCalls).toBe(2);
    expect(socket.close).toHaveBeenCalledTimes(1);
    unmount();
  });

  it("keeps streaming open on guest terminal during delayed finalization and stop_requested races until server snapshot confirms terminal", async () => {
    vi.useFakeTimers();

    const stopRequestedSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    stopRequestedSnapshot.cursor = "cur_stop_18";
    stopRequestedSnapshot.run.status = LIVE_RUN_STATUS.STOP_REQUESTED;

    const confirmedStoppedSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotStopped);
    confirmedStoppedSnapshot.cursor = "cur_stop_20";

    let snapshotCalls = 0;
    let trialEvidenceCalls = 0;

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotCalls += 1;
        // 1: initial load (stop_requested), 2: immediate refresh after guest terminal (still stop_requested - delayed finalization!), 3: 3s poll confirms stopped
        if (snapshotCalls <= 2) {
          return Promise.resolve({ data: clone(stopRequestedSnapshot) });
        }
        return Promise.resolve({ data: clone(confirmedStoppedSnapshot) });
      }
      if (url === liveRunEventsPath(executionId)) {
        return Promise.resolve({
          data: { events: [], cursor: "cur_stop_18", has_more: false },
        });
      }
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        trialEvidenceCalls += 1;
        return Promise.resolve({
          data:
            trialEvidenceCalls === 1
              ? clone(LIVE_VIEW_FIXTURES.trialEvidenceLive)
              : clone(LIVE_VIEW_FIXTURES.trialEvidenceFinal),
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const { result, unmount } = renderHook(
      () => ({
        liveRun: useLiveRun(executionId),
        trialEvidence: useLiveTrialEvidence(executionId, runningCallId),
      }),
      { wrapper: createWrapper(queryClient) },
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(result.current.liveRun.run?.status).toBe(
      LIVE_RUN_STATUS.STOP_REQUESTED,
    );
    expect(FakeWebSocket.instances).toHaveLength(1);

    const socket = FakeWebSocket.instances[0];
    await act(async () => {
      socket.emitOpen();
      await vi.advanceTimersByTimeAsync(0);
    });

    // Guest emits terminal { stage: "completed" } during stop_requested race
    await act(async () => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 19,
        event: {
          seq: 19,
          type: LIVE_VIEW_EVENT_TYPE.TERMINAL,
          at: "2026-12-04T10:16:50.000Z",
          scenario_key: null,
          payload: {
            stage: "completed",
            reason: null,
            failure: null,
            scenario_counts: { passed: 2, failed: 1, errored: 0, skipped: 1 },
          },
        },
      });
      await vi.advanceTimersByTimeAsync(1);
    });

    // Must NOT flip to completed or close WS while platform still reports stop_requested
    expect(snapshotCalls).toBe(2);
    expect(result.current.liveRun.run.status).toBe(
      LIVE_RUN_STATUS.STOP_REQUESTED,
    );
    expect(result.current.liveRun.isTerminal).toBe(false);
    expect(socket.close).not.toHaveBeenCalled();

    // 3 s later, finalization poll confirms stopped -> WS closes and polling stops
    await act(async () => {
      await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });

    expect(snapshotCalls).toBe(3);
    expect(result.current.liveRun.isTerminal).toBe(true);
    expect(result.current.liveRun.run.status).toBe(LIVE_RUN_STATUS.STOPPED);
    expect(socket.close).toHaveBeenCalledTimes(1);

    // No further polls after server confirms terminal
    await act(async () => {
      await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS * 3);
    });
    expect(snapshotCalls).toBe(3);
    unmount();
  });

  it("retries authoritative refresh after a failed post-terminal snapshot fetch and closes once confirmed", async () => {
    vi.useFakeTimers();

    const runningSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    runningSnapshot.cursor = "cur_retry_18";
    const completedSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotStopped);
    completedSnapshot.cursor = "cur_retry_20";
    completedSnapshot.run.status = LIVE_RUN_STATUS.COMPLETED;

    let snapshotCalls = 0;

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotCalls += 1;
        if (snapshotCalls === 1) {
          return Promise.resolve({ data: clone(runningSnapshot) });
        }
        if (snapshotCalls === 2) {
          return Promise.reject(new Error("503 temporary backend error"));
        }
        return Promise.resolve({ data: clone(completedSnapshot) });
      }
      return Promise.resolve({
        data: { events: [], cursor: "cur_retry_18", has_more: false },
      });
    });

    const queryClient = createQueryClient();
    const { result, unmount } = renderHook(() => useLiveRun(executionId), {
      wrapper: createWrapper(queryClient),
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const socket = FakeWebSocket.instances[0];
    await act(async () => {
      socket.emitOpen();
      await vi.advanceTimersByTimeAsync(0);
    });

    // Guest terminal triggers immediate refresh which fails with 503
    await act(async () => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 19,
        event: {
          seq: 19,
          type: LIVE_VIEW_EVENT_TYPE.TERMINAL,
          at: "2026-12-04T10:17:00.000Z",
          scenario_key: null,
          payload: {
            stage: "completed",
            reason: null,
            failure: null,
            scenario_counts: { passed: 3, failed: 1, errored: 0, skipped: 0 },
          },
        },
      });
      await vi.advanceTimersByTimeAsync(1);
    });

    expect(snapshotCalls).toBe(2);
    expect(result.current.isTerminal).toBe(false);
    expect(socket.close).not.toHaveBeenCalled();
    expect(logger.warn).toHaveBeenCalled();

    // 3 s later, retry succeeds with server-confirmed completed status
    await act(async () => {
      await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });

    expect(snapshotCalls).toBe(3);
    expect(result.current.isTerminal).toBe(true);
    expect(result.current.run.status).toBe(LIVE_RUN_STATUS.COMPLETED);
    expect(socket.close).toHaveBeenCalledTimes(1);
    unmount();
  });

  it("T7: falls back to 3 s snapshot and trial polling when WS is blocked and stops polling on terminal status", async () => {
    vi.useFakeTimers();

    const poll1 = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    poll1.cursor = "cur_poll_18";
    const poll2 = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    poll2.cursor = "cur_poll_19";
    poll2.trials[2].turn_count = 3;
    const poll3Terminal = clone(LIVE_VIEW_FIXTURES.snapshotStopped);
    poll3Terminal.cursor = "cur_poll_31";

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
        data: { events: [], cursor: "cur_poll_18", has_more: false },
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

    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(snapshotFetchCount).toBe(1);
    expect(trialFetchCount).toBe(1);
    expect(result.current.liveRun.cursor).toBe("cur_poll_18");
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
    expect(result.current.liveRun.cursor).toBe("cur_poll_19");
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

  it("stops fallback polling, refreshes authoritative snapshot, and catches up from cursor once WS reconnects", async () => {
    vi.useFakeTimers();

    const poll1 = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    poll1.cursor = "cur_rec_18";
    const poll2 = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    poll2.cursor = "cur_rec_19";
    const reconnectSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    reconnectSnapshot.cursor = "cur_rec_19";
    reconnectSnapshot.trials[2].state = LIVE_TRIAL_STATE.DONE;
    reconnectSnapshot.trials[2].verdict = "passed";
    reconnectSnapshot.run.counts.running = 0;
    reconnectSnapshot.run.counts.done = 3;
    reconnectSnapshot.run.counts.passed = 2;

    let snapshotCalls = 0;
    let eventsCalls = 0;

    axios.get.mockImplementation((url, config) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotCalls += 1;
        if (snapshotCalls === 1) return Promise.resolve({ data: poll1 });
        if (snapshotCalls === 2) return Promise.resolve({ data: poll2 });
        return Promise.resolve({ data: reconnectSnapshot });
      }
      if (url === liveRunEventsPath(executionId)) {
        eventsCalls += 1;
        expect(config?.params?.after).toBe("cur_rec_19");
        return Promise.resolve({
          data: {
            events: [
              {
                seq: 20,
                type: LIVE_VIEW_EVENT_TYPE.SCENARIO_STARTED,
                at: "2026-12-04T10:15:45.000Z",
                scenario_key: "address-change__t1",
                payload: {
                  scenario_key: "address-change__t1",
                  world_index: 1,
                  scenario_attempt: 1,
                },
              },
            ],
            cursor: "cur_rec_20",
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
    expect(result.current.cursor).toBe("cur_rec_19");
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
    expect(snapshotCalls).toBe(3);
    expect(eventsCalls).toBe(1);
    expect(result.current.run.counts.passed).toBe(2);
    expect(result.current.run.counts.running).toBe(1);
    expect(result.current.cursor).toBe("cur_rec_20");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS * 3);
    });
    expect(snapshotCalls).toBe(3);
    unmount();
  });

  it("keeps 3 s REST polling active without retrying WS on 4403 auth close, and stops polling on 1008 policy close", async () => {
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

    const { result, unmount } = renderHook(() => useLiveRun(executionId), {
      wrapper,
    });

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
    expect(result.current.isPollingFallback).toBe(true);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS * 2);
    });
    expect(snapshotFetchCount).toBeGreaterThanOrEqual(2);
    expect(FakeWebSocket.instances).toHaveLength(1);
    unmount();

    // 1008 (feature flag disabled) stops both WS and REST fallback polling.
    const policyClient = createQueryClient();
    const policyWrapper = createWrapper(policyClient);
    const fetchesBeforePolicy = snapshotFetchCount;
    const socketsBeforePolicy = FakeWebSocket.instances.length;

    const policyHook = renderHook(() => useLiveRun(executionId), {
      wrapper: policyWrapper,
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(snapshotFetchCount).toBe(fetchesBeforePolicy + 1);
    expect(FakeWebSocket.instances).toHaveLength(socketsBeforePolicy + 1);

    await act(async () => {
      FakeWebSocket.instances[socketsBeforePolicy].emitClose(1008);
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(policyHook.result.current.socketStatus).toBe(
      LIVE_SOCKET_STATUS.AUTH_ERROR,
    );
    expect(policyHook.result.current.authErrorCode).toBe(1008);
    expect(policyHook.result.current.isPollingFallback).toBe(false);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS * 4);
    });
    expect(snapshotFetchCount).toBe(fetchesBeforePolicy + 1);
    expect(FakeWebSocket.instances).toHaveLength(socketsBeforePolicy + 1);
    policyHook.unmount();
  });

  it("T8: rehydrates running state cleanly across unmount/remount and fresh-client reload without resetting", async () => {
    const runningSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    runningSnapshot.cursor = "cur_reload_18";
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
      expect(reloaded.result.current.cursor).toBe("cur_reload_18");
      expect(reloaded.result.current.isTerminal).toBe(false);
    });
    reloaded.unmount();
  });

  it("never opens a WebSocket for an already-terminal run", async () => {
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
  });

  it("buffers WS seq 21 arriving before initial REST catch-up returns seq 19-21 without dropping turns 0 and 1", async () => {
    const initialSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    initialSnapshot.cursor = "cur_init_18";
    initialSnapshot.trials[2].turn_count = 0;

    const emptyLiveEvidence = {
      turns: [],
      subgoals: [],
      evals: [],
      recording: null,
      listen: {
        available: false,
        url: null,
        reason: LIVE_LISTEN_UNAVAILABLE_REASON.NOT_CONNECTED,
      },
      final: false,
    };

    let resolveInitialCatchUp;
    const initialCatchUpPromise = new Promise((resolve) => {
      resolveInitialCatchUp = resolve;
    });

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        return Promise.resolve({ data: clone(initialSnapshot) });
      }
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        return Promise.resolve({ data: clone(emptyLiveEvidence) });
      }
      if (url === liveRunEventsPath(executionId)) {
        return initialCatchUpPromise;
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const { result, unmount } = renderHook(
      () => ({
        liveRun: useLiveRun(executionId),
        trialEvidence: useLiveTrialEvidence(executionId, runningCallId),
      }),
      { wrapper: createWrapper(queryClient) },
    );

    await waitFor(() => {
      expect(FakeWebSocket.instances).toHaveLength(1);
      expect(result.current.trialEvidence.evidence).not.toBeNull();
    });

    const socket = FakeWebSocket.instances[0];
    act(() => {
      socket.emitOpen();
    });

    // Deliver seq 21 (turn 2) and seq 22 (turn 3) while initial catch-up is still pending
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 21,
        event: {
          seq: 21,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:33.000Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            turn: 2,
            text: "Turn 2 via WS",
          },
        },
      });
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 22,
        event: {
          seq: 22,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:34.000Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            turn: 3,
            text: "Turn 3 via WS",
          },
        },
      });
    });

    // Now resolve initial catch-up with seq 19 (turn 0), 20 (turn 1), 21 (turn 2)
    await act(async () => {
      resolveInitialCatchUp({
        data: {
          events: [
            {
              seq: 19,
              type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
              at: "2026-12-04T10:15:31.000Z",
              scenario_key: "cancel-subscription__t1",
              payload: {
                ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
                turn: 0,
                role: "caller",
                text: "Turn 0 via REST",
              },
            },
            {
              seq: 20,
              type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
              at: "2026-12-04T10:15:32.000Z",
              scenario_key: "cancel-subscription__t1",
              payload: {
                ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
                turn: 1,
                role: "agent",
                text: "Turn 1 via REST",
              },
            },
            {
              seq: 21,
              type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
              at: "2026-12-04T10:15:33.000Z",
              scenario_key: "cancel-subscription__t1",
              payload: {
                ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
                turn: 2,
                text: "Turn 2 via REST",
              },
            },
          ],
          cursor: "cur_init_21",
          has_more: false,
        },
      });
    });

    await waitFor(() => {
      expect(
        result.current.trialEvidence.turns.map((turn) => turn.turn),
      ).toEqual([0, 1, 2, 3]);
    });

    expect(result.current.liveRun.cursor).toBe("cur_init_21");
    const runningTrial = result.current.liveRun.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    // Voice call counts agent turns only (turns 1, 2, 3 are agent; turn 0 is caller).
    expect(runningTrial.turn_count).toBe(3);
    unmount();
  });

  it("preserves intervening WS event state across a deferred resync snapshot refresh while honoring receipt finality", async () => {
    const initialSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    initialSnapshot.cursor = "cur_sync_18";

    // Deferred resync snapshot has receipt for cancel-subscription__t1,
    // but still shows address-change__t1 as queued/turn_count=0 (pre-seq 19)
    const olderResyncSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    olderResyncSnapshot.cursor = "cur_sync_18";
    olderResyncSnapshot.trials[2].state = LIVE_TRIAL_STATE.DONE;
    olderResyncSnapshot.trials[2].verdict = "passed";
    olderResyncSnapshot.run.counts.running = 0;
    olderResyncSnapshot.run.counts.done = 3;
    olderResyncSnapshot.run.counts.passed = 2;

    let snapshotCalls = 0;
    let resolveResyncSnapshot;
    const resyncSnapshotPromise = new Promise((resolve) => {
      resolveResyncSnapshot = resolve;
    });

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotCalls += 1;
        if (snapshotCalls === 1) {
          return Promise.resolve({ data: clone(initialSnapshot) });
        }
        return resyncSnapshotPromise;
      }
      if (url === liveRunEventsPath(executionId)) {
        return Promise.resolve({
          data: { events: [], cursor: "cur_sync_18", has_more: false },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const { result, unmount } = renderHook(() => useLiveRun(executionId), {
      wrapper: createWrapper(queryClient),
    });

    await waitFor(() => {
      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    const socket = FakeWebSocket.instances[0];
    act(() => {
      socket.emitOpen();
    });
    await waitFor(() => {
      expect(axios.get).toHaveBeenCalledWith(
        liveRunEventsPath(executionId),
        expect.any(Object),
      );
    });

    // Trigger resync (snapshot #2 is now in flight)
    act(() => {
      socket.emitMessage({ type: LIVE_WS_FRAME_TYPE.RESYNC });
    });

    // While resync snapshot #2 is in flight, WS delivers seq 19 advancing address-change__t1
    // AND a stale turn for cancel-subscription__t1 (which has a receipt in snapshot #2)
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 19,
        event: {
          seq: 19,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:35.000Z",
          scenario_key: "address-change__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            scenario_key: "address-change__t1",
            turn: 0,
            text: "Hello, I moved.",
          },
        },
      });
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 20,
        event: {
          seq: 20,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:36.000Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            scenario_key: "cancel-subscription__t1",
            turn: 5,
            text: "Late live turn after receipt",
          },
        },
      });
    });

    await act(async () => {
      resolveResyncSnapshot({ data: olderResyncSnapshot });
    });

    await waitFor(() => {
      const addressTrial = result.current.trials.find(
        (trial) => trial.scenario_key === "address-change__t1",
      );
      expect(addressTrial.state).toBe(LIVE_TRIAL_STATE.RUNNING);
      expect(addressTrial.turn_count).toBe(1);
    });

    const receiptTrial = result.current.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    expect(receiptTrial.state).toBe(LIVE_TRIAL_STATE.DONE);
    expect(receiptTrial.verdict).toBe("passed");
    expect(result.current.cursor).toBe("cur_sync_18");
    assertCountInvariants(result.current.snapshot);
    unmount();
  });

  it("replays intervening WS events over a deferred queryFn refetch snapshot without reverting state", async () => {
    const initialSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    initialSnapshot.cursor = "cur_qfn_18";

    const olderRefetchSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    olderRefetchSnapshot.cursor = "cur_qfn_18";
    olderRefetchSnapshot.trials[2].state = LIVE_TRIAL_STATE.DONE;
    olderRefetchSnapshot.trials[2].verdict = "passed";
    olderRefetchSnapshot.run.counts.running = 0;
    olderRefetchSnapshot.run.counts.done = 3;
    olderRefetchSnapshot.run.counts.passed = 2;

    let snapshotCalls = 0;
    let resolveRefetchSnapshot;
    const refetchSnapshotPromise = new Promise((resolve) => {
      resolveRefetchSnapshot = resolve;
    });

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotCalls += 1;
        if (snapshotCalls === 1) {
          return Promise.resolve({ data: clone(initialSnapshot) });
        }
        return refetchSnapshotPromise;
      }
      if (url === liveRunEventsPath(executionId)) {
        return Promise.resolve({
          data: { events: [], cursor: "cur_qfn_18", has_more: false },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const { result, unmount } = renderHook(() => useLiveRun(executionId), {
      wrapper: createWrapper(queryClient),
    });

    await waitFor(() => {
      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    const socket = FakeWebSocket.instances[0];
    act(() => {
      socket.emitOpen();
    });
    await waitFor(() => {
      expect(axios.get).toHaveBeenCalledWith(
        liveRunEventsPath(executionId),
        expect.any(Object),
      );
    });

    // Start an explicit queryFn refetch (snapshot #2 in flight while catchUpInFlight is false)
    let refetchPromise;
    act(() => {
      refetchPromise = result.current.refetch();
    });

    // Intervening WS seq 19 arrives and updates cache immediately while queryFn snapshot #2 is in flight
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 19,
        event: {
          seq: 19,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:35.000Z",
          scenario_key: "address-change__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            scenario_key: "address-change__t1",
            turn: 0,
            text: "Hello via WS during queryFn refetch.",
          },
        },
      });
    });

    await waitFor(() => {
      const addressTrial = result.current.trials.find(
        (trial) => trial.scenario_key === "address-change__t1",
      );
      expect(addressTrial.state).toBe(LIVE_TRIAL_STATE.RUNNING);
      expect(addressTrial.turn_count).toBe(1);
    });

    // Now resolve the older deferred queryFn snapshot
    await act(async () => {
      resolveRefetchSnapshot({ data: olderRefetchSnapshot });
      await refetchPromise;
    });

    // Intervening WS state MUST be preserved (NOT reverted to queued/turn_count=0),
    // while authoritative receipt on cancel-subscription__t1 and opaque cursor are intact!
    await waitFor(() => {
      const receiptTrial = result.current.trials.find(
        (trial) => trial.scenario_key === "cancel-subscription__t1",
      );
      expect(receiptTrial.state).toBe(LIVE_TRIAL_STATE.DONE);
      expect(receiptTrial.verdict).toBe("passed");
    });
    const addressTrial = result.current.trials.find(
      (trial) => trial.scenario_key === "address-change__t1",
    );
    expect(addressTrial.state).toBe(LIVE_TRIAL_STATE.RUNNING);
    expect(addressTrial.turn_count).toBe(1);
    expect(result.current.cursor).toBe("cur_qfn_18");
    assertCountInvariants(result.current.snapshot);
    unmount();
  });

  it("applies buffered WS frames and advances lastSeq without looping when REST permanently omits a missing seq", async () => {
    const initialSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    initialSnapshot.cursor = "cur_hole_18";

    let eventsCalls = 0;

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        return Promise.resolve({ data: clone(initialSnapshot) });
      }
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        return Promise.resolve({
          data: clone(LIVE_VIEW_FIXTURES.trialEvidenceLive),
        });
      }
      if (url === liveRunEventsPath(executionId)) {
        eventsCalls += 1;
        // REST never returns seq 20 (permanent hole) and completes drain with has_more: false
        return Promise.resolve({
          data: { events: [], cursor: "cur_hole_18", has_more: false },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const { result, unmount } = renderHook(
      () => ({
        liveRun: useLiveRun(executionId),
        trialEvidence: useLiveTrialEvidence(executionId, runningCallId),
      }),
      { wrapper: createWrapper(queryClient) },
    );

    await waitFor(() => {
      expect(FakeWebSocket.instances).toHaveLength(1);
      expect(result.current.trialEvidence.turns).toHaveLength(2);
    });

    const socket = FakeWebSocket.instances[0];
    act(() => {
      socket.emitOpen();
    });
    await waitFor(() => {
      expect(eventsCalls).toBe(1);
    });

    // Establish seq 19 over WS
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 19,
        event: {
          seq: 19,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:31.000Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            turn: 1,
          },
        },
      });
    });

    // Skip seq 20 permanently and deliver seq 21 (turn 2) and seq 22 (turn 3)
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 21,
        event: {
          seq: 21,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:35.000Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            turn: 2,
            role: "caller",
            text: "Turn after permanent seq hole",
          },
        },
      });
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 22,
        event: {
          seq: 22,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:36.000Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            turn: 3,
            role: "agent",
            text: "Subsequent contiguous turn",
          },
        },
      });
    });

    await waitFor(() => {
      expect(
        result.current.trialEvidence.turns.map((turn) => turn.turn),
      ).toEqual([0, 1, 2, 3]);
    });

    // Wait briefly to confirm catch-up stopped completely (1 initial + 1 gap drain = 2 total)
    await act(async () => {
      for (let tick = 0; tick < 5; tick += 1) {
        await Promise.resolve();
      }
    });
    expect(eventsCalls).toBe(2);
    expect(logger.warn).toHaveBeenCalledWith(
      "Live run event sequence gap persisted after catch-up",
      { expectedSeq: 20, appliedSeq: 21 },
    );

    // Subsequent contiguous WS frame seq 23 applies directly without triggering catch-up
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 23,
        event: {
          seq: 23,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:37.000Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            turn: 4,
            role: "caller",
            text: "Contiguous turn after recovery",
          },
        },
      });
    });

    await waitFor(() => {
      expect(
        result.current.trialEvidence.turns.map((turn) => turn.turn),
      ).toEqual([0, 1, 2, 3, 4]);
    });
    expect(eventsCalls).toBe(2);
    unmount();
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

  it("keeps polling useLiveTrialEvidence while final=true still has pending evaluations and stops once settled", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const executionId = LIVE_VIEW_IDS.testExecutionId;
      const doneCallId = LIVE_VIEW_IDS.callExecutionPassedId;
      let trialEvidenceCalls = 0;

      const finalWithPendingEval = {
        ...LIVE_VIEW_FIXTURES.trialEvidenceFinal,
        final: true,
        evals: [
          {
            id: "eval-async-1",
            name: "Policy adherence",
            kind: "evaluation",
            score: null,
            passed: null,
            reason: null,
            status: LIVE_EVAL_STATUS.PENDING,
            required: true,
          },
        ],
      };
      const finalWithSettledEval = {
        ...finalWithPendingEval,
        evals: [
          {
            id: "eval-async-1",
            name: "Policy adherence",
            kind: "evaluation",
            score: 0.94,
            passed: true,
            reason: "Held policy across all turns.",
            status: LIVE_EVAL_STATUS.SUCCEEDED,
            required: true,
          },
        ],
      };

      axios.get.mockImplementation((url) => {
        if (url === liveTrialEvidencePath(executionId, doneCallId)) {
          trialEvidenceCalls += 1;
          return Promise.resolve({
            data:
              trialEvidenceCalls === 1
                ? finalWithPendingEval
                : finalWithSettledEval,
          });
        }
        return Promise.reject(new Error(`Unexpected GET ${url}`));
      });

      const queryClient = createQueryClient();
      const { result, unmount } = renderHook(
        () =>
          useLiveTrialEvidence(executionId, doneCallId, {
            enabled: true,
            pollFallback: false,
          }),
        { wrapper: createWrapper(queryClient) },
      );

      await waitFor(() => {
        expect(result.current.isFinal).toBe(true);
        expect(result.current.evals[0]?.status).toBe(LIVE_EVAL_STATUS.PENDING);
      });
      expect(trialEvidenceCalls).toBe(1);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS);
      });

      await waitFor(() => {
        expect(result.current.evals[0]?.status).toBe(
          LIVE_EVAL_STATUS.SUCCEEDED,
        );
        expect(result.current.evals[0]?.score).toBe(0.94);
      });
      expect(trialEvidenceCalls).toBe(2);

      // Once all evaluations settle, polling stops cleanly.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS * 3);
      });
      expect(trialEvidenceCalls).toBe(2);
      unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it("recovers via pollFallback when the initial useLiveTrialEvidence fetch fails", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const executionId = LIVE_VIEW_IDS.testExecutionId;
      const runningCallId = LIVE_VIEW_IDS.callExecutionRunningId;
      let trialEvidenceCalls = 0;

      axios.get.mockImplementation((url) => {
        if (url === liveTrialEvidencePath(executionId, runningCallId)) {
          trialEvidenceCalls += 1;
          if (trialEvidenceCalls === 1) {
            return Promise.reject(new Error("503 Service Unavailable"));
          }
          return Promise.resolve({
            data: LIVE_VIEW_FIXTURES.trialEvidenceLive,
          });
        }
        return Promise.reject(new Error(`Unexpected GET ${url}`));
      });

      const queryClient = createQueryClient();
      const { result, unmount } = renderHook(
        () =>
          useLiveTrialEvidence(executionId, runningCallId, {
            enabled: true,
            pollFallback: true,
          }),
        { wrapper: createWrapper(queryClient) },
      );

      await waitFor(() => {
        expect(result.current.error).not.toBeNull();
      });
      expect(result.current.evidence).toBeNull();
      expect(trialEvidenceCalls).toBe(1);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(LIVE_POLL_INTERVAL_MS);
      });

      await waitFor(() => {
        expect(result.current.error).toBeNull();
        expect(result.current.evidence).toEqual(
          LIVE_VIEW_FIXTURES.trialEvidenceLive,
        );
      });
      expect(trialEvidenceCalls).toBe(2);
      unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it("says it is retrying only while it reads again after a failed read", async () => {
    let answer;
    axios.get.mockImplementation(
      () =>
        new Promise((resolve, reject) => {
          answer = { resolve, reject };
        }),
    );
    const { result, unmount } = renderHook(
      () => useLiveTrialEvidence(executionId, runningCallId),
      { wrapper: createWrapper(createQueryClient()) },
    );
    const succeed = () =>
      act(async () =>
        answer.resolve({ data: clone(LIVE_VIEW_FIXTURES.trialEvidenceLive) }),
      );
    const readAgain = async (reads) => {
      act(() => {
        result.current.refetch();
      });
      await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(reads));
    };

    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(1));
    await succeed();
    await waitFor(() => expect(result.current.evidence).not.toBeNull());

    await readAgain(2);
    expect(result.current.isRetrying).toBe(false);

    await act(async () => answer.reject(new Error("503 Service Unavailable")));
    await waitFor(() => expect(result.current.error).not.toBeNull());
    expect(result.current.isRetrying).toBe(false);

    await readAgain(3);
    await waitFor(() => expect(result.current.isRetrying).toBe(true));

    await succeed();
    await waitFor(() => expect(result.current.error).toBeNull());
    expect(result.current.isRetrying).toBe(false);
    unmount();
  });

  it("replaces open trial turns and clears cached listen over WS when scenario_retried restarts turn numbering at 0", async () => {
    const runningSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    const initialEvidence = clone(LIVE_VIEW_FIXTURES.trialEvidenceLive);

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        return Promise.resolve({ data: clone(runningSnapshot) });
      }
      if (url === liveRunEventsPath(executionId)) {
        return Promise.resolve({
          data: { events: [], cursor: runningSnapshot.cursor, has_more: false },
        });
      }
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        return Promise.resolve({ data: clone(initialEvidence) });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const wrapper = createWrapper(queryClient);

    const { result, unmount } = renderHook(
      () => ({
        liveRun: useLiveRun(executionId),
        trialEvidence: useLiveTrialEvidence(executionId, runningCallId),
      }),
      { wrapper },
    );

    await waitFor(() => {
      expect(result.current.liveRun.snapshot).not.toBeNull();
      expect(result.current.trialEvidence.turns).toHaveLength(2);
      expect(FakeWebSocket.instances).toHaveLength(1);
    });
    expect(result.current.trialEvidence.evidence?.listen?.available).toBe(true);

    const socket = FakeWebSocket.instances[0];
    await act(async () => {
      socket.emitOpen();
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(result.current.liveRun.isConnected).toBe(true);
    });

    // Separate WS frame: scenario_retried immediately clears attempt 1 turns and listen state.
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 19,
        event: {
          seq: 19,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_RETRIED,
          at: "2026-12-04T10:15:35Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            scenario_key: "cancel-subscription__t1",
            attempt: 2,
          },
        },
      });
    });

    await waitFor(() => {
      expect(result.current.trialEvidence.turns).toHaveLength(0);
      expect(result.current.trialEvidence.evidence?.listen?.available).toBe(
        false,
      );
      expect(result.current.trialEvidence.evidence?.listen?.url).toBeNull();
    });
    const retriedSnapshotTrial = result.current.liveRun.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    expect(retriedSnapshotTrial?.turn_count).toBe(0);

    // Subsequent WS frames for attempt 2 restart at turn 0 and turn 1.
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 20,
        event: {
          seq: 20,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:37Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            scenario_key: "cancel-subscription__t1",
            turn: 0,
            role: "caller",
            text: "Attempt 2 fresh opener",
          },
        },
      });
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 21,
        event: {
          seq: 21,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:39Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            scenario_key: "cancel-subscription__t1",
            turn: 1,
            role: "agent",
            text: "Attempt 2 fresh reply",
          },
        },
      });
    });

    await waitFor(() => {
      expect(result.current.trialEvidence.turns).toHaveLength(2);
    });
    expect(
      result.current.trialEvidence.turns.map((turn) => [turn.turn, turn.text]),
    ).toEqual([
      [0, "Attempt 2 fresh opener"],
      [1, "Attempt 2 fresh reply"],
    ]);
    const updatedSnapshotTrial = result.current.liveRun.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    // Voice call counts agent turn 1 only (caller turn 0 excluded).
    expect(updatedSnapshotTrial?.turn_count).toBe(1);
    unmount();
  });

  it("keeps activeStreamRef enabled and runs catch-up when switching executionId back to a cached run", async () => {
    const execA = "exec-group-member-a";
    const execB = "exec-group-member-b";
    const snapshotA = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    snapshotA.run.test_execution_id = execA;
    snapshotA.cursor = "cur_a_18";
    const snapshotB = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    snapshotB.run.test_execution_id = execB;
    snapshotB.cursor = "cur_b_18";

    let catchUpCallsForA = 0;
    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(execA)) {
        return Promise.resolve({ data: clone(snapshotA) });
      }
      if (url === liveRunSnapshotPath(execB)) {
        return Promise.resolve({ data: clone(snapshotB) });
      }
      if (url === liveRunEventsPath(execA)) {
        catchUpCallsForA += 1;
        return Promise.resolve({
          data: {
            events:
              catchUpCallsForA >= 2
                ? [
                    {
                      seq: 19,
                      type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
                      at: "2026-12-04T10:15:40Z",
                      scenario_key: "cancel-subscription__t1",
                      payload: {
                        ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
                        turn: 3,
                        text: "Caught up after returning to cached member A",
                      },
                    },
                  ]
                : [],
            cursor: catchUpCallsForA >= 2 ? "cur_a_19" : "cur_a_18",
            has_more: false,
          },
        });
      }
      if (url === liveRunEventsPath(execB)) {
        return Promise.resolve({
          data: { events: [], cursor: "cur_b_18", has_more: false },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const wrapper = createWrapper(queryClient);

    const { result, rerender, unmount } = renderHook(
      ({ activeExecutionId }) => useLiveRun(activeExecutionId),
      { initialProps: { activeExecutionId: execA }, wrapper },
    );

    await waitFor(() => {
      expect(result.current.snapshot?.run.test_execution_id).toBe(execA);
      expect(FakeWebSocket.instances).toHaveLength(1);
    });
    act(() => {
      FakeWebSocket.instances[0].emitOpen();
    });
    await waitFor(() => {
      expect(catchUpCallsForA).toBe(1);
    });

    // Switch to member B.
    rerender({ activeExecutionId: execB });
    await waitFor(() => {
      expect(result.current.snapshot?.run.test_execution_id).toBe(execB);
      expect(FakeWebSocket.instances).toHaveLength(2);
    });
    act(() => {
      FakeWebSocket.instances[1].emitOpen();
    });

    // Switch back to already-cached member A -> cleanup from execB must not leave activeStreamRef false.
    rerender({ activeExecutionId: execA });
    await waitFor(() => {
      expect(result.current.snapshot?.run.test_execution_id).toBe(execA);
      expect(FakeWebSocket.instances).toHaveLength(3);
    });

    act(() => {
      FakeWebSocket.instances[2].emitOpen();
    });

    await waitFor(() => {
      expect(catchUpCallsForA).toBe(2);
      expect(result.current.cursor).toBe("cur_a_19");
    });
    const trialA = result.current.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    expect(trialA?.turn_count).toBe(3);
    unmount();
  });

  it("keeps activeStreamRef enabled and runs catch-up under React StrictMode double mount", async () => {
    const cachedSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    cachedSnapshot.cursor = "cur_strict_18";
    let catchUpCalls = 0;

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        return Promise.resolve({ data: clone(cachedSnapshot) });
      }
      if (url === liveRunEventsPath(executionId)) {
        catchUpCalls += 1;
        return Promise.resolve({
          data: {
            events: [
              {
                seq: 19,
                type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
                at: "2026-12-04T10:15:42Z",
                scenario_key: "cancel-subscription__t1",
                payload: {
                  ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
                  turn: 4,
                  text: "Caught up after StrictMode double effect",
                },
              },
            ],
            cursor: "cur_strict_19",
            has_more: false,
          },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    queryClient.setQueryData(liveRunKey(executionId), clone(cachedSnapshot));

    function StrictWrapper({ children }) {
      return createElement(
        StrictMode,
        null,
        createElement(QueryClientProvider, { client: queryClient }, children),
      );
    }
    StrictWrapper.propTypes = {
      children: PropTypes.node.isRequired,
    };

    const { result, unmount } = renderHook(() => useLiveRun(executionId), {
      wrapper: StrictWrapper,
    });

    await waitFor(() => {
      expect(FakeWebSocket.instances.length).toBeGreaterThanOrEqual(2);
    });

    const activeSocket =
      FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
    act(() => {
      activeSocket.emitOpen();
    });

    await waitFor(() => {
      expect(catchUpCalls).toBeGreaterThanOrEqual(1);
      expect(result.current.cursor).toBe("cur_strict_19");
    });
    const strictTrial = result.current.trials.find(
      (trial) => trial.scenario_key === "cancel-subscription__t1",
    );
    expect(strictTrial?.turn_count).toBe(3);
    unmount();
  });

  it("prevents an in-flight pre-retry trial evidence refetch from restoring old turns or listen after WS scenario_retried", async () => {
    const runningSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    const initialEvidence = clone(LIVE_VIEW_FIXTURES.trialEvidenceLive);
    const stalePreRetryResponse = clone(LIVE_VIEW_FIXTURES.trialEvidenceLive);
    stalePreRetryResponse.listen = {
      available: true,
      mode: "vapi_ws",
      provider: "vapi",
      url: "wss://monitor.vapi.example/calls/attempt1-stale/listen?sig=stale",
      reason: null,
    };

    let trialFetchCount = 0;
    let resolveDeferredPreRetryFetch = null;
    let deferredSignalAborted = false;

    axios.get.mockImplementation((url, config) => {
      if (url === liveRunSnapshotPath(executionId)) {
        return Promise.resolve({ data: clone(runningSnapshot) });
      }
      if (url === liveRunEventsPath(executionId)) {
        return Promise.resolve({
          data: { events: [], cursor: runningSnapshot.cursor, has_more: false },
        });
      }
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        trialFetchCount += 1;
        if (trialFetchCount === 1) {
          return Promise.resolve({ data: clone(initialEvidence) });
        }
        // Second fetch (triggered before scenario_retried) stays in flight and ignores AbortSignal
        // to prove both query cancellation and retry-epoch guards prevent stale overwrites.
        return new Promise((resolve) => {
          config?.signal?.addEventListener?.("abort", () => {
            deferredSignalAborted = true;
          });
          resolveDeferredPreRetryFetch = () =>
            resolve({ data: clone(stalePreRetryResponse) });
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const wrapper = createWrapper(queryClient);

    const { result, unmount } = renderHook(
      () => ({
        liveRun: useLiveRun(executionId),
        trialEvidence: useLiveTrialEvidence(executionId, runningCallId),
      }),
      { wrapper },
    );

    await waitFor(() => {
      expect(result.current.liveRun.snapshot).not.toBeNull();
      expect(result.current.trialEvidence.turns).toHaveLength(2);
      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    const socket = FakeWebSocket.instances[0];
    await act(async () => {
      socket.emitOpen();
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(result.current.liveRun.isConnected).toBe(true);
    });

    // Trigger an in-flight evidence refetch before the retry arrives (e.g. from call_monitor or poll).
    act(() => {
      result.current.trialEvidence.refetch();
    });
    await waitFor(() => {
      expect(trialFetchCount).toBe(2);
      expect(typeof resolveDeferredPreRetryFetch).toBe("function");
    });

    // WS delivers scenario_retried followed by attempt 2 turn 0 while the old HTTP fetch is still in flight.
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 19,
        event: {
          seq: 19,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_RETRIED,
          at: "2026-12-04T10:15:35Z",
          scenario_key: "cancel-subscription__t1",
          payload: { scenario_key: "cancel-subscription__t1", attempt: 2 },
        },
      });
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 20,
        event: {
          seq: 20,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:37Z",
          scenario_key: "cancel-subscription__t1",
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            scenario_key: "cancel-subscription__t1",
            turn: 0,
            role: "caller",
            text: "Attempt 2 fresh opener",
          },
        },
      });
    });

    await waitFor(() => {
      expect(result.current.trialEvidence.turns).toHaveLength(1);
      expect(result.current.trialEvidence.turns[0].text).toBe(
        "Attempt 2 fresh opener",
      );
      expect(result.current.trialEvidence.evidence?.listen?.available).toBe(
        false,
      );
    });
    expect(deferredSignalAborted).toBe(true);

    // Now the stale pre-retry HTTP response finally resolves -> must NOT restore attempt 1 turns or listen.
    await act(async () => {
      resolveDeferredPreRetryFetch();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(
      result.current.trialEvidence.turns.map((turn) => [turn.turn, turn.text]),
    ).toEqual([[0, "Attempt 2 fresh opener"]]);
    expect(result.current.trialEvidence.evidence?.listen?.available).toBe(
      false,
    );
    expect(result.current.trialEvidence.evidence?.listen?.url).toBeNull();
    unmount();
  });

  it("refetches fresh post-retry trial evidence when an initial in-flight fetch is superseded by WS scenario_retried", async () => {
    const runningSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    const staleAttempt1Evidence = clone(LIVE_VIEW_FIXTURES.trialEvidenceLive);
    const freshAttempt2Evidence = {
      ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive),
      turns: [
        {
          ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[0]),
          text: "Post-retry authoritative opener",
        },
      ],
      listen: {
        available: false,
        mode: null,
        provider: null,
        url: null,
        livekit_url: null,
        livekit_token: null,
        expires_at: null,
        reason: LIVE_LISTEN_UNAVAILABLE_REASON.NOT_CONNECTED,
      },
    };

    let trialFetchCount = 0;
    let resolveInitialPreRetryFetch = null;

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        return Promise.resolve({ data: clone(runningSnapshot) });
      }
      if (url === liveRunEventsPath(executionId)) {
        return Promise.resolve({
          data: { events: [], cursor: runningSnapshot.cursor, has_more: false },
        });
      }
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        trialFetchCount += 1;
        if (trialFetchCount === 1) {
          return new Promise((resolve) => {
            resolveInitialPreRetryFetch = () =>
              resolve({ data: clone(staleAttempt1Evidence) });
          });
        }
        return Promise.resolve({ data: clone(freshAttempt2Evidence) });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const wrapper = createWrapper(queryClient);

    const { result, unmount } = renderHook(
      () => ({
        liveRun: useLiveRun(executionId),
        trialEvidence: useLiveTrialEvidence(executionId, runningCallId),
      }),
      { wrapper },
    );

    await waitFor(() => {
      expect(result.current.liveRun.snapshot).not.toBeNull();
      expect(FakeWebSocket.instances).toHaveLength(1);
      expect(typeof resolveInitialPreRetryFetch).toBe("function");
    });

    const socket = FakeWebSocket.instances[0];
    await act(async () => {
      socket.emitOpen();
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(result.current.liveRun.isConnected).toBe(true);
    });

    // WS scenario_retried arrives before the initial trial evidence HTTP response returns.
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 19,
        event: {
          seq: 19,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_RETRIED,
          at: "2026-12-04T10:15:35Z",
          scenario_key: "cancel-subscription__t1",
          payload: { scenario_key: "cancel-subscription__t1", attempt: 2 },
        },
      });
    });

    await act(async () => {
      resolveInitialPreRetryFetch();
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(trialFetchCount).toBeGreaterThanOrEqual(2);
      expect(result.current.trialEvidence.turns).toHaveLength(1);
      expect(result.current.trialEvidence.turns[0].text).toBe(
        "Post-retry authoritative opener",
      );
      expect(result.current.trialEvidence.evidence?.listen?.available).toBe(
        false,
      );
    });
    unmount();
  });

  it("replaces stale attempt-1 turns in REST polling fallback mode ([a1-0..a1-3] + REST [a2-0] => [a2-0])", async () => {
    const attempt1Turns = [0, 1, 2, 3].map((turnIndex) => ({
      ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[0]),
      scenario_key: "cancel-subscription__t1",
      turn: turnIndex,
      role: turnIndex % 2 === 0 ? "caller" : "agent",
      text: `a1-${turnIndex}`,
    }));
    const attempt2Turn0 = {
      ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[0]),
      scenario_key: "cancel-subscription__t1",
      turn: 0,
      role: "caller",
      text: "a2-0",
    };

    let fetchCount = 0;
    axios.get.mockImplementation((url) => {
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        fetchCount += 1;
        return Promise.resolve({
          data: {
            ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive),
            final: false,
            turns: fetchCount === 1 ? attempt1Turns : [attempt2Turn0],
          },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const wrapper = createWrapper(queryClient);

    const { result, unmount } = renderHook(
      () =>
        useLiveTrialEvidence(executionId, runningCallId, {
          pollFallback: true,
        }),
      { wrapper },
    );

    await waitFor(() => {
      expect(result.current.turns.map((turn) => turn.text)).toEqual([
        "a1-0",
        "a1-1",
        "a1-2",
        "a1-3",
      ]);
    });

    await act(async () => {
      await result.current.refetch();
    });

    await waitFor(() => {
      expect(result.current.turns.map((turn) => turn.text)).toEqual(["a2-0"]);
    });
    unmount();
  });

  it("replaces stale cached turns when snapshot turn_count drops or started_at changes, while still merging live WS turns during normal streaming", async () => {
    const attempt1Turns = [0, 1, 2, 3].map((turnIndex) => ({
      ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[0]),
      scenario_key: "cancel-subscription__t1",
      turn: turnIndex,
      role: turnIndex % 2 === 0 ? "caller" : "agent",
      text: `a1-${turnIndex}`,
    }));
    const attempt2Turn0 = {
      ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[0]),
      scenario_key: "cancel-subscription__t1",
      turn: 0,
      role: "caller",
      text: "a2-0",
    };

    let fetchCount = 0;
    axios.get.mockImplementation((url) => {
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        fetchCount += 1;
        if (fetchCount === 1) {
          return Promise.resolve({
            data: {
              ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive),
              final: false,
              turns: attempt1Turns,
            },
          });
        }
        if (fetchCount === 2) {
          return Promise.resolve({
            data: {
              ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive),
              final: false,
              turns: attempt1Turns.slice(0, 2),
            },
          });
        }
        return Promise.resolve({
          data: {
            ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive),
            final: false,
            turns: [attempt2Turn0],
          },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const initialSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    initialSnapshot.trials = initialSnapshot.trials.map((trial) =>
      trial.call_execution_id === runningCallId
        ? { ...trial, turn_count: 4, started_at: "2026-12-04T10:15:00Z" }
        : trial,
    );
    queryClient.setQueryData(liveRunKey(executionId), initialSnapshot);

    const wrapper = createWrapper(queryClient);
    const { result, unmount } = renderHook(
      () =>
        useLiveTrialEvidence(executionId, runningCallId, {
          pollFallback: false,
        }),
      { wrapper },
    );

    await waitFor(() => {
      expect(result.current.turns.map((turn) => turn.text)).toEqual([
        "a1-0",
        "a1-1",
        "a1-2",
        "a1-3",
      ]);
    });

    await act(async () => {
      await result.current.refetch();
    });
    await waitFor(() => {
      expect(result.current.turns.map((turn) => turn.text)).toEqual([
        "a1-0",
        "a1-1",
        "a1-2",
        "a1-3",
      ]);
    });

    const retriedSnapshot = clone(initialSnapshot);
    retriedSnapshot.trials = retriedSnapshot.trials.map((trial) =>
      trial.call_execution_id === runningCallId
        ? { ...trial, turn_count: 1, started_at: "2026-12-04T10:16:00Z" }
        : trial,
    );
    queryClient.setQueryData(liveRunKey(executionId), retriedSnapshot);

    await act(async () => {
      await result.current.refetch();
    });
    await waitFor(() => {
      expect(result.current.turns.map((turn) => turn.text)).toEqual(["a2-0"]);
    });
    unmount();
  });

  it("skips queued requestCatchUp follow-ups when switching executionId across group members", async () => {
    const executionIdA = executionId;
    const executionIdB = "88888888-8888-4888-8888-888888888888";
    const snapshotA = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    snapshotA.run.test_execution_id = executionIdA;
    snapshotA.cursor = "cur_a_10";
    const snapshotB = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    snapshotB.run.test_execution_id = executionIdB;
    snapshotB.cursor = "cur_b_1";
    snapshotB.trials = snapshotB.trials.map((trial, index) => ({
      ...trial,
      call_execution_id: `call-b-${index}`,
      turn_count: 0,
    }));

    let resolveEventsA = null;
    let eventsACallCount = 0;
    let eventsBCallCount = 0;

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionIdA)) {
        return Promise.resolve({ data: clone(snapshotA) });
      }
      if (url === liveRunSnapshotPath(executionIdB)) {
        return Promise.resolve({ data: clone(snapshotB) });
      }
      if (url === liveRunEventsPath(executionIdA)) {
        eventsACallCount += 1;
        if (eventsACallCount === 1) {
          return new Promise((resolve) => {
            resolveEventsA = () =>
              resolve({
                data: { events: [], cursor: "cur_a_10", has_more: false },
              });
          });
        }
        return Promise.resolve({
          data: { events: [], cursor: "cur_a_11", has_more: false },
        });
      }
      if (url === liveRunEventsPath(executionIdB)) {
        eventsBCallCount += 1;
        return Promise.resolve({
          data: { events: [], cursor: "cur_b_1", has_more: false },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const wrapper = createWrapper(queryClient);

    const { result, rerender, unmount } = renderHook(
      ({ activeExecutionId }) => useLiveRun(activeExecutionId),
      {
        wrapper,
        initialProps: { activeExecutionId: executionIdA },
      },
    );

    await waitFor(() => {
      expect(result.current.snapshot?.run.test_execution_id).toBe(executionIdA);
      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    const socketA = FakeWebSocket.instances[0];
    act(() => {
      socketA.emitOpen();
    });
    await waitFor(() => {
      expect(eventsACallCount).toBe(1);
      expect(typeof resolveEventsA).toBe("function");
    });

    act(() => {
      socketA.emitMessage({
        type: LIVE_WS_FRAME_TYPE.RESYNC_REQUIRED,
        cursor: "cur_a_10",
      });
    });

    rerender({ activeExecutionId: executionIdB });

    await waitFor(() => {
      expect(result.current.snapshot?.run.test_execution_id).toBe(executionIdB);
      expect(FakeWebSocket.instances).toHaveLength(2);
    });

    const socketB = FakeWebSocket.instances[1];
    await act(async () => {
      socketB.emitOpen();
      resolveEventsA();
      await Promise.resolve();
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(eventsBCallCount).toBe(1);
    });

    expect(eventsACallCount).toBe(1);

    const runningTrialB = snapshotB.trials.find(
      (trial) => trial.state === LIVE_TRIAL_STATE.RUNNING,
    );
    act(() => {
      socketB.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 2,
        event: {
          seq: 2,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:20:01Z",
          scenario_key: runningTrialB.scenario_key,
          payload: {
            ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
            scenario_key: runningTrialB.scenario_key,
            turn: 0,
            role: "agent",
            text: "Run B turn 0",
          },
        },
      });
    });

    await waitFor(() => {
      const updatedTrialB = result.current.trials.find(
        (trial) => trial.call_execution_id === runningTrialB.call_execution_id,
      );
      expect(updatedTrialB?.turn_count).toBe(1);
    });
    expect(eventsACallCount).toBe(1);
    unmount();
  });

  it("does not overcount or wipe cached turns on REST snapshot refocus when a scenario_turn gap occurs", async () => {
    const chatSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    chatSnapshot.run.agent.type_stage = LIVE_AGENT_STAGE_TYPE.CHAT;
    chatSnapshot.cursor = "cur_gap_10";
    chatSnapshot.trials = chatSnapshot.trials.map((trial) =>
      trial.call_execution_id === runningCallId
        ? { ...trial, turn_count: 0, started_at: "2026-12-04T10:15:00Z" }
        : trial,
    );

    const refocusedSnapshot = clone(chatSnapshot);
    refocusedSnapshot.cursor = "cur_gap_12";
    refocusedSnapshot.trials = refocusedSnapshot.trials.map((trial) =>
      trial.call_execution_id === runningCallId
        ? { ...trial, turn_count: 2, started_at: "2026-12-04T10:15:00Z" }
        : trial,
    );

    const turn0 = {
      ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[0]),
      scenario_key: "cancel-subscription__t1",
      turn: 0,
      role: LIVE_TURN_ROLE.CALLER,
      text: "Gap turn 0",
    };
    const turn2 = {
      ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[1]),
      scenario_key: "cancel-subscription__t1",
      turn: 2,
      role: LIVE_TURN_ROLE.AGENT,
      text: "Gap turn 2",
    };

    let snapshotFetchCount = 0;
    let trialFetchCount = 0;
    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotFetchCount += 1;
        return Promise.resolve({
          data: clone(snapshotFetchCount === 1 ? chatSnapshot : refocusedSnapshot),
        });
      }
      if (url === liveRunEventsPath(executionId)) {
        return Promise.resolve({
          data: { events: [], cursor: chatSnapshot.cursor, has_more: false },
        });
      }
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        trialFetchCount += 1;
        return Promise.resolve({
          data: {
            ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive),
            final: false,
            turns: [],
          },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const wrapper = createWrapper(queryClient);

    const { result, unmount } = renderHook(
      () => ({
        liveRun: useLiveRun(executionId),
        trialEvidence: useLiveTrialEvidence(executionId, runningCallId),
      }),
      { wrapper },
    );

    await waitFor(() => {
      expect(result.current.liveRun.snapshot).not.toBeNull();
      expect(result.current.trialEvidence.evidence).not.toBeNull();
      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    const socket = FakeWebSocket.instances[0];
    await act(async () => {
      socket.emitOpen();
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(result.current.liveRun.isConnected).toBe(true);
    });

    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 11,
        event: {
          seq: 11,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:31Z",
          scenario_key: "cancel-subscription__t1",
          payload: turn0,
        },
      });
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 12,
        event: {
          seq: 12,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:33Z",
          scenario_key: "cancel-subscription__t1",
          payload: turn2,
        },
      });
    });

    await waitFor(() => {
      expect(result.current.trialEvidence.turns.map((turn) => turn.turn)).toEqual([
        0, 2,
      ]);
    });
    const beforeRefocusTrial = result.current.liveRun.trials.find(
      (trial) => trial.call_execution_id === runningCallId,
    );
    expect(beforeRefocusTrial?.turn_count).toBe(2);

    const trialFetchesBeforeRefocus = trialFetchCount;
    await act(async () => {
      await result.current.liveRun.refetch();
    });

    const afterRefocusTrial = result.current.liveRun.trials.find(
      (trial) => trial.call_execution_id === runningCallId,
    );
    expect(afterRefocusTrial?.turn_count).toBe(2);
    expect(result.current.trialEvidence.turns.map((turn) => turn.text)).toEqual([
      "Gap turn 0",
      "Gap turn 2",
    ]);
    expect(trialFetchCount).toBe(trialFetchesBeforeRefocus);
    unmount();
  });

  it("invalidates trial evidence on started_at change during REST snapshot reconcile without wiping cached turns or discarding the refetch", async () => {
    const attempt1Snapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    attempt1Snapshot.cursor = "cur_retry_10";
    attempt1Snapshot.trials = attempt1Snapshot.trials.map((trial) =>
      trial.call_execution_id === runningCallId
        ? { ...trial, turn_count: 1, started_at: "2026-12-04T10:15:00Z" }
        : trial,
    );

    const attempt2Snapshot = clone(attempt1Snapshot);
    attempt2Snapshot.cursor = "cur_retry_20";
    attempt2Snapshot.trials = attempt2Snapshot.trials.map((trial) =>
      trial.call_execution_id === runningCallId
        ? { ...trial, turn_count: 1, started_at: "2026-12-04T10:16:30Z" }
        : trial,
    );

    const attempt1Turns = [
      {
        ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[0]),
        scenario_key: "cancel-subscription__t1",
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        text: "Attempt 1 caller",
      },
      {
        ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[1]),
        scenario_key: "cancel-subscription__t1",
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        text: "Attempt 1 agent",
      },
    ];
    const attempt2Turns = [
      {
        ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[0]),
        scenario_key: "cancel-subscription__t1",
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        text: "Attempt 2 fresh caller",
      },
    ];

    let snapshotFetchCount = 0;
    let trialFetchCount = 0;
    let resolveAttempt2Evidence = null;
    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotFetchCount += 1;
        return Promise.resolve({
          data: clone(snapshotFetchCount === 1 ? attempt1Snapshot : attempt2Snapshot),
        });
      }
      if (url === liveRunEventsPath(executionId)) {
        return Promise.resolve({
          data: { events: [], cursor: attempt1Snapshot.cursor, has_more: false },
        });
      }
      if (url === liveTrialEvidencePath(executionId, runningCallId)) {
        trialFetchCount += 1;
        if (trialFetchCount === 1) {
          return Promise.resolve({
            data: {
              ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive),
              final: false,
              turns: attempt1Turns,
            },
          });
        }
        return new Promise((resolve) => {
          resolveAttempt2Evidence = () =>
            resolve({
              data: {
                ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive),
                final: false,
                turns: attempt2Turns,
              },
            });
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const wrapper = createWrapper(queryClient);

    const { result, unmount } = renderHook(
      () => ({
        liveRun: useLiveRun(executionId),
        trialEvidence: useLiveTrialEvidence(executionId, runningCallId),
      }),
      { wrapper },
    );

    await waitFor(() => {
      expect(result.current.trialEvidence.turns.map((turn) => turn.text)).toEqual([
        "Attempt 1 caller",
        "Attempt 1 agent",
      ]);
    });

    await act(async () => {
      await result.current.liveRun.refetch();
    });

    // While the invalidated attempt-2 evidence refetch is in flight, cached turns
    // MUST NOT have been wiped to [].
    await waitFor(() => {
      expect(trialFetchCount).toBe(2);
    });
    expect(result.current.trialEvidence.turns.map((turn) => turn.text)).toEqual([
      "Attempt 1 caller",
      "Attempt 1 agent",
    ]);

    // When the invalidated refetch resolves, it MUST NOT be discarded by the retry
    // epoch bump and MUST replace attempt-1 turns cleanly.
    await act(async () => {
      resolveAttempt2Evidence();
    });
    await waitFor(() => {
      expect(result.current.trialEvidence.turns.map((turn) => turn.text)).toEqual([
        "Attempt 2 fresh caller",
      ]);
    });
    unmount();
  });

  it("drains contiguous WS frames buffered during a failed resync catch-up so subsequent grading frames apply without HTTP", async () => {
    const initialSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    initialSnapshot.cursor = "8";
    const targetTrialKey = "address-change__t1";
    const initialTarget = initialSnapshot.trials.find(
      (trial) => trial.scenario_key === targetTrialKey,
    );
    expect(initialTarget.state).toBe(LIVE_TRIAL_STATE.QUEUED);

    let snapshotCalls = 0;
    let eventsCalls = 0;
    let rejectResyncSnapshot = null;
    let rejectResyncEvents = null;

    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        snapshotCalls += 1;
        if (snapshotCalls === 1) {
          return Promise.resolve({ data: initialSnapshot });
        }
        return new Promise((_, reject) => {
          rejectResyncSnapshot = () =>
            reject(Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" }));
        });
      }
      if (url === liveRunEventsPath(executionId)) {
        eventsCalls += 1;
        if (eventsCalls === 1) {
          return Promise.resolve({
            data: {
              events: [
                {
                  seq: 9,
                  type: LIVE_VIEW_EVENT_TYPE.HEARTBEAT,
                  at: "2026-12-04T10:15:30.000Z",
                  scenario_key: null,
                  payload: {},
                },
              ],
              cursor: "9",
              has_more: false,
            },
          });
        }
        return new Promise((_, reject) => {
          rejectResyncEvents = () =>
            reject(Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" }));
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const { result, unmount } = renderHook(() => useLiveRun(executionId), {
      wrapper: createWrapper(queryClient),
    });

    await waitFor(() => {
      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    const socket = FakeWebSocket.instances[0];
    act(() => {
      socket.emitOpen();
    });
    await waitFor(() => {
      expect(eventsCalls).toBe(1);
    });

    // Advance lastSeq cleanly to 10 via WS before resync arrives.
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 10,
        event: {
          seq: 10,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_GRADING,
          at: "2026-12-04T10:15:32.000Z",
          scenario_key: "cancel-subscription__t1",
          payload: { scenario_key: "cancel-subscription__t1" },
        },
      });
    });

    // Trial 0 receipt triggers a resync frame; HTTP is blocked while WS remains healthy.
    act(() => {
      socket.emitMessage({ type: LIVE_WS_FRAME_TYPE.RESYNC });
    });
    await waitFor(() => {
      expect(snapshotCalls).toBe(2);
    });

    // Contiguous seq=11 arrives on WS while the resync catch-up is in flight.
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 11,
        event: {
          seq: 11,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_STARTED,
          at: "2026-12-04T10:15:33.000Z",
          scenario_key: targetTrialKey,
          payload: {
            scenario_key: targetTrialKey,
            world_index: 1,
            scenario_attempt: 1,
          },
        },
      });
    });

    // Fail the blocked /live/ and /live/events/ catch-up requests.
    await act(async () => {
      rejectResyncSnapshot();
    });
    await waitFor(() => {
      expect(eventsCalls).toBe(2);
    });
    await act(async () => {
      rejectResyncEvents();
    });

    // Contiguous seq=11 must be drained immediately so target trial moves to running.
    await waitFor(() => {
      const target = result.current.trials.find(
        (trial) => trial.scenario_key === targetTrialKey,
      );
      expect(target.state).toBe(LIVE_TRIAL_STATE.RUNNING);
    });

    const eventsCallsAfterResyncFail = eventsCalls;

    // Subsequent contiguous frames (turn + grading) must apply purely from WS with zero HTTP catch-up.
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 12,
        event: {
          seq: 12,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
          at: "2026-12-04T10:15:34.000Z",
          scenario_key: targetTrialKey,
          payload: {
            scenario_key: targetTrialKey,
            turn: 0,
            role: "agent",
            text: "How can I help?",
          },
        },
      });
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 13,
        event: {
          seq: 13,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_GRADING,
          at: "2026-12-04T10:15:35.000Z",
          scenario_key: targetTrialKey,
          payload: { scenario_key: targetTrialKey },
        },
      });
    });

    await waitFor(() => {
      const target = result.current.trials.find(
        (trial) => trial.scenario_key === targetTrialKey,
      );
      expect(target.state).toBe(LIVE_TRIAL_STATE.GRADING);
    });
    expect(eventsCalls).toBe(eventsCallsAfterResyncFail);
    assertCountInvariants(result.current.snapshot);
    unmount();
  });

  it("keeps true sequence gaps buffered when catch-up fails instead of applying out of order", async () => {
    const initialSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
    initialSnapshot.cursor = "8";
    const targetTrialKey = "address-change__t1";

    let eventsCalls = 0;
    axios.get.mockImplementation((url) => {
      if (url === liveRunSnapshotPath(executionId)) {
        return Promise.resolve({ data: initialSnapshot });
      }
      if (url === liveRunEventsPath(executionId)) {
        eventsCalls += 1;
        if (eventsCalls === 1) {
          return Promise.resolve({
            data: {
              events: [
                {
                  seq: 9,
                  type: LIVE_VIEW_EVENT_TYPE.HEARTBEAT,
                  at: "2026-12-04T10:15:30.000Z",
                  scenario_key: null,
                  payload: {},
                },
              ],
              cursor: "9",
              has_more: false,
            },
          });
        }
        return Promise.reject(
          Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" }),
        );
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    const queryClient = createQueryClient();
    const { result, unmount } = renderHook(() => useLiveRun(executionId), {
      wrapper: createWrapper(queryClient),
    });

    await waitFor(() => {
      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    const socket = FakeWebSocket.instances[0];
    act(() => {
      socket.emitOpen();
    });
    await waitFor(() => {
      expect(eventsCalls).toBe(1);
    });

    // Deliver seq=11 with seq=10 missing; catch-up fails, so seq=11 must stay buffered.
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 11,
        event: {
          seq: 11,
          type: LIVE_VIEW_EVENT_TYPE.SCENARIO_GRADING,
          at: "2026-12-04T10:15:35.000Z",
          scenario_key: targetTrialKey,
          payload: { scenario_key: targetTrialKey },
        },
      });
    });

    await waitFor(() => {
      expect(eventsCalls).toBe(2);
    });
    const target = result.current.trials.find(
      (trial) => trial.scenario_key === targetTrialKey,
    );
    expect(target.state).toBe(LIVE_TRIAL_STATE.QUEUED);
    unmount();
  });
});
