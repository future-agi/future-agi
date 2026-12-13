import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  auth: { user: null },
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mocks.auth,
}));

vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test",
}));

vi.mock("src/utils/axios", () => ({
  default: {
    defaults: { headers: { common: {} } },
    interceptors: {
      response: {
        use: vi.fn(() => 0),
        eject: vi.fn(),
      },
    },
  },
}));

vi.mock("src/utils/logger", () => ({
  default: { warn: vi.fn(), error: vi.fn(), info: vi.fn() },
}));

import logger from "src/utils/logger";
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

  closeWith(code) {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code });
  }
}

const sockets = () => FakeWebSocket.instances;
const lastSocket = () => sockets()[sockets().length - 1];

const signIn = (contextToken) => {
  mocks.auth = { user: { id: "u1", accessToken: contextToken } };
};

const renderSocket = (testId, onUpdate = vi.fn()) =>
  renderHook((props) => useSimulationSocket(props.testId, props.onUpdate), {
    initialProps: { testId, onUpdate },
  });

const flush = () =>
  act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });

const advance = (ms) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });

const expectReconnectAfter = async (delay) => {
  const count = sockets().length;
  await advance(delay - 1);
  expect(sockets()).toHaveLength(count);
  await advance(1);
  await flush();
  expect(sockets()).toHaveLength(count + 1);
};

describe("useSimulationSocket", () => {
  let originalWebSocket;
  let fetchMock;
  let ticketMeta;

  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    originalWebSocket = globalThis.WebSocket;
    globalThis.WebSocket = FakeWebSocket;
    FakeWebSocket.instances = [];
    ticketMeta = new Map();
    let seq = 0;
    fetchMock = vi.fn(async (_url, init) => {
      seq += 1;
      const ticket = `s${String(seq).padStart(42, "0")}`;
      const body = JSON.parse(init.body);
      ticketMeta.set(ticket, {
        auth: init.headers.Authorization,
        path: body.path,
        query: body.query,
      });
      return {
        ok: true,
        status: 200,
        json: async () => ({ ticket }),
      };
    });
    vi.stubGlobal("fetch", fetchMock);
    signIn("token-1");
  });

  afterEach(() => {
    globalThis.WebSocket = originalWebSocket;
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("exchanges the token for a single-use ticket, never placing the token in the URL, and forwards test_id", async () => {
    signIn("context-token==");

    renderSocket("test-1");
    await flush();

    expect(sockets()).toHaveLength(1);
    const url = new URL(lastSocket().url);
    const ticket = url.searchParams.get("ticket");
    expect(url.origin).toBe("wss://api.example.test");
    expect(url.pathname).toBe("/ws/simulation-updates/");
    expect(ticket).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(url.searchParams.has("token")).toBe(false);
    expect(lastSocket().url).not.toContain("context-token");
    expect(lastSocket().protocols).toBeUndefined();
    expect(ticketMeta.get(ticket)).toEqual({
      auth: "Bearer context-token==",
      path: "/ws/simulation-updates/",
      query: { test_id: "test-1" },
    });
  });

  it("opens nothing without a test id or without a token", async () => {
    renderSocket(null);
    await flush();
    expect(sockets()).toHaveLength(0);

    mocks.auth = { user: null };
    renderSocket("test-1");
    await flush();
    expect(sockets()).toHaveLength(0);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("backs off exponentially up to a 30 s cap on unexpected closes", async () => {
    renderSocket("test-1");
    await flush();

    for (const delay of [1000, 2000, 4000, 8000, 16000, 30000, 30000]) {
      act(() => lastSocket().closeWith(1006));
      await expectReconnectAfter(delay);
    }
  });

  it("resets back-off once a socket opens", async () => {
    renderSocket("test-1");
    await flush();

    act(() => lastSocket().closeWith(1006));
    await expectReconnectAfter(1000);
    act(() => lastSocket().closeWith(1006));
    await expectReconnectAfter(2000);

    act(() => lastSocket().open());
    act(() => lastSocket().closeWith(1006));
    await expectReconnectAfter(1000);
  });

  it.each([4001, 4003, 4401, 4403, 1008])(
    "does not retry auth/policy close code %i",
    async (code) => {
      renderSocket("test-1");
      await flush();

      act(() => lastSocket().closeWith(code));
      await advance(60_000);

      expect(sockets()).toHaveLength(1);
      expect(logger.warn).toHaveBeenCalledWith(
        "WebSocket auth/policy error:",
        code,
      );
    },
  );

  it("keeps one socket across re-renders and ignores a late close from a replaced socket", async () => {
    const { rerender } = renderSocket("test-1");
    await flush();
    const first = lastSocket();
    rerender({ testId: "test-1", onUpdate: vi.fn() });
    await flush();
    expect(sockets()).toHaveLength(1);

    rerender({ testId: "test-2", onUpdate: vi.fn() });
    await flush();
    expect(first.readyState).toBe(FakeWebSocket.CLOSED);
    expect(sockets()).toHaveLength(2);
    const second = lastSocket();

    act(() => first.closeWith(1006));
    await advance(5000);
    expect(sockets()).toHaveLength(2);
    expect(second.readyState).toBe(FakeWebSocket.CONNECTING);
  });

  it("closes the socket and cancels a pending reconnect on unmount", async () => {
    const { unmount } = renderSocket("test-1");
    await flush();
    const first = lastSocket();
    act(() => first.closeWith(1006));

    unmount();
    await advance(10_000);

    expect(first.readyState).toBe(FakeWebSocket.CLOSED);
    expect(sockets()).toHaveLength(1);
  });

  it("calls the latest onUpdate for simulation_update messages only", async () => {
    const first = vi.fn();
    const second = vi.fn();
    const { rerender } = renderSocket("test-1", first);
    await flush();
    rerender({ testId: "test-1", onUpdate: second });

    act(() => {
      lastSocket().receive("not json");
      lastSocket().receive({ type: "other", data: { id: 1 } });
      lastSocket().receive({ type: "simulation_update", data: { id: 2 } });
    });

    expect(first).not.toHaveBeenCalled();
    expect(second).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledWith({ id: 2 });
  });
});
