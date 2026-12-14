import React from "react";
import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({ user: null, authenticated: true }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({
    authenticated: state.authenticated,
    user: state.user,
  }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: { auth: { me: "/accounts/user-info/" } },
}));
vi.mock("src/utils/recaptchaService", () => ({ getRecaptchaToken: vi.fn() }));
vi.mock("src/config-global", () => ({ HOST_API: "http://localhost:8100" }));
vi.mock("src/utils/logger", () => ({
  default: {
    debug: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
    addBreadcrumb: vi.fn(),
  },
}));

import { WebSocketProvider } from "../use-socket";

const sockets = [];
class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  static CLOSING = 2;
  static CLOSED = 3;
  constructor(url) {
    this.url = url;
    this.readyState = Socket.CONNECTING;
    this.listeners = {};
    this.close = vi.fn(() => {
      this.readyState = Socket.CLOSED;
    });
    this.send = vi.fn();
    sockets.push(this);
  }
  addEventListener(type, listener) {
    this.listeners[type] = listener;
  }
  removeEventListener(type) {
    delete this.listeners[type];
  }
}

const ORG_ID = "00000000-0000-4000-8000-000000000001";
const userWith = (extra = {}) => ({
  accessToken: "synthetic-token",
  organization: { id: ORG_ID },
  ...extra,
});
const tree = () => (
  <WebSocketProvider>
    <div />
  </WebSocketProvider>
);
const waitLongerThanEveryBackoff = () =>
  act(() => {
    vi.advanceTimersByTime(10 * 60 * 1000);
  });

beforeEach(() => {
  sockets.length = 0;
  state.authenticated = true;
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", Socket);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe("WebSocketProvider while the organization is waitlisted", () => {
  it.each(["waitlisted", "priority_review"])(
    "opens no socket for waitlist_status %s, even after heartbeats and going online",
    (status) => {
      state.user = userWith({ waitlist_status: status });
      render(tree());
      act(() => {
        window.dispatchEvent(new Event("online"));
      });
      waitLongerThanEveryBackoff();
      expect(sockets).toHaveLength(0);
    },
  );

  it("opens the socket once access is granted", () => {
    state.user = userWith({ waitlist_status: "waitlisted" });
    const { rerender } = render(tree());
    expect(sockets).toHaveLength(0);

    act(() => {
      state.user = userWith({ waitlist_status: "granted" });
      rerender(tree());
    });
    expect(sockets).toHaveLength(1);
    expect(new URL(sockets[0].url).pathname).toBe("/ws/connect/");
    expect(new URL(sockets[0].url).searchParams.get("organization_id")).toBe(
      ORG_ID,
    );
  });

  it("closes an open socket when the organization becomes gated", () => {
    state.user = userWith({ waitlist_status: "granted" });
    const { rerender } = render(tree());
    expect(sockets).toHaveLength(1);

    act(() => {
      state.user = userWith({ waitlist_status: "waitlisted" });
      rerender(tree());
    });
    expect(sockets[0].close).toHaveBeenCalled();
    waitLongerThanEveryBackoff();
    expect(sockets).toHaveLength(1);
  });

  it.each([undefined, null, "granted", "unknown"])(
    "opens the socket as before for waitlist_status %s",
    (status) => {
      state.user = userWith(
        status === undefined ? {} : { waitlist_status: status },
      );
      render(tree());
      expect(sockets).toHaveLength(1);
    },
  );
});
