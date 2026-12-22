import React, { useContext } from "react";
import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({ user: null }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ authenticated: true, user: state.user }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: { auth: { me: "/accounts/user-info/" } },
}));
vi.mock("src/utils/recaptchaService", () => ({ getRecaptchaToken: vi.fn() }));
vi.mock("src/config-global", () => ({ HOST_API: "http://localhost:8100" }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/logger", () => ({
  default: {
    debug: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
    addBreadcrumb: vi.fn(),
  },
}));

import { enqueueSnackbar } from "notistack";
import logger from "src/utils/logger";
import {
  ACCOUNT_SWITCHED_CLOSE_CODE,
  ACCOUNT_SWITCHED_CLOSE_REASON,
  ACCOUNT_SWITCHED_MESSAGE,
} from "./socket-auth";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import { WebSocketContext, WebSocketProvider } from "./use-socket";

const sockets = [];
const ticketMeta = new Map();
const ticketOf = (socket) =>
  ticketMeta.get(new URL(socket.url).searchParams.get("ticket"));
// The credential travels to ws-ticket in Authorization, never in the WS URL.
const tokenOf = (socket) => ticketOf(socket)?.token ?? null;
const orgOf = (socket) => ticketOf(socket)?.query?.organization_id ?? null;
const flushSocket = () =>
  act(async () => {
    if (vi.isFakeTimers()) {
      await vi.advanceTimersByTimeAsync(0);
    } else {
      await new Promise((resolve) => setTimeout(resolve, 0));
    }
  });
class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  static CLOSING = 2;
  static CLOSED = 3;
  constructor(url, protocols) {
    this.url = url;
    this.protocols = protocols;
    this.readyState = Socket.OPEN;
    this.listeners = {};
    this.close = vi.fn(() => {
      this.readyState = Socket.CLOSED;
    });
    sockets.push(this);
  }
  addEventListener(type, listener) {
    this.listeners[type] = listener;
  }
  removeEventListener(type) {
    delete this.listeners[type];
  }
  emit(type, event = {}) {
    if (type === "close" || type === "error") this.readyState = Socket.CLOSED;
    this.listeners[type]?.(event);
  }
}

beforeEach(() => {
  sockets.length = 0;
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
  state.user = {
    accessToken: "synthetic-token",
    organization: { id: "00000000-0000-4000-8000-000000000001" },
  };
  // The signed-in tab knows its account, so its sockets open at once.
  sessionStorage.setItem(SS_KEY_USER_ID, "synthetic-user");
  vi.stubGlobal("WebSocket", Socket);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  vi.clearAllMocks();
  sessionStorage.clear();
});

const context = { current: null };
function CaptureContext() {
  context.current = useContext(WebSocketContext);
  return null;
}
const tree = () => (
  <WebSocketProvider>
    <CaptureContext />
  </WebSocketProvider>
);
const waitLongerThanEveryBackoff = () =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(10 * 60 * 1000);
  });

it("binds the socket to user-info's selected organization and reconnects on change", async () => {
  const { rerender } = render(
    <WebSocketProvider>
      <div />
    </WebSocketProvider>,
  );
  await flushSocket();
  expect(sockets).toHaveLength(1);
  expect(orgOf(sockets[0])).toBe(state.user.organization.id);
  const old = sockets[0];
  act(() => {
    state.user = {
      ...state.user,
      organization: { id: "00000000-0000-4000-8000-000000000002" },
    };
    rerender(
      <WebSocketProvider>
        <div />
      </WebSocketProvider>,
    );
  });
  await flushSocket();
  expect(old.close).toHaveBeenCalled();
  expect(sockets).toHaveLength(2);
  expect(orgOf(sockets[1])).toBe(state.user.organization.id);
});

it.each([4001, 4002, 4003])(
  "does not reconnect after the server closes with authorization code %i",
  async (code) => {
    vi.useFakeTimers();
    render(tree());
    await flushSocket();
    expect(sockets).toHaveLength(1);
    act(() => {
      sockets[0].emit("open");
      sockets[0].emit("close", { code });
    });
    await waitLongerThanEveryBackoff();
    // Heartbeat, a component send and a network change must not retry either.
    act(() => {
      expect(context.current.sendMessage({ type: "subscribe" })).toBe(false);
      window.dispatchEvent(new Event("online"));
    });
    await waitLongerThanEveryBackoff();
    expect(sockets).toHaveLength(1);
    expect(logger.error).not.toHaveBeenCalled();
  },
);

it("opens a fresh socket when the refused credential is replaced", async () => {
  vi.useFakeTimers();
  const { rerender } = render(tree());
  await flushSocket();
  act(() => {
    sockets[0].emit("open");
    sockets[0].emit("close", { code: 4002 });
  });
  await waitLongerThanEveryBackoff();
  expect(sockets).toHaveLength(1);
  act(() => {
    state.user = { ...state.user, accessToken: "synthetic-token-2" };
    rerender(tree());
  });
  await flushSocket();
  expect(sockets).toHaveLength(2);
  expect(tokenOf(sockets[1])).toBe(
    "synthetic-token-2",
  );
});

