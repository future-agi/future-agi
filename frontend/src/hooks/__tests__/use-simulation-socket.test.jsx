import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  auth: { user: null },
  get: vi.fn(),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mocks.auth,
}));

vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test",
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: mocks.get,
    defaults: { headers: { common: {} } },
    interceptors: { response: { use: vi.fn(() => 1), eject: vi.fn() } },
  },
  endpoints: { auth: { me: "/accounts/user-info/" } },
}));

vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: vi.fn(),
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/utils/logger", () => ({
  default: { warn: vi.fn(), error: vi.fn(), info: vi.fn() },
}));

import { enqueueSnackbar } from "notistack";
import {
  ACCOUNT_SWITCHED_CLOSE_CODE,
  ACCOUNT_SWITCHED_CLOSE_REASON,
  ACCOUNT_SWITCHED_MESSAGE,
} from "src/components/websocket/socket-auth";
import logger from "src/utils/logger";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import { useSimulationSocket } from "../use-simulation-socket";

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
    FakeWebSocket.instances.push(this);
  }

  // A close the page asks for reports no event here. In a browser that event
  // arrives later, after the hook has dropped the socket.
  close() {
    this.readyState = FakeWebSocket.CLOSED;
  }

  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  receive(data) {
    const text = typeof data === "string" ? data : JSON.stringify(data);
    this.onmessage?.({ data: text });
  }

  closeWith(code, reason = "") {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code, reason });
  }

  // The server accepts the handshake, then rejects the token.
  acceptThenReject() {
    this.open();
    this.closeWith(4003);
  }
}

const ticketMeta = new Map();
const sockets = () => FakeWebSocket.instances;
const lastSocket = () => sockets()[sockets().length - 1];
const ticketOf = (socket) =>
  ticketMeta.get(new URL(socket.url).searchParams.get("ticket"));
const tokenOf = (socket) => ticketOf(socket)?.token ?? null;
const testIdOf = (socket) => ticketOf(socket)?.query?.test_id ?? null;

const signIn = (contextToken) => {
  mocks.auth = { user: { id: "u1", accessToken: contextToken } };
};

// Each refresh stores a new token, as the REST client does.
const refreshStoresNewTokens = () => {
  let n = 1;
  mocks.get.mockImplementation(async () => {
    n += 1;
    localStorage.setItem("accessToken", `token-${n}`);
    return { data: {} };
  });
};

// A refresh that stays in flight until the test finishes it, which stores a
// new token, or fails it with a transient error such as a dropped network.
const pendingRefresh = () => {
  const refresh = {};
  mocks.get.mockImplementation(
    () =>
      new Promise((resolve, reject) => {
        refresh.finish = () => {
          localStorage.setItem("accessToken", "token-2");
          resolve({ data: {} });
        };
        refresh.fail = () => reject(new Error("network unavailable"));
      }),
  );
  return refresh;
};

const renderSocket = (testId, onUpdate = vi.fn()) =>
  renderHook((props) => useSimulationSocket(props.testId, props.onUpdate), {
    initialProps: { testId, onUpdate },
  });

const advance = (ms) => act(async () => vi.advanceTimersByTimeAsync(ms));
const flushSocket = () => advance(0);

// The next socket opens exactly `delay` ms from now, not a moment sooner.
const expectReconnectAfter = async (delay) => {
  const count = sockets().length;
  await advance(delay - 1);
  expect(sockets()).toHaveLength(count);
  await advance(1);
  await flushSocket();
  expect(sockets()).toHaveLength(count + 1);
};

