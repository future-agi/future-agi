import React from "react";
import { act, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  auth: { user: null, authenticated: false },
  get: vi.fn(),
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => mocks.auth,
}));

// Under BrowserRouter, useNavigate returns a new function after every
// navigation; model that with a new function per render.
vi.mock("react-router", () => ({
  useNavigate: () => vi.fn(),
}));

vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test",
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: { auth: { me: "/accounts/user-info/" } },
}));

vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: vi.fn(),
}));

vi.mock("src/utils/logger", () => ({
  default: {
    debug: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
    addBreadcrumb: vi.fn(),
  },
}));

import logger from "src/utils/logger";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import { WebSocketProvider } from "../use-socket";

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
    this.listeners = {};
    this.sent = [];
    this.createdAt = Date.now();
    FakeWebSocket.instances.push(this);
  }

  addEventListener(type, handler) {
    (this.listeners[type] ||= new Set()).add(handler);
  }

  removeEventListener(type, handler) {
    this.listeners[type]?.delete(handler);
  }

  send(data) {
    this.sent.push(data);
  }

  close() {
    this.readyState = FakeWebSocket.CLOSED;
  }

  emit(type, event = {}) {
    [...(this.listeners[type] || [])].forEach((handler) => handler(event));
  }

  // The server accepts the handshake, then rejects the token.
  acceptThenReject() {
    this.readyState = FakeWebSocket.OPEN;
    this.emit("open");
    this.readyState = FakeWebSocket.CLOSED;
    this.emit("close", { code: 4003 });
  }
}

const ticketMeta = new Map();
const sockets = () => FakeWebSocket.instances;
const lastSocket = () => sockets()[sockets().length - 1];
const ticketOf = (socket) =>
  ticketMeta.get(new URL(socket.url).searchParams.get("ticket"));
const tokenOf = (socket) => ticketOf(socket)?.token ?? null;
const orgOf = (socket) => ticketOf(socket)?.query?.organization_id ?? null;
const flushSocket = () =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });

const signIn = (contextToken) => {
  mocks.auth = {
    authenticated: true,
    user: { id: "u1", accessToken: contextToken },
  };
};

const renderProvider = () =>
  render(
    <WebSocketProvider>
      <div />
    </WebSocketProvider>,
  );

