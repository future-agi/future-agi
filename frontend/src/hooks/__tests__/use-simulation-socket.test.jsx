import { renderHook } from "@testing-library/react";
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
  default: { get: vi.fn() },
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
    FakeWebSocket.instances.push(this);
  }

  close() {
    this.readyState = FakeWebSocket.CLOSED;
  }
}

const lastSocket = () =>
  FakeWebSocket.instances[FakeWebSocket.instances.length - 1];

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