describe("useSimulationSocket", () => {
  let originalWebSocket;

  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    mocks.get.mockReset();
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
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem("rememberMe", "true");
    localStorage.setItem("refreshToken", "refresh-1");
    localStorage.setItem("accessToken", "token-1");
    // The signed-in tab knows its account, so its sockets open at once.
    sessionStorage.setItem(SS_KEY_USER_ID, "u1");
    signIn("token-1");
  });

  afterEach(() => {
    globalThis.WebSocket = originalWebSocket;
    vi.unstubAllGlobals();
    vi.useRealTimers();
    localStorage.clear();
    sessionStorage.clear();
  });

  it("keeps the token out of the URL and passes the test id through the ticket", async () => {
    localStorage.removeItem("accessToken");
    signIn("context-token==");

    renderSocket("test-1");
    await flushSocket();

    expect(sockets()).toHaveLength(1);
    const url = new URL(lastSocket().url);
    expect(url.origin).toBe("wss://api.example.test");
    expect(url.pathname).toBe("/ws/simulation-updates/");
    expect(url.searchParams.get("ticket")).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(url.searchParams.has("token")).toBe(false);
    expect(lastSocket().url).not.toContain("context-token");
    expect(lastSocket().protocols).toBeUndefined();
    expect(tokenOf(lastSocket())).toBe("context-token==");
    expect(testIdOf(lastSocket())).toBe("test-1");
  });

  it("opens no socket when the ticket endpoint refuses the credential", async () => {
    signIn("refused-sim-token");
    vi.mocked(fetch).mockResolvedValueOnce({ ok: false, status: 401 });
    renderSocket("test-1");
    await flushSocket();

    await advance(5000);
    expect(sockets()).toHaveLength(0);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("opens nothing without a test id or without a token", async () => {
    renderSocket(null);

    localStorage.removeItem("accessToken");
    mocks.auth = { user: null };
    renderSocket("test-1");
    await flushSocket();

    expect(sockets()).toHaveLength(0);
  });

  it("uses the tab's context token even when the stored token differs", async () => {
    // Another tab signed in to another account and stored its token; this
    // tab shows account u1.
    sessionStorage.setItem(SS_KEY_USER_ID, "u1");
    localStorage.setItem("accessToken", "token-of-another-account");
    signIn("context-token");
    renderSocket("test-1");
    await flushSocket();

    expect(tokenOf(lastSocket())).toBe("context-token");

    // A drop that is not a rejection reconnects with the same token.
    lastSocket().closeWith(1006);
    await advance(1000);
    await flushSocket();
    expect(sockets()).toHaveLength(2);
    expect(tokenOf(lastSocket())).toBe("context-token");
  });

  it("after the server rejects the context token, reconnects with the token the REST client stored", async () => {
    sessionStorage.setItem(SS_KEY_USER_ID, "u1");
    signIn("context-token");
    renderSocket("test-1");
    await flushSocket();
    expect(tokenOf(lastSocket())).toBe("context-token");

    // The REST client already stored a refreshed token, so no request runs.
    await act(async () => lastSocket().acceptThenReject());
    await expectReconnectAfter(1000);

    expect(mocks.get).not.toHaveBeenCalled();
    expect(tokenOf(lastSocket())).toBe("token-1");
  });

  it("backs off exponentially up to a 30 s cap", async () => {
    renderSocket("test-1");
    await flushSocket();

    // A refused handshake never opens and reaches the page as 1006.
    for (const delay of [1000, 2000, 4000, 8000, 16000, 30000, 30000]) {
      lastSocket().closeWith(1006);
      await expectReconnectAfter(delay);
    }
    expect(mocks.get).not.toHaveBeenCalled();
  });

  it("keeps the back-off when a socket opens and closes without a message", async () => {
    renderSocket("test-1");
    await flushSocket();

    for (const delay of [1000, 2000, 4000]) {
      lastSocket().open();
      lastSocket().closeWith(1011);
      await expectReconnectAfter(delay);
    }
  });

  it("resets the back-off once the server sends a message", async () => {
    renderSocket("test-1");
    await flushSocket();
    for (const delay of [1000, 2000]) {
      lastSocket().open();
      lastSocket().closeWith(1011);
      await expectReconnectAfter(delay);
    }

    lastSocket().open();
    lastSocket().receive({ type: "connected" });
    lastSocket().closeWith(1006);

    await expectReconnectAfter(1000);
  });

  it("resets the back-off after a socket stayed open for 10 s", async () => {
    renderSocket("test-1");
    await flushSocket();
    for (const delay of [1000, 2000]) {
      lastSocket().open();
      lastSocket().closeWith(1011);
      await expectReconnectAfter(delay);
    }

    // Open for just under 10 s: the back-off keeps growing.
    lastSocket().open();
    await advance(9999);
    lastSocket().closeWith(1006);
    await expectReconnectAfter(4000);

    // Open for 10 s: the next reconnect starts from the base delay.
    lastSocket().open();
    await advance(10000);
    lastSocket().closeWith(1006);
    await expectReconnectAfter(1000);
  });

  it("refreshes the token after a rejection, then reconnects with the new one", async () => {
    refreshStoresNewTokens();
    renderSocket("test-1");
    await flushSocket();
    expect(tokenOf(lastSocket())).toBe("token-1");

    await act(async () => lastSocket().acceptThenReject());
    expect(mocks.get).toHaveBeenCalledWith("/accounts/user-info/");

    await expectReconnectAfter(1000);
    expect(tokenOf(lastSocket())).toBe("token-2");
  });

  it("backs off between rejections and stops at the maximum with a warning", async () => {
    refreshStoresNewTokens();
    renderSocket("test-1");
    await flushSocket();

    await act(async () => lastSocket().acceptThenReject());
    await expectReconnectAfter(1000);
    await act(async () => lastSocket().acceptThenReject());
    await expectReconnectAfter(2000);
    await act(async () => lastSocket().acceptThenReject());
    await advance(120000);

    expect(sockets()).toHaveLength(3);
    expect(mocks.get).toHaveBeenCalledTimes(2);
    expect(logger.warn).toHaveBeenCalledWith(
      "Simulation WebSocket token rejected; not reconnecting",
    );
  });

  it("resets the rejection count once the server sends a message", async () => {
    refreshStoresNewTokens();
    renderSocket("test-1");
    await flushSocket();
    await act(async () => lastSocket().acceptThenReject());
    await expectReconnectAfter(1000);
    await act(async () => lastSocket().acceptThenReject());
    await expectReconnectAfter(2000);

    // This socket is accepted for real: the server sends a message.
    lastSocket().open();
    lastSocket().receive({ type: "connected" });
    await act(async () => lastSocket().closeWith(4003));

    // A later rejection starts a fresh count, so it is refreshed and retried.
    await expectReconnectAfter(1000);
    expect(sockets()).toHaveLength(4);
  });

  it("stops after a rejection with nothing to refresh, until a new sign-in restores the budget", async () => {
    localStorage.removeItem("refreshToken");
    const view = renderSocket("test-1");
    await flushSocket();

    await act(async () => lastSocket().acceptThenReject());
    await advance(120000);
    expect(mocks.get).not.toHaveBeenCalled();
    expect(sockets()).toHaveLength(1);

    // Signing in again brings a new token and a refresh token.
    signIn("token-new");
    localStorage.setItem("accessToken", "token-new");
    localStorage.setItem("refreshToken", "refresh-2");
    refreshStoresNewTokens();
    view.rerender({ testId: "test-1", onUpdate: vi.fn() });
    await flushSocket();
    expect(sockets()).toHaveLength(2);
    expect(tokenOf(lastSocket())).toBe("token-new");

    // A rejection of the new token is refreshed and retried.
    await act(async () => lastSocket().acceptThenReject());
    await expectReconnectAfter(1000);
    expect(tokenOf(lastSocket())).toBe("token-2");
  });

  it("ignores a refresh for the old socket after a test switch", async () => {
    const refresh = pendingRefresh();
    const view = renderSocket("test-1");
    await flushSocket();
    await act(async () => lastSocket().acceptThenReject());
    expect(mocks.get).toHaveBeenCalledTimes(1);

    // The page switches tests while the refresh is in flight; the server then
    // refuses the new socket for good.
    view.rerender({ testId: "test-2", onUpdate: vi.fn() });
    await flushSocket();
    expect(sockets()).toHaveLength(2);
    expect(testIdOf(lastSocket())).toBe("test-2");
    await act(async () => {
      lastSocket().open();
      lastSocket().closeWith(4001);
    });

    // The old socket's refresh finishes afterwards and opens nothing.
    await act(async () => {
      refresh.finish();
      await vi.advanceTimersByTimeAsync(120000);
    });
    expect(sockets()).toHaveLength(2);
  });

  it("stops the old socket's refresh when its request fails after a test switch", async () => {
    // Each storage write in beforeEach queues a storage event task on the
    // clock. Run them first, so the counts below are the hook's timers only.
    await advance(0);
    expect(vi.getTimerCount()).toBe(0);

    const refresh = pendingRefresh();
    const view = renderSocket("test-1");
    await flushSocket();
    await act(async () => lastSocket().acceptThenReject());
    expect(mocks.get).toHaveBeenCalledTimes(1);

    // The page switches tests; the new socket drops and waits to reconnect.
    view.rerender({ testId: "test-2", onUpdate: vi.fn() });
    await flushSocket();
    expect(sockets()).toHaveLength(2);
    lastSocket().closeWith(1006);
    expect(vi.getTimerCount()).toBe(1);

    // The old request then fails with a transient error. Its socket was
    // replaced, so the refresh stops instead of scheduling a retry of its own
    // in place of the reconnect.
    await act(async () => {
      refresh.fail();
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(vi.getTimerCount()).toBe(1);
    expect(sockets()).toHaveLength(2);
    expect(mocks.get).toHaveBeenCalledTimes(1);

    // Unmounting cancels the reconnect; no timer is left and nothing opens.
    view.unmount();
    expect(vi.getTimerCount()).toBe(0);
    await advance(60000);
    expect(sockets()).toHaveLength(2);
    expect(mocks.get).toHaveBeenCalledTimes(1);
  });

  it("reconnects the new test on its back-off when the old socket's request fails after a test switch", async () => {
    const refresh = pendingRefresh();
    const view = renderSocket("test-1");
    await flushSocket();
    await act(async () => lastSocket().acceptThenReject());

    view.rerender({ testId: "test-2", onUpdate: vi.fn() });
    await flushSocket();
    lastSocket().closeWith(1006);
    await act(async () => {
      refresh.fail();
      await vi.advanceTimersByTimeAsync(0);
    });

    // One socket opens for the current test, on the back-off of its drop, and
    // the old refresh sends no request of its own.
    await expectReconnectAfter(1000);
    expect(testIdOf(lastSocket())).toBe("test-2");
    await advance(60000);
    expect(sockets()).toHaveLength(3);
    expect(mocks.get).toHaveBeenCalledTimes(1);
  });

  it("keeps one socket across re-renders and ignores a late close from a replaced socket", async () => {
    const view = renderSocket("test-1");
    await flushSocket();
    const first = lastSocket();
    view.rerender({ testId: "test-1", onUpdate: vi.fn() });
    first.open();
    view.rerender({ testId: "test-1", onUpdate: vi.fn() });
    await advance(60000);
    expect(sockets()).toHaveLength(1);

    // After a test switch, a late close of the replaced socket changes nothing.
    view.rerender({ testId: "test-2", onUpdate: vi.fn() });
    await flushSocket();
    expect(sockets()).toHaveLength(2);
    expect(first.readyState).toBe(FakeWebSocket.CLOSED);
    first.closeWith(1006);
    await advance(60000);
    expect(sockets()).toHaveLength(2);
    expect(testIdOf(lastSocket())).toBe("test-2");
  });

  it("closes the socket and cancels a pending reconnect on unmount", async () => {
    const first = renderSocket("test-1");
    await flushSocket();
    const socket = lastSocket();
    socket.open();
    first.unmount();
    expect(socket.readyState).toBe(FakeWebSocket.CLOSED);

    const second = renderSocket("test-1");
    await flushSocket();
    lastSocket().closeWith(1006);
    second.unmount();
    await advance(60000);

    expect(sockets()).toHaveLength(2);
  });

  it("does not reconnect when unmounted while a refresh is in flight", async () => {
    const refresh = pendingRefresh();
    const view = renderSocket("test-1");
    await flushSocket();
    await act(async () => lastSocket().acceptThenReject());
    expect(mocks.get).toHaveBeenCalledTimes(1);

    view.unmount();
    await act(async () => {
      refresh.finish();
      await vi.advanceTimersByTimeAsync(60000);
    });

    expect(sockets()).toHaveLength(1);
  });

  it.each([4001, 4401, 4403, 1008])(
    "does not reconnect after the server refuses the socket with %i",
    async (code) => {
      renderSocket("test-1");
      await flushSocket();
      lastSocket().open();
      lastSocket().closeWith(code);
      await advance(120000);

      expect(mocks.get).not.toHaveBeenCalled();
      expect(sockets()).toHaveLength(1);
    },
  );

  it("calls the latest onUpdate for simulation_update messages only", async () => {
    const onUpdate = vi.fn();
    const view = renderSocket("test-1", onUpdate);
    await flushSocket();
    const socket = lastSocket();
    socket.open();

    socket.receive({ type: "simulation_update", data: { run_id: "run-1" } });
    socket.receive({ type: "something_else", data: { run_id: "run-2" } });
    socket.receive("not json");

    expect(onUpdate).toHaveBeenCalledTimes(1);
    expect(onUpdate).toHaveBeenCalledWith({ run_id: "run-1" });

    // A new callback is used without reconnecting.
    const latest = vi.fn();
    view.rerender({ testId: "test-1", onUpdate: latest });
    socket.receive({ type: "simulation_update", data: { run_id: "run-3" } });

    expect(latest).toHaveBeenCalledWith({ run_id: "run-3" });
    expect(onUpdate).toHaveBeenCalledTimes(1);
    expect(sockets()).toHaveLength(1);
  });

  it("shows the reload message on a 4001 account_switched close and stays silent on plain 4001", async () => {
    vi.mocked(enqueueSnackbar).mockClear();
    const view = renderSocket("test-1");
    await flushSocket();
    lastSocket().open();
    lastSocket().closeWith(
      ACCOUNT_SWITCHED_CLOSE_CODE,
      ACCOUNT_SWITCHED_CLOSE_REASON,
    );

    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(ACCOUNT_SWITCHED_MESSAGE, {
      variant: "error",
      key: ACCOUNT_SWITCHED_CLOSE_REASON,
      preventDuplicate: true,
    });
    view.unmount();

    vi.mocked(enqueueSnackbar).mockClear();
    renderSocket("test-2");
    await flushSocket();
    lastSocket().open();
    lastSocket().closeWith(4001);
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });
});
