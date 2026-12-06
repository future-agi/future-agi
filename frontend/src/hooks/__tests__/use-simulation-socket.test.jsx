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
  default: { get: mocks.get },
  endpoints: { auth: { me: "/accounts/user-info/" } },
}));

vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: vi.fn(),
}));

vi.mock("src/utils/logger", () => ({
  default: { debug: vi.fn(), warn: vi.fn(), error: vi.fn(), info: vi.fn() },
}));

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
    this.createdAt = Date.now();
    FakeWebSocket.instances.push(this);
  }

  close() {
    this.readyState = FakeWebSocket.CLOSED;
  }

  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  closeWith(code) {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code });
  }

  // A server frame, which only an accepted token receives.
  message(data) {
    this.onmessage?.({ data: JSON.stringify(data) });
  }

  // The server accepts the handshake, then rejects the token.
  acceptThenReject() {
    this.open();
    this.closeWith(4003);
  }
}

const sockets = () => FakeWebSocket.instances;
const lastSocket = () => sockets()[sockets().length - 1];

const signIn = (contextToken) => {
  mocks.auth = { user: { id: "u1", accessToken: contextToken } };
};

describe("useSimulationSocket handshake", () => {
  let originalWebSocket;

  beforeEach(() => {
    originalWebSocket = globalThis.WebSocket;
    globalThis.WebSocket = FakeWebSocket;
    FakeWebSocket.instances = [];
    localStorage.clear();
  });

  afterEach(() => {
    globalThis.WebSocket = originalWebSocket;
    localStorage.clear();
  });

  it("sends the token in the subprotocol offer and keeps test_id in the URL", () => {
    signIn("context-token");

    const { unmount } = renderHook(() =>
      useSimulationSocket("test-1", vi.fn()),
    );

    expect(FakeWebSocket.instances).toHaveLength(1);
    const url = new URL(lastSocket().url);
    expect(url.origin).toBe("wss://api.example.test");
    expect(url.pathname).toBe("/ws/simulation-updates/");
    expect(url.searchParams.get("test_id")).toBe("test-1");
    expect(url.searchParams.has("token")).toBe(false);
    expect(lastSocket().protocols).toEqual([
      "fi.auth.v1",
      "bearer.context-token",
    ]);
    unmount();
  });

  it("percent-encodes a padded token", () => {
    signIn("padded==");

    const { unmount } = renderHook(() =>
      useSimulationSocket("test-1", vi.fn()),
    );

    expect(lastSocket().protocols).toEqual([
      "fi.auth.v1",
      "bearer.padded%3D%3D",
    ]);
    expect(lastSocket().url).not.toContain("padded");
    unmount();
  });

  it("uses the stored token the REST client refreshed, not the stale context token", () => {
    signIn("stale-context-token");
    localStorage.setItem("accessToken", "refreshed-token");

    const { unmount } = renderHook(() =>
      useSimulationSocket("test-1", vi.fn()),
    );

    expect(lastSocket().protocols).toEqual([
      "fi.auth.v1",
      "bearer.refreshed-token",
    ]);
    unmount();
  });

  it("opens nothing without a token or a test id", () => {
    mocks.auth = { user: null };
    const first = renderHook(() => useSimulationSocket("test-1", vi.fn()));
    signIn("context-token");
    const second = renderHook(() => useSimulationSocket(undefined, vi.fn()));

    expect(FakeWebSocket.instances).toHaveLength(0);
    first.unmount();
    second.unmount();
  });
});

// Each refresh stores a new token, like the REST client's 401 interceptor.
const refreshStoresNewTokens = () => {
  let n = 1;
  mocks.get.mockImplementation(async () => {
    n += 1;
    localStorage.setItem("accessToken", `token-${n}`);
    return { data: {} };
  });
};

