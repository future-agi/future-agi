import React from "react";
import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  auth: null,
  sequence: 0,
  defaults: { headers: { common: {} } },
  log: { warn: vi.fn(), error: vi.fn(), debug: vi.fn(), addBreadcrumb: vi.fn() },
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => state.auth,
}));
vi.mock("src/config-global", () => ({
  HOST_API: "https://example.invalid/__api",
}));
vi.mock("src/utils/logger", () => ({ default: state.log }));
vi.mock("src/utils/axios", () => ({
  default: {
    defaults: state.defaults,
    interceptors: {
      response: {
        use: () => 1,
        eject: () => {},
      },
    },
  },
}));

import { WebSocketProvider } from "../use-socket";

const sockets = [];
class FakeSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;

  readyState = FakeSocket.CONNECTING;
  listeners = new Map();

  constructor(url) {
    this.url = url;
    sockets.push(this);
  }

  addEventListener(name, handler) {
    this.listeners.set(name, handler);
  }

  removeEventListener(name, handler) {
    if (this.listeners.get(name) === handler) {
      this.listeners.delete(name);
    }
  }

  emit(name, event = {}) {
    if (name === "open") this.readyState = FakeSocket.OPEN;
    if (name === "close") this.readyState = FakeSocket.CLOSED;
    const handler = this.listeners.get(name);
    if (handler) handler(event);
  }

  close() {
    this.readyState = FakeSocket.CLOSED;
  }

  send() {}
}

const flush = () =>
  act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });

const advance = (ms) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });

const okTicket = () => ({
  ok: true,
  status: 200,
  json: async () => ({ ticket: "t".repeat(43) }),
});

describe("WebSocketProvider online recovery after reconnect exhaustion", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    sockets.length = 0;
    const accessToken = `online-recovery-${++state.sequence}`;
    state.auth = {
      authenticated: true,
      user: { accessToken, organization: { id: "org-1" } },
    };
    state.defaults.headers.common.Authorization = `Bearer ${accessToken}`;
    vi.stubGlobal("WebSocket", FakeSocket);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(okTicket()));
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("resets exhausted reconnect attempts and reconnects when browser comes back online", async () => {
    render(
      <WebSocketProvider>
        <span>connected</span>
      </WebSocketProvider>,
    );
    await flush();
    expect(sockets).toHaveLength(1);

    // Exhaust all 10 reconnect attempts with abnormal drops.
    for (let i = 0; i < 11; i += 1) {
      act(() => {
        sockets.at(-1).emit("error");
        sockets.at(-1).emit("close", { code: 1006 });
      });
      await advance(30000);
      await flush();
    }
    const exhaustedCount = sockets.length;
    expect(exhaustedCount).toBe(11);

    // Without online event, no further reconnects happen.
    await advance(120000);
    await flush();
    expect(sockets).toHaveLength(exhaustedCount);

    // Coming back online resets the retry budget and opens a fresh socket.
    act(() => {
      window.dispatchEvent(new Event("online"));
    });
    await advance(5000);
    await flush();
    expect(sockets).toHaveLength(exhaustedCount + 1);
  });

  it("clears transient 503 ticket failures on online recovery and reconnects", async () => {
    fetch.mockResolvedValue({ ok: false, status: 503, json: vi.fn() });

    render(
      <WebSocketProvider>
        <span>connected</span>
      </WebSocketProvider>,
    );
    await flush();

    // Exhaust the 10 transient ticket failures.
    for (let i = 0; i < 10; i += 1) {
      await advance(30000);
      await flush();
    }
    expect(sockets).toHaveLength(0);
    const failedCalls = fetch.mock.calls.length;
    expect(failedCalls).toBe(10);

    // Backend recovers and browser fires online event.
    fetch.mockResolvedValue(okTicket());
    act(() => {
      window.dispatchEvent(new Event("online"));
    });
    await advance(5000);
    await flush();

    expect(fetch.mock.calls.length).toBeGreaterThan(failedCalls);
    expect(sockets).toHaveLength(1);
  });

  it("does not retry an auth-refused credential (401 ticket or 4002 close) on online", async () => {
    fetch.mockResolvedValue({ ok: false, status: 401, json: vi.fn() });

    render(
      <WebSocketProvider>
        <span>connected</span>
      </WebSocketProvider>,
    );
    await flush();
    expect(fetch).toHaveBeenCalledTimes(1);

    act(() => {
      window.dispatchEvent(new Event("online"));
    });
    await advance(10000);
    await flush();

    expect(fetch).toHaveBeenCalledTimes(1);
    expect(sockets).toHaveLength(0);
  });
});
