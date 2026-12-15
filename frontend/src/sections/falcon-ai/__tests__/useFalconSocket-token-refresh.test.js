import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  auth: { user: null },
  workspaceId: "ws-1",
  get: vi.fn(),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mocks.auth,
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: mocks.workspaceId }),
}));

vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test",
  CURRENT_ENVIRONMENT: "local",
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

import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import { useFalconSocket } from "../hooks/useFalconSocket";
import useFalconStore from "../store/useFalconStore";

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
    this.sent = [];
    this.createdAt = Date.now();
    FakeWebSocket.instances.push(this);
  }

  send(data) {
    this.sent.push(data);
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

  // The server accepts the handshake, then rejects the token.
  acceptThenReject() {
    this.open();
    this.closeWith(4003);
  }
}

const sockets = () => FakeWebSocket.instances;
const lastSocket = () => sockets()[sockets().length - 1];
const ticketMeta = new Map();
const ticketOf = (socket) => {
  const ticket = new URL(socket.url).searchParams.get("ticket");
  return ticketMeta.get(ticket);
};
const tokenOf = (socket) => ticketOf(socket)?.token ?? null;
const flushMicrotasks = () =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });

const signIn = (contextToken) => {
  mocks.auth = { user: { id: "u1", accessToken: contextToken } };
};

// Each refresh stores a new token, like the REST client's 401 interceptor.
const refreshStoresNewTokens = () => {
  let n = 1;
  mocks.get.mockImplementation(async () => {
    n += 1;
    localStorage.setItem("accessToken", `token-${n}`);
    return { data: {} };
  });
};

