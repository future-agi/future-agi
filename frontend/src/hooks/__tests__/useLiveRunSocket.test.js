import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import {
  LIVE_SOCKET_STATUS,
  LIVE_WS_FRAME_TYPE,
} from "src/api/simulate-environments/liveRun.constants";

const authState = vi.hoisted(() => ({
  authenticated: true,
  user: { accessToken: "jwt-token-123" },
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => authState,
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
const { buildLiveRunSocketUrl, useLiveRunSocket } = await import(
  "../useLiveRunSocket"
);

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

describe("buildLiveRunSocketUrl", () => {
  it("builds ws and wss URLs with encoded executionId and token", () => {
    expect(
      buildLiveRunSocketUrl("exec-1", "tok+en/=", "https://api.futureagi.com/"),
    ).toBe(
      "wss://api.futureagi.com/ws/simulate/runs/exec-1/?token=tok%2Ben%2F%3D",
    );

    expect(
      buildLiveRunSocketUrl("exec-2", "abc", "http://localhost:8000"),
    ).toBe("ws://localhost:8000/ws/simulate/runs/exec-2/?token=abc");
  });

  it("returns null when required parameters are missing", () => {
    expect(
      buildLiveRunSocketUrl("", "abc", "http://localhost:8000"),
    ).toBeNull();
    expect(
      buildLiveRunSocketUrl("exec-1", "", "http://localhost:8000"),
    ).toBeNull();
    expect(buildLiveRunSocketUrl("exec-1", "abc", "")).toBeNull();
  });
});

describe("useLiveRunSocket", () => {
  const originalWebSocket = globalThis.WebSocket;

  beforeEach(() => {
    vi.useFakeTimers();
    FakeWebSocket.instances = [];
    globalThis.WebSocket = FakeWebSocket;
    localStorage.clear();
    authState.authenticated = true;
    authState.user = { accessToken: "jwt-token-123" };
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
    globalThis.WebSocket = originalWebSocket;
    localStorage.clear();
  });

  it("connects, dispatches event and resync frames, and ignores malformed JSON", () => {
    const onEvent = vi.fn();
    const onResync = vi.fn();
    const onOpen = vi.fn();

    const { result, unmount } = renderHook(() =>
      useLiveRunSocket("exec-1", { onEvent, onResync, onOpen }),
    );

    expect(FakeWebSocket.instances).toHaveLength(1);
    const socket = FakeWebSocket.instances[0];
    expect(socket.url).toContain(
      "/ws/simulate/runs/exec-1/?token=jwt-token-123",
    );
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
      type: "scenario_turn",
      at: "2026-12-04T10:15:31.200Z",
      scenario_key: "cancel-subscription__t1",
      payload: { turn: 1 },
    };
    const frame = {
      type: LIVE_WS_FRAME_TYPE.EVENT,
      seq: 19,
      event: eventPayload,
    };

    act(() => {
      socket.emitMessage(frame);
      socket.emitMessage({ type: LIVE_WS_FRAME_TYPE.RESYNC });
      socket.emitMessage({ type: "future_unknown_frame" });
      socket.emitMessage("not-json");
    });

    expect(onEvent).toHaveBeenCalledTimes(1);
    expect(onEvent).toHaveBeenCalledWith(eventPayload, frame);
    expect(onResync).toHaveBeenCalledTimes(1);
    expect(logger.warn).toHaveBeenCalledWith(
      "Live run WebSocket received non-JSON frame",
    );

    unmount();
    expect(socket.close).toHaveBeenCalledTimes(1);
  });

  it("enables fallback polling and reconnects with exponential back-off on non-auth close", () => {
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

  it.each([4401, 4403, 1008, 4001])(
    "does not retry or activate polling fallback on auth/policy close code %i",
    (closeCode) => {
      const onAuthError = vi.fn();
      const { result } = renderHook(() =>
        useLiveRunSocket("exec-auth", { onAuthError }),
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

      act(() => {
        vi.advanceTimersByTime(60000);
      });
      expect(FakeWebSocket.instances).toHaveLength(1);
    },
  );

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