describe("useSimulationSocket close handling", () => {
  let originalWebSocket;

  beforeEach(() => {
    vi.useFakeTimers();
    originalWebSocket = globalThis.WebSocket;
    globalThis.WebSocket = FakeWebSocket;
    FakeWebSocket.instances = [];
    mocks.get.mockReset();
    localStorage.clear();
    localStorage.setItem("rememberMe", "true");
    localStorage.setItem("refreshToken", "refresh-1");
  });

  afterEach(() => {
    globalThis.WebSocket = originalWebSocket;
    vi.useRealTimers();
    localStorage.clear();
  });

  it("refreshes the token before reconnecting after a 4003 rejection", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    refreshStoresNewTokens();

    const { unmount } = renderHook(() =>
      useSimulationSocket("test-1", vi.fn()),
    );
    expect(lastSocket().protocols).toEqual(["fi.auth.v1", "bearer.token-1"]);

    await act(async () => {
      lastSocket().acceptThenReject();
    });
    expect(mocks.get).toHaveBeenCalledWith("/accounts/user-info/");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(60000);
    });

    expect(sockets()).toHaveLength(2);
    expect(lastSocket().protocols).toEqual(["fi.auth.v1", "bearer.token-2"]);
    unmount();
  });

  it("backs off between repeated 4003 rejections and then stops reconnecting", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    refreshStoresNewTokens();

    const { unmount } = renderHook(() =>
      useSimulationSocket("test-1", vi.fn()),
    );

    // Reject every socket the hook opens over a long window. Each socket is
    // accepted first, as the server does, so "open" must not reset the count.
    for (let i = 0; i < 60; i += 1) {
      const socket = lastSocket();
      if (socket.readyState === FakeWebSocket.CONNECTING) {
        await act(async () => {
          socket.acceptThenReject();
        });
      }
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
    }

    // Three attempts, then it gives up instead of reconnecting forever.
    expect(sockets()).toHaveLength(3);
    const gaps = sockets()
      .slice(1)
      .map((socket, i) => socket.createdAt - sockets()[i].createdAt);
    expect(gaps[1]).toBeGreaterThan(gaps[0]);
    unmount();
  });

  it("stops after a rejection when there is no refresh token to use", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    localStorage.removeItem("refreshToken");

    const { unmount } = renderHook(() =>
      useSimulationSocket("test-1", vi.fn()),
    );
    await act(async () => {
      lastSocket().acceptThenReject();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(120000);
    });

    expect(mocks.get).not.toHaveBeenCalled();
    expect(sockets()).toHaveLength(1);
    unmount();
  });

  // Reject the newest socket, then let the refresh and backoff run.
  const rejectLatest = async () => {
    await act(async () => {
      lastSocket().acceptThenReject();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60000);
    });
  };

  it("resets the token-rejection count when a server frame arrives", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    refreshStoresNewTokens();

    const { unmount } = renderHook(() =>
      useSimulationSocket("test-1", vi.fn()),
    );

    await rejectLatest();
    await rejectLatest();
    expect(sockets()).toHaveLength(3);

    // The third socket's token is accepted: the server sends a frame.
    await act(async () => {
      lastSocket().open();
      lastSocket().message({ type: "simulation_update", data: {} });
    });

    // Without the reset this third rejection would be the last allowed.
    await rejectLatest();
    await rejectLatest();
    expect(sockets()).toHaveLength(5);
    unmount();
  });

  it("gives a new test a fresh rejection budget after the old one ran out", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    refreshStoresNewTokens();

    const { rerender, unmount } = renderHook(
      ({ testId }) => useSimulationSocket(testId, vi.fn()),
      { initialProps: { testId: "test-1" } },
    );

    await rejectLatest();
    await rejectLatest();
    await rejectLatest();
    // Three rejections in a row: the hook stopped reconnecting.
    expect(sockets()).toHaveLength(3);

    // The cleanup of the old test resets the budget, so the new test opens.
    rerender({ testId: "test-2" });

    expect(sockets()).toHaveLength(4);
    expect(new URL(lastSocket().url).searchParams.get("test_id")).toBe(
      "test-2",
    );
    unmount();
  });

  it("still reconnects after an ordinary close, without a token refresh", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");

    const { unmount } = renderHook(() =>
      useSimulationSocket("test-1", vi.fn()),
    );
    await act(async () => {
      lastSocket().open();
      lastSocket().closeWith(1006);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(999);
    });
    expect(sockets()).toHaveLength(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });

    expect(mocks.get).not.toHaveBeenCalled();
    expect(sockets()).toHaveLength(2);
    unmount();
  });

  const openThenClose = async (code) => {
    await act(async () => {
      lastSocket().open();
      lastSocket().closeWith(code);
    });
  };

  const waitAndCount = async (ms) => {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
    return sockets().length;
  };

  it("keeps backing off when the server accepts only to close with 1011", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");

    const { unmount } = renderHook(() =>
      useSimulationSocket("test-1", vi.fn()),
    );

    // Opening is not a good connection: each 1011 doubles the wait.
    await openThenClose(1011);
    expect(await waitAndCount(1000)).toBe(2);
    await openThenClose(1011);
    expect(await waitAndCount(1999)).toBe(2);
    expect(await waitAndCount(1)).toBe(3);
    await openThenClose(1011);
    expect(await waitAndCount(3999)).toBe(3);
    expect(await waitAndCount(1)).toBe(4);

    expect(mocks.get).not.toHaveBeenCalled();
    unmount();
  });

  it("resets the back-off after a socket stays open", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");

    const { unmount } = renderHook(() =>
      useSimulationSocket("test-1", vi.fn()),
    );

    await openThenClose(1006);
    expect(await waitAndCount(1000)).toBe(2);
    await openThenClose(1006);
    expect(await waitAndCount(2000)).toBe(3);

    // This socket stays open for 10 s before it drops.
    await act(async () => {
      lastSocket().open();
    });
    await waitAndCount(10000);
    await act(async () => {
      lastSocket().closeWith(1006);
    });
    expect(await waitAndCount(999)).toBe(3);
    expect(await waitAndCount(1)).toBe(4);
    unmount();
  });
});