it("does not open a socket for a session without an organization", async () => {
  vi.useFakeTimers();
  state.user = {
    accessToken: "synthetic-token",
    organization: null,
    requires_org_setup: true,
  };
  render(tree());
  await flushSocket();
  await waitLongerThanEveryBackoff();
  expect(sockets).toHaveLength(0);
});

it("still reconnects after an abnormal drop of an open socket", async () => {
  vi.useFakeTimers();
  render(tree());
  await flushSocket();
  act(() => {
    sockets[0].emit("open");
    sockets[0].emit("error");
    sockets[0].emit("close", { code: 1006 });
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5000);
  });
  expect(sockets).toHaveLength(2);
});

it("backs off while the server cannot complete authentication", async () => {
  vi.useFakeTimers();
  render(tree());
  await flushSocket();
  // Each handshake is accepted and then closed with 1011 while the backend
  // cannot reach its database or cache; the credential was never refused.
  const failHandshake = () =>
    act(() => {
      sockets.at(-1).emit("open");
      sockets.at(-1).emit("close", { code: 1011 });
    });
  const waitFor = (ms) =>
    act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });

  failHandshake();
  await waitFor(5000);
  expect(sockets).toHaveLength(2);
  expect(tokenOf(sockets[1])).toBe(
    "synthetic-token",
  );
  failHandshake();
  await waitFor(9999);
  expect(sockets).toHaveLength(2);
  await waitFor(1);
  expect(sockets).toHaveLength(3);
  failHandshake();
  await waitFor(19999);
  expect(sockets).toHaveLength(3);
  await waitFor(1);
  expect(sockets).toHaveLength(4);

  // Once authentication succeeds and stays open past the stability window,
  // the backoff starts again from the beginning.
  act(() => {
    sockets[3].emit("open");
    sockets[3].emit("message", { data: JSON.stringify({ type: "pong" }) });
  });
  await waitFor(5000);
  act(() => {
    sockets[3].emit("close", { code: 1000 });
  });
  await waitFor(5000);
  expect(sockets).toHaveLength(5);
});

const failHandshake = () =>
  act(() => {
    sockets.at(-1).emit("open");
    sockets.at(-1).emit("close", { code: 1011 });
  });
const waitFor = (ms) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
// Fail handshakes with 1011 until the retry budget is spent.
const spendTheRetryBudget = async () => {
  for (let i = 0; i < 10; i += 1) {
    failHandshake();
    await waitFor(30000);
  }
  // The first socket plus MAX_RECONNECT_ATTEMPTS (10) retries.
  expect(sockets).toHaveLength(11);
};

it("keeps retrying unavailable authentication slowly after the reconnect limit", async () => {
  vi.useFakeTimers();
  render(tree());
  await flushSocket();
  await spendTheRetryBudget();

  // An outage longer than the whole backoff does not end the retries.
  for (let expected = 12; expected <= 16; expected += 1) {
    failHandshake();
    await waitFor(59999);
    expect(sockets).toHaveLength(expected - 1);
    await waitFor(1);
    expect(sockets).toHaveLength(expected);
  }
  expect(tokenOf(sockets.at(-1))).toBe(
    "synthetic-token",
  );

  // Once the server authenticates the socket and it stays open past the
  // stability window, a later drop backs off from the start again.
  act(() => {
    sockets.at(-1).emit("open");
    sockets.at(-1).emit("message", { data: JSON.stringify({ type: "pong" }) });
  });
  await waitFor(5000);
  act(() => {
    sockets.at(-1).emit("close", { code: 1000 });
  });
  await waitFor(5000);
  expect(sockets).toHaveLength(17);
});

it.each([4001, 4003])(
  "stops the slow retries when the server refuses the credential with %i",
  async (code) => {
    vi.useFakeTimers();
    render(tree());
    await flushSocket();
    await spendTheRetryBudget();
    failHandshake();
    await waitFor(60000);
    expect(sockets).toHaveLength(12);
    act(() => {
      sockets.at(-1).emit("open");
      sockets.at(-1).emit("close", { code });
    });
    await waitLongerThanEveryBackoff();
    expect(sockets).toHaveLength(12);
  },
);

it("returns to the retry limit when a later failure is not 1011", async () => {
  vi.useFakeTimers();
  render(tree());
  await flushSocket();
  await spendTheRetryBudget();
  failHandshake();
  await waitFor(60000);
  expect(sockets).toHaveLength(12);
  // The server is now unreachable: the handshake fails without a 1011.
  act(() => {
    sockets.at(-1).emit("error");
    sockets.at(-1).emit("close", { code: 1006 });
  });
  await waitLongerThanEveryBackoff();
  expect(sockets).toHaveLength(12);
});

