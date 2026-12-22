import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import { act, renderHook } from "@testing-library/react";
import {
  LIVE_SOCKET_STATUS,
  LIVE_WS_FRAME_TYPE,
} from "src/api/simulate-environments/liveRun.constants";

const authState = vi.hoisted(() => ({
  authenticated: true,
  user: { accessToken: "jwt-token-123" },
}));

const socketAuthMocks = vi.hoisted(() => ({
  currentToken: null,
  refreshRejectedSocketToken: vi.fn(),
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => authState,
}));

vi.mock("src/components/websocket/socket-auth", () => ({
  MAX_AUTH_FAILURES: 3,
  getCurrentAccessToken: (fallback) => socketAuthMocks.currentToken || fallback,
  refreshRejectedSocketToken: (...args) =>
    socketAuthMocks.refreshRejectedSocketToken(...args),
}));

vi.mock("src/utils/logger", () => ({
  default: {
    debug: vi.fn(),
    info: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
  },
}));

const logger = (await import("src/utils/logger")).default;
const { buildLiveRunSocketPath, buildLiveRunSocketUrl, useLiveRunSocket } =
  await import("../useLiveRunSocket");

class FakeWebSocket {
  static CONNECTING = 0;

  static OPEN = 1;

  static CLOSING = 2;

  static CLOSED = 3;

  static instances = [];

