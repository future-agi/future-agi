import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import { createElement } from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";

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
  LIVE_VIEW_EVENT_TYPE,
  LIVE_WS_FRAME_TYPE,
  liveRunEventsPath,
  liveRunSnapshotPath,
  liveTrialEvidenceKey,
  liveTrialEvidencePath,
  useLiveRun,
  useLiveTrialEvidence,
} = await import("./liveRun");

const clone = (value) => JSON.parse(JSON.stringify(value));

const executionId = LIVE_VIEW_IDS.testExecutionId;
const callExecutionId = LIVE_VIEW_IDS.callExecutionRunningId;
const scenarioKey = "cancel-subscription__t1";
const trialKey = liveTrialEvidenceKey(executionId, callExecutionId);
const [callerTurn, agentTurn] = LIVE_VIEW_FIXTURES.trialEvidenceLive.turns;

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
    this.onmessage?.({ data: JSON.stringify(frame) });
  }
}

function evidenceWithTurns(turns) {
  return { ...clone(LIVE_VIEW_FIXTURES.trialEvidenceLive), turns };
}

function snapshotForAttempt({ startedAt, turnCount }) {
  const snapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);
  snapshot.trials = snapshot.trials.map((trial) =>
    trial.call_execution_id === callExecutionId
      ? { ...trial, started_at: startedAt, turn_count: turnCount }
      : trial,
  );
  return snapshot;
}

/**
 * Serves the snapshots in order and holds every trial evidence request open.
 * A held request can still be answered after its signal aborts, like a response
 * that settled just as the query was cancelled.
 */
function mockLiveRunApi(snapshots) {
  const evidenceRequests = [];
  let snapshotRequestCount = 0;

  axios.get.mockImplementation((url, config) => {
    if (url === liveRunSnapshotPath(executionId)) {
      const index = Math.min(snapshotRequestCount, snapshots.length - 1);
      snapshotRequestCount += 1;
      return Promise.resolve({ data: clone(snapshots[index]) });
    }
    if (url === liveRunEventsPath(executionId)) {
      return Promise.resolve({
        data: { events: [], cursor: snapshots[0].cursor, has_more: false },
      });
    }
    if (url === liveTrialEvidencePath(executionId, callExecutionId)) {
      return new Promise((resolve) => {
        evidenceRequests.push({
          signal: config.signal,
          abortedAtStart: config.signal.aborted,
          resolve: (evidence) => resolve({ data: clone(evidence) }),
        });
      });
    }
    return Promise.reject(new Error(`Unexpected GET ${url}`));
  });

  return evidenceRequests;
}

async function answer(request, evidence) {
  await act(async () => {
    request.resolve(evidence);
    // Let the whole queryFn continuation run, not only its first microtask.
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
  });
}

function renderLiveTrial() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        gcTime: 1000 * 60 * 5,
      },
    },
  });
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

  const view = renderHook(
    () => ({
      liveRun: useLiveRun(executionId),
      trialEvidence: useLiveTrialEvidence(executionId, callExecutionId),
    }),
    { wrapper: QueryWrapper },
  );
  return { ...view, queryClient };
}

async function connectSocket(result) {
  await waitFor(() => {
    expect(result.current.liveRun.snapshot).not.toBeNull();
    expect(FakeWebSocket.instances).toHaveLength(1);
  });
  const [socket] = FakeWebSocket.instances;
  await act(async () => {
    socket.emitOpen();
    await Promise.resolve();
  });
  await waitFor(() => {
    expect(result.current.liveRun.isConnected).toBe(true);
  });
  return socket;
}

function emitScenarioRetried(socket) {
  act(() => {
    socket.emitMessage({
      type: LIVE_WS_FRAME_TYPE.EVENT,
      seq: 19,
      event: {
        seq: 19,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_RETRIED,
        at: "2026-12-04T10:15:35Z",
        scenario_key: scenarioKey,
        payload: { scenario_key: scenarioKey, attempt: 2 },
      },
    });
  });
}

const turnTexts = (result) =>
  result.current.trialEvidence.turns.map((turn) => turn.text);