describe("useFalconSocket token handling", () => {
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
    mocks.workspaceId = "ws-1";
    useFalconStore.getState().resetAll();
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem("rememberMe", "true");
    localStorage.setItem("refreshToken", "refresh-1");
    // The signed-in tab knows its account, so its sockets open at once.
    sessionStorage.setItem(SS_KEY_USER_ID, "u1");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    globalThis.WebSocket = originalWebSocket;
    vi.useRealTimers();
    localStorage.clear();
    sessionStorage.clear();
  });

  it("connects with the stored token the REST client refreshed, not the stale context token", async () => {
    signIn("stale-context-token");
    localStorage.setItem("accessToken", "refreshed-token");

    renderHook(() => useFalconSocket());
    await flushMicrotasks();

    expect(sockets()).toHaveLength(1);
    expect(lastSocket().url).toMatch(
      /^wss:\/\/api\.example\.test\/ws\/falcon-ai\/\?ticket=[A-Za-z0-9_-]{43}$/,
    );
    expect(ticketOf(lastSocket())).toEqual({
      token: "refreshed-token",
      query: { workspace_id: "ws-1" },
    });
  });

  it("refreshes the token before reconnecting after a 4003 rejection", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    refreshStoresNewTokens();

    renderHook(() => useFalconSocket());
    await flushMicrotasks();
    expect(tokenOf(lastSocket())).toBe("token-1");

    await act(async () => {
      lastSocket().acceptThenReject();
    });
    expect(mocks.get).toHaveBeenCalledWith("/accounts/user-info/");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(60000);
    });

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
    renderHook(() => useFalconSocket());
    await flushMicrotasks();
    await act(async () => lastSocket().acceptThenReject());
    for (const [attempt, delay] of [1000, 2000, 4000].entries()) {
      await act(async () => vi.advanceTimersByTimeAsync(delay - 1));
      expect(mocks.get).toHaveBeenCalledTimes(attempt + 1);
      await act(async () => vi.advanceTimersByTimeAsync(1));
      expect(mocks.get).toHaveBeenCalledTimes(attempt + 2);
      expect(sockets()).toHaveLength(1);
    }
    await act(async () => vi.advanceTimersByTimeAsync(60000));
    expect(sockets()).toHaveLength(2);
    expect(tokenOf(lastSocket())).toBe("token-2");
  });

  it("stops when refresh definitively refuses the credential", async () => {
    signIn("token-1");
    mocks.get.mockRejectedValue({ statusCode: 401 });
    renderHook(() => useFalconSocket());
    await flushMicrotasks();
    await act(async () => lastSocket().acceptThenReject());
    await act(async () => vi.advanceTimersByTimeAsync(120000));
    expect(mocks.get).toHaveBeenCalledTimes(1);
    expect(sockets()).toHaveLength(1);
  });

  it("backs off across immediate post-open server closes until a server frame arrives", async () => {
    signIn("token-1");
    renderHook(() => useFalconSocket());
    await flushMicrotasks();
    for (const [i, delay] of [1000, 2000, 4000].entries()) {
      lastSocket().open();
      lastSocket().closeWith(1011);
      await act(async () => vi.advanceTimersByTimeAsync(delay - 1));
      expect(sockets()).toHaveLength(i + 1);
      await act(async () => vi.advanceTimersByTimeAsync(1));
      expect(sockets()).toHaveLength(i + 2);
    }
    lastSocket().open();
    lastSocket().onmessage({ data: JSON.stringify({ type: "pong" }) });
    lastSocket().closeWith(1011);
    await act(async () => vi.advanceTimersByTimeAsync(1000));
    expect(sockets()).toHaveLength(5);
  });

  it("keeps the back-off on the upgrade-required notice but resets it on a normal frame", async () => {
    signIn("token-1");
    renderHook(() => useFalconSocket());
    await flushMicrotasks();
    for (const [i, delay] of [1000, 2000].entries()) {
      lastSocket().open();
      lastSocket().closeWith(1011);
      await act(async () => vi.advanceTimersByTimeAsync(delay));
      expect(sockets()).toHaveLength(i + 2);
    }

    // The notice arrives, but the close code is lost on the way.
    lastSocket().open();
    lastSocket().onmessage({
      data: JSON.stringify({
        error: "Not available on OSS. Upgrade your plan.",
        upgrade_required: true,
        feature: "falcon_ai",
      }),
    });
    lastSocket().closeWith(1006);
    await act(async () => vi.advanceTimersByTimeAsync(3999));
    expect(sockets()).toHaveLength(3);
    await act(async () => vi.advanceTimersByTimeAsync(1));
    expect(sockets()).toHaveLength(4);

    lastSocket().open();
    lastSocket().onmessage({ data: JSON.stringify({ type: "pong" }) });
    lastSocket().closeWith(1006);
    await act(async () => vi.advanceTimersByTimeAsync(999));
    expect(sockets()).toHaveLength(4);
    await act(async () => vi.advanceTimersByTimeAsync(1));
    expect(sockets()).toHaveLength(5);
  });

  it("keeps the rejection budget on the upgrade-required notice", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    refreshStoresNewTokens();

    renderHook(() => useFalconSocket());
    await flushMicrotasks();
    for (let i = 0; i < 2; i += 1) {
      await act(async () => lastSocket().acceptThenReject());
      await act(async () => vi.advanceTimersByTimeAsync(60000));
    }
    expect(sockets()).toHaveLength(3);

    // Not a real server sequence; it shows the notice keeps the count.
    await act(async () => {
      lastSocket().open();
      lastSocket().onmessage({
        data: JSON.stringify({
          error: "Not available on OSS. Upgrade your plan.",
          upgrade_required: true,
          feature: "falcon_ai",
        }),
      });
      lastSocket().closeWith(4003);
    });
    await act(async () => vi.advanceTimersByTimeAsync(120000));

    expect(sockets()).toHaveLength(3);
  });

  it("backs off between repeated 4003 rejections and then stops reconnecting", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    refreshStoresNewTokens();

    renderHook(() => useFalconSocket());
    await flushMicrotasks();

    // Reject every socket the hook opens over a long window.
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
  });

  it("stops after a rejection when there is no refresh token to use", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    localStorage.removeItem("refreshToken");

    renderHook(() => useFalconSocket());
    await flushMicrotasks();
    await act(async () => {
      lastSocket().acceptThenReject();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(120000);
    });

    expect(mocks.get).not.toHaveBeenCalled();
    expect(sockets()).toHaveLength(1);
  });

  it("resets the rejection budget once the server answers", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");
    refreshStoresNewTokens();

    renderHook(() => useFalconSocket());
    await flushMicrotasks();
    for (let i = 0; i < 2; i += 1) {
      await act(async () => {
        lastSocket().acceptThenReject();
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60000);
      });
    }

    // This socket is accepted for real: the server answers a frame.
    const good = lastSocket();
    await act(async () => {
      good.open();
      good.onmessage({ data: JSON.stringify({ type: "pong" }) });
    });
    const before = sockets().length;

    // A later rejection gets the full budget again.
    await act(async () => {
      good.closeWith(4003);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60000);
    });

    expect(sockets().length).toBe(before + 1);
  });

  it("still reconnects after an ordinary close, without a token refresh", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");

    renderHook(() => useFalconSocket());
    await flushMicrotasks();
    await act(async () => {
      lastSocket().open();
      lastSocket().closeWith(1006);
    });
    // The REST client refreshed the token while the socket was down.
    localStorage.setItem("accessToken", "token-2");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });

    expect(mocks.get).not.toHaveBeenCalled();
    expect(sockets()).toHaveLength(2);
    expect(tokenOf(lastSocket())).toBe("token-2");
  });

  it("still does not retry on the other auth close codes", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");

    renderHook(() => useFalconSocket());
    await flushMicrotasks();
    await act(async () => {
      lastSocket().open();
      lastSocket().closeWith(4001);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(120000);
    });

    expect(mocks.get).not.toHaveBeenCalled();
    expect(sockets()).toHaveLength(1);
  });

  it.each([4002, 4402, 4403, 4404])(
    "does not reconnect after the server refuses the connection with %i",
    async (code) => {
      signIn("token-1");
      localStorage.setItem("accessToken", "token-1");

      renderHook(() => useFalconSocket());
      await flushMicrotasks();
      await act(async () => {
        lastSocket().open();
        lastSocket().closeWith(code);
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(120000);
      });

      expect(mocks.get).not.toHaveBeenCalled();
      expect(sockets()).toHaveLength(1);
    },
  );

  it("does not loop on the upgrade-required frame that precedes 4402", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");

    renderHook(() => useFalconSocket());
    await flushMicrotasks();
    // 4402 is a refusal: the hook stops instead of reconnecting.
    await act(async () => {
      lastSocket().open();
      lastSocket().onmessage({
        data: JSON.stringify({
          error: "Not available on OSS. Upgrade your plan.",
          upgrade_required: true,
          feature: "falcon_ai",
        }),
      });
      lastSocket().closeWith(4402);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(120000);
    });

    expect(sockets()).toHaveLength(1);
  });

  it("backs off exponentially up to a cap while the handshake keeps failing", async () => {
    signIn("token-1");
    localStorage.setItem("accessToken", "token-1");

    renderHook(() => useFalconSocket());
    await flushMicrotasks();
    // A rejected handshake never opens and reaches the page as 1006.
    const delays = [1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000];
    for (const [i, delay] of delays.entries()) {
      await act(async () => {
        lastSocket().closeWith(1006);
      });
      await act(async () => vi.advanceTimersByTimeAsync(delay - 1));
      expect(sockets()).toHaveLength(i + 1);
      await act(async () => vi.advanceTimersByTimeAsync(1));
      expect(sockets()).toHaveLength(i + 2);
    }
    expect(mocks.get).not.toHaveBeenCalled();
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

    const view = renderHook(() => useFalconSocket());
    await flushMicrotasks();
    await act(async () => {
      lastSocket().acceptThenReject();
    });
    expect(mocks.get).toHaveBeenCalledTimes(1);

    view.unmount();
    await act(async () => {
      finishRefresh();
      await vi.advanceTimersByTimeAsync(60000);
    });

    expect(sockets()).toHaveLength(1);
  });

  it("does not let a stale token refresh reconnect after a newer socket's auth close", async () => {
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

    const view = renderHook(() => useFalconSocket());
    await flushMicrotasks();
    await act(async () => {
      lastSocket().acceptThenReject();
    });
    expect(mocks.get).toHaveBeenCalledTimes(1);

    // The workspace changes while the refresh is in flight, so the hook
    // opens a replacement socket, which the server then closes for good.
    mocks.workspaceId = "ws-2";
    view.rerender();
    await flushMicrotasks();
    expect(sockets()).toHaveLength(2);
    expect(ticketOf(lastSocket())?.query?.workspace_id).toBe("ws-2");
    await act(async () => {
      lastSocket().open();
      lastSocket().closeWith(4001);
    });

    // The first socket's refresh finishes afterwards and must not reconnect.
    await act(async () => {
      finishRefresh();
      await vi.advanceTimersByTimeAsync(120000);
    });

    expect(sockets()).toHaveLength(2);
  });
});