  constructor(url, protocols) {
    this.url = url;
    this.protocols = protocols;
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

  emitMessage(data) {
    this.onmessage?.({
      data: typeof data === "string" ? data : JSON.stringify(data),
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

describe("buildLiveRunSocketPath and buildLiveRunSocketUrl", () => {
  it("builds uncredentialed ws and wss URLs without embedding tokens in query strings", () => {
    expect(buildLiveRunSocketPath("exec/1")).toBe(
      "/ws/simulate/runs/exec%2F1/",
    );
    expect(buildLiveRunSocketUrl("exec-1", "https://api.futureagi.com/")).toBe(
      "wss://api.futureagi.com/ws/simulate/runs/exec-1/",
    );

    expect(buildLiveRunSocketUrl("exec-2", "http://localhost:8000")).toBe(
      "ws://localhost:8000/ws/simulate/runs/exec-2/",
    );
  });

  it("returns null when required parameters are missing", () => {
    expect(buildLiveRunSocketPath("")).toBeNull();
    expect(buildLiveRunSocketUrl("", "http://localhost:8000")).toBeNull();
    expect(buildLiveRunSocketUrl("exec-1", "")).toBeNull();
  });
});

describe("useLiveRunSocket", () => {
  const originalWebSocket = globalThis.WebSocket;

  beforeEach(() => {
    vi.useFakeTimers();
    FakeWebSocket.instances = [];
    // Sockets open only once the tab knows its account (open-authenticated-socket).
    sessionStorage.setItem(SS_KEY_USER_ID, "user-live-run-test");
    globalThis.WebSocket = FakeWebSocket;
    localStorage.clear();
    authState.authenticated = true;
    authState.user = { accessToken: "jwt-token-123" };
    socketAuthMocks.currentToken = null;
    socketAuthMocks.refreshRejectedSocketToken.mockReset();
    socketAuthMocks.refreshRejectedSocketToken.mockResolvedValue(false);
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
    globalThis.WebSocket = originalWebSocket;
    localStorage.clear();
  });

  it("authenticates via fi.auth.v1 subprotocol without query token, dispatches frames, and ignores malformed JSON", () => {
    socketAuthMocks.currentToken = "tok+en/(1)=";
    const onEvent = vi.fn();
    const onResync = vi.fn();
    const onOpen = vi.fn();

    const { result, unmount } = renderHook(() =>
      useLiveRunSocket("exec-1", { onEvent, onResync, onOpen }),
    );

    expect(FakeWebSocket.instances).toHaveLength(1);
    const socket = FakeWebSocket.instances[0];
    expect(socket.url).toMatch(/\/ws\/simulate\/runs\/exec-1\/$/);
    expect(socket.url).not.toContain("token=");
    expect(socket.protocols).toEqual([
      "fi.auth.v1",
      "bearer.tok%2Ben%2F%281%29%3D",
    ]);
    expect(result.current.status).toBe(LIVE_SOCKET_STATUS.CONNECTING);
    expect(result.current.isFallbackPolling).toBe(false);

    act(() => {
      socket.emitOpen();
    });

    expect(result.current.status).toBe(LIVE_SOCKET_STATUS.CONNECTED);
    expect(result.current.isConnected).toBe(true);
    expect(result.current.isFallbackPolling).toBe(false);
    expect(onOpen).toHaveBeenCalledWith({
      isReconnect: false,
      recoveredFromFailure: false,
    });

    const eventPayload = {
      seq: 19,
      type: "heartbeat",
      payload: { active: [] },
    };
    act(() => {
      socket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 19,
        event: eventPayload,
      });
      socket.emitMessage({ type: LIVE_WS_FRAME_TYPE.RESYNC });
      socket.emitMessage("{not-json");
    });

    expect(onEvent).toHaveBeenCalledWith(eventPayload, {
      type: LIVE_WS_FRAME_TYPE.EVENT,
      seq: 19,
      event: eventPayload,
    });
    expect(onResync).toHaveBeenCalledTimes(1);
    expect(logger.warn).toHaveBeenCalledWith(
      "Live run WebSocket received non-JSON frame",
    );

    unmount();
    expect(socket.close).toHaveBeenCalledTimes(1);
  });

  it("reconnects with exponential back-off and activates fallback polling on transient disconnects", () => {
    const onOpen = vi.fn();
    const { result } = renderHook(() => useLiveRunSocket("exec-2", { onOpen }));

    const firstSocket = FakeWebSocket.instances[0];
    act(() => {
      firstSocket.emitOpen();
    });
    expect(onOpen).toHaveBeenLastCalledWith({
      isReconnect: false,
      recoveredFromFailure: false,
    });

    act(() => {
      firstSocket.emitError();
      firstSocket.emitClose(1006);
    });

    expect(result.current.status).toBe(LIVE_SOCKET_STATUS.RECONNECTING);
    expect(result.current.isConnected).toBe(false);
    expect(result.current.isFallbackPolling).toBe(true);

    // First retry after 1s
    act(() => {
      vi.advanceTimersByTime(999);
    });
    expect(FakeWebSocket.instances).toHaveLength(1);

    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(result.current.isFallbackPolling).toBe(true);

    // Second retry after 2s
    act(() => {
      FakeWebSocket.instances[1].emitClose(1006);
      vi.advanceTimersByTime(2000);
    });
    expect(FakeWebSocket.instances).toHaveLength(3);
    expect(result.current.isFallbackPolling).toBe(true);

    // Reconnect succeeds -> fallback polling turns off and onOpen signals reconnect
    act(() => {
      FakeWebSocket.instances[2].emitOpen();
    });
    expect(result.current.status).toBe(LIVE_SOCKET_STATUS.CONNECTED);
    expect(result.current.isConnected).toBe(true);
    expect(result.current.isFallbackPolling).toBe(false);
    expect(onOpen).toHaveBeenLastCalledWith({
      isReconnect: true,
      recoveredFromFailure: true,
    });
  });

  it("refreshes the rejected token on 4401 while keeping REST fallback polling active, then reconnects with the refreshed token", async () => {
    const onOpen = vi.fn();
    const onAuthError = vi.fn();
    socketAuthMocks.currentToken = "jwt-expired-1";
    socketAuthMocks.refreshRejectedSocketToken.mockImplementation(async () => {
      socketAuthMocks.currentToken = "jwt-refreshed-2";
      return true;
    });

    const { result } = renderHook(() =>
      useLiveRunSocket("exec-refresh", { onOpen, onAuthError }),
    );

    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(FakeWebSocket.instances[0].protocols).toEqual([
      "fi.auth.v1",
      "bearer.jwt-expired-1",
    ]);

    await act(async () => {
      // Middleware accepts before closing 4401 so browsers receive the close code.
      FakeWebSocket.instances[0].emitOpen();
      FakeWebSocket.instances[0].emitClose(4401);
      await Promise.resolve();
    });

    expect(socketAuthMocks.refreshRejectedSocketToken).toHaveBeenCalledTimes(1);
    expect(socketAuthMocks.refreshRejectedSocketToken).toHaveBeenCalledWith(
      "jwt-expired-1",
      "jwt-token-123",
      expect.any(Function),
      expect.any(Object),
    );
    expect(result.current.status).toBe(LIVE_SOCKET_STATUS.RECONNECTING);
    expect(result.current.isFallbackPolling).toBe(true);
    expect(onAuthError).not.toHaveBeenCalled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });

    expect(FakeWebSocket.instances).toHaveLength(2);
    const reconnectedSocket = FakeWebSocket.instances[1];
    expect(reconnectedSocket.url).not.toContain("token=");
    expect(reconnectedSocket.protocols).toEqual([
      "fi.auth.v1",
      "bearer.jwt-refreshed-2",
    ]);

    act(() => {
      reconnectedSocket.emitOpen();
    });
    expect(result.current.status).toBe(LIVE_SOCKET_STATUS.CONNECTED);
    expect(result.current.isConnected).toBe(true);
    expect(result.current.isFallbackPolling).toBe(false);
    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(onOpen).toHaveBeenLastCalledWith({
      isReconnect: true,
      recoveredFromFailure: true,
    });

    // Server frame confirms authentication and resets the failure budget.
    act(() => {
      reconnectedSocket.emitMessage({
        type: LIVE_WS_FRAME_TYPE.EVENT,
        seq: 1,
        event: { seq: 1, type: "heartbeat", payload: { active: [] } },
      });
    });
    expect(FakeWebSocket.instances).toHaveLength(2);
  });

  it("keeps REST fallback polling enabled when 4401 token refresh cannot rotate the token", async () => {
    const onAuthError = vi.fn();
    socketAuthMocks.refreshRejectedSocketToken.mockResolvedValue(false);

    const { result } = renderHook(() =>
      useLiveRunSocket("exec-4401-dead", { onAuthError }),
    );

    await act(async () => {
      FakeWebSocket.instances[0].emitClose(4401);
      await Promise.resolve();
    });

    expect(socketAuthMocks.refreshRejectedSocketToken).toHaveBeenCalledTimes(1);
    expect(result.current.status).toBe(LIVE_SOCKET_STATUS.AUTH_ERROR);
    expect(result.current.authErrorCode).toBe(4401);
    expect(result.current.isFallbackPolling).toBe(true);
    expect(onAuthError).toHaveBeenCalledWith(4401);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(60000);
    });
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it("stops WS retries after MAX_AUTH_FAILURES consecutive 4401 closes while keeping REST fallback polling enabled", async () => {
    const onAuthError = vi.fn();
    let tokenCounter = 1;
    socketAuthMocks.currentToken = "jwt-1";
    socketAuthMocks.refreshRejectedSocketToken.mockImplementation(async () => {
      tokenCounter += 1;
      socketAuthMocks.currentToken = `jwt-${tokenCounter}`;
      return true;
    });

    const { result } = renderHook(() =>
      useLiveRunSocket("exec-4401-max", { onAuthError }),
    );

    // Failure 1 -> refresh + 1s backoff
    await act(async () => {
      FakeWebSocket.instances[0].emitOpen();
      FakeWebSocket.instances[0].emitClose(4401);
      await Promise.resolve();
    });
    expect(result.current.status).toBe(LIVE_SOCKET_STATUS.RECONNECTING);
    expect(result.current.isFallbackPolling).toBe(true);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);

    // Failure 2 -> refresh + 2s backoff
    await act(async () => {
      FakeWebSocket.instances[1].emitOpen();
      FakeWebSocket.instances[1].emitClose(4401);
      await Promise.resolve();
    });
    expect(result.current.status).toBe(LIVE_SOCKET_STATUS.RECONNECTING);
    expect(result.current.isFallbackPolling).toBe(true);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(FakeWebSocket.instances).toHaveLength(3);

    // Failure 3 -> MAX_AUTH_FAILURES reached, permanent WS stop, REST polling stays ON
    await act(async () => {
      FakeWebSocket.instances[2].emitOpen();
      FakeWebSocket.instances[2].emitClose(4401);
      await Promise.resolve();
    });

    expect(socketAuthMocks.refreshRejectedSocketToken).toHaveBeenCalledTimes(2);
    expect(result.current.status).toBe(LIVE_SOCKET_STATUS.AUTH_ERROR);
    expect(result.current.authErrorCode).toBe(4401);
    expect(result.current.isFallbackPolling).toBe(true);
    expect(onAuthError).toHaveBeenCalledWith(4401);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(60000);
    });
    expect(FakeWebSocket.instances).toHaveLength(3);
  });

  it("keeps REST fallback polling enabled on 4403 without retrying WebSocket", () => {
    const onAuthError = vi.fn();
    const { result } = renderHook(() =>
      useLiveRunSocket("exec-4403", { onAuthError }),
    );

    const socket = FakeWebSocket.instances[0];
    act(() => {
      socket.emitError();
      socket.emitClose(4403);
    });

    expect(result.current.status).toBe(LIVE_SOCKET_STATUS.AUTH_ERROR);
    expect(result.current.authErrorCode).toBe(4403);
    expect(result.current.isFallbackPolling).toBe(true);
    expect(onAuthError).toHaveBeenCalledWith(4403);
    expect(socketAuthMocks.refreshRejectedSocketToken).not.toHaveBeenCalled();

    act(() => {
      vi.advanceTimersByTime(60000);
    });
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it.each([1008, 4001, 4002])(
    "does not retry or activate polling fallback on policy/revocation close code %i",
    (closeCode) => {
      const onAuthError = vi.fn();
      const { result } = renderHook(() =>
        useLiveRunSocket("exec-policy", { onAuthError }),
      );

      const socket = FakeWebSocket.instances[0];
      act(() => {
        socket.emitError();
        socket.emitClose(closeCode);
      });

      expect(result.current.status).toBe(LIVE_SOCKET_STATUS.AUTH_ERROR);
      expect(result.current.authErrorCode).toBe(closeCode);
      expect(result.current.isFallbackPolling).toBe(false);
      expect(onAuthError).toHaveBeenCalledWith(closeCode);
      expect(socketAuthMocks.refreshRejectedSocketToken).not.toHaveBeenCalled();

      act(() => {
        vi.advanceTimersByTime(60000);
      });
      expect(FakeWebSocket.instances).toHaveLength(1);
    },
  );

  it("aborts in-flight 4401 token refresh cleanly on unmount without opening a stale socket", async () => {
    let resolveRefresh;
    socketAuthMocks.refreshRejectedSocketToken.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveRefresh = resolve;
        }),
    );

    const { unmount } = renderHook(() => useLiveRunSocket("exec-unmount"));

    act(() => {
      FakeWebSocket.instances[0].emitClose(4401);
    });
    expect(socketAuthMocks.refreshRejectedSocketToken).toHaveBeenCalledTimes(1);

    unmount();

    await act(async () => {
      resolveRefresh(true);
      await Promise.resolve();
      await vi.advanceTimersByTimeAsync(60000);
    });

    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it("activates fallback polling when WebSocket construction throws", () => {
    globalThis.WebSocket = vi.fn(() => {
      throw new Error("Blocked by CSP");
    });

    const { result } = renderHook(() => useLiveRunSocket("exec-blocked"));

    expect(result.current.status).toBe(LIVE_SOCKET_STATUS.RECONNECTING);
    expect(result.current.isFallbackPolling).toBe(true);
    expect(logger.warn).toHaveBeenCalled();
  });

  it("closes socket, clears reconnect timers, and ignores disabled/unmounted sockets", () => {
    const { result, rerender } = renderHook(
      ({ enabled }) => useLiveRunSocket("exec-stop", { enabled }),
      { initialProps: { enabled: true } },
    );

    const socket = FakeWebSocket.instances[0];
    act(() => {
      socket.emitClose(1006);
    });
    expect(result.current.isFallbackPolling).toBe(true);

    rerender({ enabled: false });
    expect(result.current.status).toBe(LIVE_SOCKET_STATUS.IDLE);
    expect(result.current.isFallbackPolling).toBe(false);

    // Pending reconnect timer was cleared when disabled.
    act(() => {
      vi.advanceTimersByTime(60000);
    });
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it("does not open a socket when executionId or token is absent", () => {
    authState.user = null;
    const { result } = renderHook(() => useLiveRunSocket("exec-no-token"));
    expect(FakeWebSocket.instances).toHaveLength(0);
    expect(result.current.status).toBe(LIVE_SOCKET_STATUS.IDLE);
    expect(result.current.isFallbackPolling).toBe(false);
  });
});