describe("useLiveTrialEvidence request signals across a scenario retry", () => {
  const originalWebSocket = globalThis.WebSocket;
  const attempt1Evidence = evidenceWithTurns([
    { ...callerTurn, text: "Attempt 1 opener" },
    { ...agentTurn, text: "Attempt 1 reply" },
  ]);
  const attempt2Evidence = evidenceWithTurns([
    { ...callerTurn, text: "Attempt 2 opener" },
  ]);

  beforeEach(() => {
    FakeWebSocket.instances = [];
    // Sockets open only once the tab knows its account (open-authenticated-socket).
    sessionStorage.setItem(SS_KEY_USER_ID, "user-live-run-test");
    globalThis.WebSocket = FakeWebSocket;
    localStorage.clear();
    vi.clearAllMocks();
  });

  afterEach(() => {
    globalThis.WebSocket = originalWebSocket;
    localStorage.clear();
  });

  it("loads the new attempt with a live signal when the cancelled request still settles", async () => {
    const requests = mockLiveRunApi([LIVE_VIEW_FIXTURES.snapshotRunning]);
    const { result, unmount } = renderLiveTrial();
    const socket = await connectSocket(result);
    expect(requests).toHaveLength(1);

    emitScenarioRetried(socket);
    await waitFor(() => {
      expect(requests).toHaveLength(2);
    });
    expect(requests[0].signal.aborted).toBe(true);
    expect(requests[1].signal.aborted).toBe(false);

    // The cancelled request settles while the new attempt is still loading.
    await answer(requests[0], attempt1Evidence);
    expect(requests).toHaveLength(2);
    expect(result.current.trialEvidence.evidence).toBeNull();

    await answer(requests[1], attempt2Evidence);
    await waitFor(() => {
      expect(turnTexts(result)).toEqual(["Attempt 2 opener"]);
    });
    expect(requests.map((request) => request.abortedAtStart)).toEqual([
      false,
      false,
    ]);
    unmount();
  });

  it("keeps the new attempt when an older response settles after it", async () => {
    const requests = mockLiveRunApi([LIVE_VIEW_FIXTURES.snapshotRunning]);
    const { result, unmount } = renderLiveTrial();
    const socket = await connectSocket(result);

    emitScenarioRetried(socket);
    await waitFor(() => {
      expect(requests).toHaveLength(2);
    });
    await answer(requests[1], attempt2Evidence);
    await waitFor(() => {
      expect(turnTexts(result)).toEqual(["Attempt 2 opener"]);
    });

    await answer(requests[0], attempt1Evidence);
    expect(turnTexts(result)).toEqual(["Attempt 2 opener"]);
    expect(requests).toHaveLength(2);
    unmount();
  });

  it("does not merge older turns into the new attempt after a cancelled refresh settles", async () => {
    const requests = mockLiveRunApi([
      snapshotForAttempt({ startedAt: "2026-12-04T10:14:25Z", turnCount: 1 }),
      snapshotForAttempt({ startedAt: "2026-12-04T10:16:30Z", turnCount: 1 }),
    ]);
    const { result, unmount } = renderLiveTrial();
    const socket = await connectSocket(result);

    // Both attempts open with the same scripted turns, so only the attempt
    // tracking can tell that the third turn belongs to the older one.
    await answer(
      requests[0],
      evidenceWithTurns([
        callerTurn,
        agentTurn,
        { ...callerTurn, turn: 2, text: "Attempt 1 follow-up" },
      ]),
    );
    await waitFor(() => {
      expect(result.current.trialEvidence.turns).toHaveLength(3);
    });

    // The resync finds a new started_at and refreshes the trial twice: once for
    // the new attempt, then again with every other open trial.
    act(() => {
      socket.emitMessage({ type: LIVE_WS_FRAME_TYPE.RESYNC });
    });
    await waitFor(() => {
      expect(requests).toHaveLength(3);
    });
    expect(requests[1].signal.aborted).toBe(true);
    expect(requests[2].signal.aborted).toBe(false);

    const newAttempt = evidenceWithTurns([callerTurn, agentTurn]);
    await answer(requests[1], newAttempt);
    await answer(requests[2], newAttempt);
    await waitFor(() => {
      expect(turnTexts(result)).toEqual([callerTurn.text, agentTurn.text]);
    });
    expect(requests).toHaveLength(3);
    unmount();
  });

  it("aborts the new attempt's request on unmount without another request or cache write", async () => {
    const requests = mockLiveRunApi([LIVE_VIEW_FIXTURES.snapshotRunning]);
    const { result, unmount, queryClient } = renderLiveTrial();
    const socket = await connectSocket(result);

    emitScenarioRetried(socket);
    await waitFor(() => {
      expect(requests).toHaveLength(2);
    });
    expect(requests[1].signal.aborted).toBe(false);

    unmount();
    expect(requests[1].signal.aborted).toBe(true);

    await answer(requests[0], attempt1Evidence);
    await answer(requests[1], attempt2Evidence);
    expect(requests).toHaveLength(2);
    expect(queryClient.getQueryData(trialKey)).toBeUndefined();
    expect(queryClient.getQueryState(trialKey)).toMatchObject({
      status: "pending",
      fetchStatus: "idle",
      error: null,
    });
  });
});