it("still stops at the reconnect limit when authentication is not the cause", async () => {
  vi.useFakeTimers();
  render(tree());
  await flushSocket();
  act(() => {
    sockets[0].emit("open");
    sockets[0].emit("message", { data: JSON.stringify({ type: "pong" }) });
  });
  for (let i = 0; i < 20; i += 1) {
    act(() => {
      sockets.at(-1).emit("error");
      sockets.at(-1).emit("close", { code: 1006 });
    });
    await waitFor(30000);
  }
  // The first socket plus MAX_RECONNECT_ATTEMPTS (10) retries.
  expect(sockets).toHaveLength(11);
  await waitLongerThanEveryBackoff();
  expect(sockets).toHaveLength(11);
});

it("does not retry a credential the server refused after an outage", async () => {
  vi.useFakeTimers();
  render(tree());
  await flushSocket();
  act(() => {
    sockets[0].emit("open");
    sockets[0].emit("close", { code: 1011 });
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5000);
  });
  expect(sockets).toHaveLength(2);
  act(() => {
    sockets[1].emit("open");
    sockets[1].emit("close", { code: 4003 });
  });
  await waitLongerThanEveryBackoff();
  expect(sockets).toHaveLength(2);
});

it("starts a new backoff when an authenticated socket later closes with 1011", async () => {
  vi.useFakeTimers();
  render(tree());
  await flushSocket();
  for (let i = 0; i < 3; i += 1) {
    act(() => {
      sockets.at(-1).emit("open");
      sockets.at(-1).emit("close", { code: 1011 });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30000);
    });
  }
  expect(sockets).toHaveLength(4);

  // This socket authenticates, receives frames, and stays open past the
  // stability window before the server closes it.
  act(() => {
    sockets[3].emit("open");
    sockets[3].emit("message", { data: JSON.stringify({ type: "pong" }) });
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5000);
  });
  act(() => {
    sockets[3].emit("close", { code: 1011 });
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5000);
  });
  expect(sockets).toHaveLength(5);
});

it("gives a replaced credential the full retry budget during an outage", async () => {
  vi.useFakeTimers();
  const { rerender } = render(tree());
  await flushSocket();
  await spendTheRetryBudget();
  // The spent budget leaves a slow retry scheduled.
  failHandshake();
  expect(vi.getTimerCount()).toBe(1);

  act(() => {
    state.user = { ...state.user, accessToken: "synthetic-token-2" };
    rerender(tree());
  });
  await flushSocket();
  expect(sockets).toHaveLength(12);
  failHandshake();
  await waitFor(5000);
  expect(sockets).toHaveLength(13);
  failHandshake();
  await waitFor(10000);
  expect(sockets).toHaveLength(14);
  // The old credential's slow retry does not replace the new socket.
  await waitLongerThanEveryBackoff();
  expect(sockets).toHaveLength(14);
  expect(sockets[13].close).not.toHaveBeenCalled();
  expect(
    sockets.slice(11).map((s) => tokenOf(s)),
  ).toEqual(Array(3).fill("synthetic-token-2"));
});

it("shows the reload message on a 4001 account_switched close and stays silent on plain 4001", async () => {
  render(tree());
  await flushSocket();

  act(() => {
    sockets[0].emit("close", {
      code: ACCOUNT_SWITCHED_CLOSE_CODE,
      reason: ACCOUNT_SWITCHED_CLOSE_REASON,
    });
  });

  expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
  expect(enqueueSnackbar).toHaveBeenCalledWith(ACCOUNT_SWITCHED_MESSAGE, {
    variant: "error",
    key: ACCOUNT_SWITCHED_CLOSE_REASON,
    preventDuplicate: true,
  });

  enqueueSnackbar.mockClear();
  cleanup();
  render(tree());
  await flushSocket();

  act(() => {
    sockets[sockets.length - 1].emit("close", { code: 4001 });
  });

  expect(enqueueSnackbar).not.toHaveBeenCalled();
});

it("does not reset reconnect limits when a short-lived socket receives a message before closing", async () => {
  vi.useFakeTimers();
  render(tree());
  await flushSocket();

  for (let i = 0; i < 10; i += 1) {
    act(() => {
      sockets.at(-1).emit("open");
      sockets.at(-1).emit("message", { data: JSON.stringify({ type: "pong" }) });
      sockets.at(-1).emit("close", { code: 1006 });
    });
    await waitFor(30000);
  }

  // Reconnect budget is exhausted despite each short-lived socket receiving a frame.
  const countAtLimit = sockets.length;
  act(() => {
    sockets.at(-1).emit("open");
    sockets.at(-1).emit("message", { data: JSON.stringify({ type: "pong" }) });
    sockets.at(-1).emit("close", { code: 1006 });
  });
  await waitFor(120000);
  expect(sockets).toHaveLength(countAtLimit);
});