describe("WebSocketProvider token handling", () => {
  let originalWebSocket;

  beforeEach(() => {
    vi.useFakeTimers();
    originalWebSocket = globalThis.WebSocket;
    globalThis.WebSocket = FakeWebSocket;
    FakeWebSocket.instances = [];
    ticketMeta.clear();
    let ticketSeq = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url, options) => {
        ticketSeq += 1;
        const ticket = `t${String(ticketSeq).padStart(42, "0")}`;
        const auth = options?.headers?.Authorization || "";
        const token = auth.startsWith("Bearer ") ? auth.slice(7) : "";
        const body = JSON.parse(options?.body || "{}");
        ticketMeta.set(ticket, { token, query: body.query || {} });
        return { ok: true, status: 200, json: async () => ({ ticket }) };
      }),
    );
    mocks.get.mockReset();
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem("rememberMe", "true");
    localStorage.setItem("refreshToken", "refresh-1");
    // The signed-in tab knows its account, so its sockets open at once.
    sessionStorage.setItem(SS_KEY_USER_ID, "u1");
  });

  afterEach(() => {
    globalThis.WebSocket = originalWebSocket;
    vi.unstubAllGlobals();
    vi.useRealTimers();
    localStorage.clear();
    sessionStorage.clear();
  });

  it("connects with the stored token the REST client refreshed, not the stale context token", async () => {
    signIn("stale-context-token");
    localStorage.setItem("accessToken", "refreshed-token==");

    renderProvider();
    await flushSocket();

    expect(sockets()).toHaveLength(1);
    const parsedUrl = new URL(lastSocket().url);
    expect(`${parsedUrl.origin}${parsedUrl.pathname}`).toBe(
      "wss://api.example.test/ws/connect/",
    );
    expect(parsedUrl.searchParams.get("ticket")).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(lastSocket().protocols).toBeUndefined();
    expect(tokenOf(lastSocket())).toBe("refreshed-token==");
    act(() => lastSocket().emit("error"));
    expect(logger.addBreadcrumb).toHaveBeenLastCalledWith(
      expect.objectContaining({
        data: {
          path: "/ws/connect/",
          readyState: "CONNECTING",
          reconnectAttempts: 0,
        },
      }),
    );
  });

  it("refreshes the token before reconnecting after a 4003 rejection", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    mocks.get.mockImplementation(async () => {
      // The REST interceptor refreshes on 401 and stores the new token.
      localStorage.setItem("accessToken", "token-2");
      return { data: {} };
    });

    renderProvider();
    await flushSocket();
    expect(tokenOf(lastSocket())).toBe("token-1");

    await act(async () => {
      lastSocket().acceptThenReject();
    });
    expect(mocks.get).toHaveBeenCalledWith("/accounts/user-info/");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(60000);
    });
    await flushSocket();

    expect(sockets()).toHaveLength(2);
    expect(tokenOf(lastSocket())).toBe("token-2");
  });

  it("backs off on transient refresh failures without reopening the rejected socket", async () => {
    signIn("token-1");
    mocks.get
      .mockRejectedValueOnce(new Error("network unavailable"))
      .mockRejectedValueOnce({ statusCode: 503 })
      .mockRejectedValueOnce({ response: { status: 502 } })
      .mockImplementationOnce(async () =>
        localStorage.setItem("accessToken", "token-2"),
      );
    renderProvider();
    await flushSocket();
    await act(async () => lastSocket().acceptThenReject());
    for (const [attempt, delay] of [1000, 2000, 4000].entries()) {
      await act(async () => vi.advanceTimersByTimeAsync(delay - 1));
      expect(mocks.get).toHaveBeenCalledTimes(attempt + 1);
      await act(async () => vi.advanceTimersByTimeAsync(1));
      expect(mocks.get).toHaveBeenCalledTimes(attempt + 2);
      expect(sockets()).toHaveLength(1);
    }
    await act(async () => vi.advanceTimersByTimeAsync(60000));
    await flushSocket();
    expect(sockets()).toHaveLength(2);
    expect(tokenOf(lastSocket())).toBe("token-2");
  });

  it("stops when refresh definitively refuses the credential", async () => {
    signIn("token-1");
    mocks.get.mockRejectedValue({ statusCode: 401 });
    renderProvider();
    await flushSocket();
    await act(async () => lastSocket().acceptThenReject());
    await act(async () => vi.advanceTimersByTimeAsync(120000));
    await flushSocket();
    expect(mocks.get).toHaveBeenCalledTimes(1);
    expect(sockets()).toHaveLength(1);
  });

  it("backs off between repeated 4003 rejections and then stops reconnecting", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    let n = 1;
    mocks.get.mockImplementation(async () => {
      n += 1;
      localStorage.setItem("accessToken", `token-${n}`);
      return { data: {} };
    });

    renderProvider();
    await flushSocket();

    // Reject every socket the provider opens over a long window.
    for (let i = 0; i < 40; i += 1) {
      const socket = lastSocket();
      if (socket.readyState === FakeWebSocket.CONNECTING) {
        await act(async () => {
          socket.acceptThenReject();
        });
      }
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5000);
      });
      await flushSocket();
    }

    // Three attempts, then it gives up instead of reconnecting forever.
    expect(sockets()).toHaveLength(3);
    const gaps = sockets()
      .slice(1)
      .map((socket, i) => socket.createdAt - sockets()[i].createdAt);
    expect(gaps[1]).toBeGreaterThan(gaps[0]);
  });

  it("stops after a rejection when there is no refresh token to use", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    localStorage.removeItem("refreshToken");

    renderProvider();
    await flushSocket();
    await act(async () => {
      lastSocket().acceptThenReject();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(120000);
    });
    await flushSocket();

    expect(mocks.get).not.toHaveBeenCalled();
    expect(sockets()).toHaveLength(1);
  });

  it("does not retry when the REST request leaves the rejected token unchanged", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    mocks.get.mockResolvedValue({ data: {} });
    renderProvider();
    await flushSocket();

    await act(async () => lastSocket().acceptThenReject());
    expect(mocks.get).toHaveBeenCalledTimes(1);
    await act(async () => {
      window.dispatchEvent(new Event("online"));
      await vi.advanceTimersByTimeAsync(120000);
    });
    await flushSocket();
    expect(sockets()).toHaveLength(1);
  });

  it("resets the rejection budget once the server answers", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    let n = 1;
    mocks.get.mockImplementation(async () => {
      n += 1;
      localStorage.setItem("accessToken", `token-${n}`);
      return { data: {} };
    });

    renderProvider();
    await flushSocket();
    await act(async () => {
      lastSocket().acceptThenReject();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60000);
    });
    await flushSocket();
    await act(async () => {
      lastSocket().acceptThenReject();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60000);
    });
    await flushSocket();

    // This socket is accepted for real: the server answers a frame and stays
    // open past the stability window.
    const good = lastSocket();
    await act(async () => {
      good.readyState = FakeWebSocket.OPEN;
      good.emit("open");
      good.emit("message", { data: JSON.stringify({ type: "pong" }) });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    const before = sockets().length;

    // Later rejections get the full budget again.
    await act(async () => {
      good.readyState = FakeWebSocket.CLOSED;
      good.emit("close", { code: 4003 });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60000);
    });
    await flushSocket();

    expect(sockets().length).toBe(before + 1);
  });

  it("does not reset the rejection budget when a short-lived socket receives a message before 4003", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    let n = 1;
    mocks.get.mockImplementation(async () => {
      n += 1;
      localStorage.setItem("accessToken", `token-${n}`);
      return { data: {} };
    });

    renderProvider();
    await flushSocket();

    for (let i = 0; i < 3; i += 1) {
      const current = lastSocket();
      await act(async () => {
        current.readyState = FakeWebSocket.OPEN;
        current.emit("open");
        current.emit("message", { data: JSON.stringify({ type: "pong" }) });
        current.readyState = FakeWebSocket.CLOSED;
        current.emit("close", { code: 4003 });
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60000);
      });
      await flushSocket();
    }

    const totalSockets = sockets().length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(120000);
    });
    expect(sockets().length).toBe(totalSockets);
    expect(totalSockets).toBe(3);
  });

  it("retries a handshake refusal masked by the browser as 1006", async () => {
    signIn("token-1");
    renderProvider();
    await flushSocket();
    await act(async () => {
      lastSocket().readyState = FakeWebSocket.CLOSED;
      lastSocket().emit("close", { code: 1006 });
      await vi.advanceTimersByTimeAsync(5000);
    });
    await flushSocket();
    expect(mocks.get).not.toHaveBeenCalled();
    expect(sockets()).toHaveLength(2);
  });

  it("still reconnects after an ordinary close", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");

    renderProvider();
    await flushSocket();
    const socket = lastSocket();
    await act(async () => {
      socket.readyState = FakeWebSocket.OPEN;
      socket.emit("open");
      socket.readyState = FakeWebSocket.CLOSED;
      socket.emit("close", { code: 1000 });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    await flushSocket();

    expect(mocks.get).not.toHaveBeenCalled();
    expect(sockets()).toHaveLength(2);
  });

  it("does not skip the reconnect delay when the page re-renders after a navigation", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");

    const view = renderProvider();
    await flushSocket();
    const socket = lastSocket();
    await act(async () => {
      socket.readyState = FakeWebSocket.OPEN;
      socket.emit("open");
      socket.readyState = FakeWebSocket.CLOSED;
      socket.emit("close", { code: 1000 });
    });

    view.rerender(
      <WebSocketProvider>
        <div />
      </WebSocketProvider>,
    );
    await flushSocket();

    expect(sockets()).toHaveLength(1);
  });

  it("does not open a socket when unmounted while the token refresh is in flight", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    let finishRefresh;
    mocks.get.mockImplementation(
      () =>
        new Promise((resolve) => {
          finishRefresh = () => {
            localStorage.setItem("accessToken", "token-2");
            resolve({ data: {} });
          };
        }),
    );

    const view = renderProvider();
    await flushSocket();
    await act(async () => {
      lastSocket().acceptThenReject();
    });
    expect(mocks.get).toHaveBeenCalledTimes(1);

    view.unmount();
    await act(async () => {
      finishRefresh();
      await vi.advanceTimersByTimeAsync(60000);
    });
    await flushSocket();

    expect(sockets()).toHaveLength(1);
  });

  it("does not let a stale token refresh reconnect after a newer socket closed", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    let finishRefresh;
    mocks.get.mockImplementation(
      () =>
        new Promise((resolve) => {
          finishRefresh = () => {
            localStorage.setItem("accessToken", "token-2");
            resolve({ data: {} });
          };
        }),
    );

    const view = renderProvider();
    await flushSocket();
    const first = lastSocket();
    // A subsequent token rejection must cancel the retry queued by an error.
    await act(async () => {
      first.readyState = FakeWebSocket.CLOSED;
      first.emit("error");
      first.emit("close", { code: 4003 });
    });
    expect(mocks.get).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    await flushSocket();
    expect(sockets()).toHaveLength(1);

    // Switch organizations while the first socket's refresh is pending.
    mocks.auth.user = { ...mocks.auth.user, organization: { id: "org-2" } };
    view.rerender(
      <WebSocketProvider>
        <div />
      </WebSocketProvider>,
    );
    await flushSocket();
    expect(sockets()).toHaveLength(2);
    expect(orgOf(lastSocket())).toBe("org-2");
    await act(async () => {
      lastSocket().readyState = FakeWebSocket.CLOSED;
      lastSocket().emit("close", { code: 4001 });
    });

    // The first socket's refresh finishes afterwards and must not reconnect.
    await act(async () => {
      finishRefresh();
      await vi.advanceTimersByTimeAsync(120000);
    });
    await flushSocket();

    expect(sockets()).toHaveLength(2);
  });
});
