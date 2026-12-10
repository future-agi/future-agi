import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  auth: {
    user: { id: "u1", accessToken: "tok-1==", organization: { id: "org-1" } },
    authenticated: true,
  },
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => mocks.auth,
}));

vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test",
}));

vi.mock("src/utils/logger", () => ({
  default: {
    warn: vi.fn(),
    info: vi.fn(),
    error: vi.fn(),
  },
}));

class FakeWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  static instances: FakeWebSocket[] = [];

  url: string;
  protocols: string | string[] | undefined;
  readyState = FakeWebSocket.CONNECTING;
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  sent: string[] = [];

  constructor(url: string, protocols?: string | string[]) {
    this.url = url;
    this.protocols = protocols;
    FakeWebSocket.instances.push(this);
  }

  send(data: string) {
    this.sent.push(data);
  }

  close() {
    this.readyState = FakeWebSocket.CLOSED;
  }

  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.(new Event("open"));
  }

  emitMessage(payload: unknown) {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent);
  }

  emitClose(code: number) {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code } as CloseEvent);
  }
}

const { useEpochSocket, __resetEpochSocketForTests } = await import(
  "../useEpochSocket"
);

describe("useEpochSocket", () => {
  let originalWebSocket: typeof globalThis.WebSocket;

  beforeEach(() => {
    vi.useFakeTimers();
    originalWebSocket = globalThis.WebSocket;
    globalThis.WebSocket = FakeWebSocket as unknown as typeof WebSocket;
    FakeWebSocket.instances = [];
    localStorage.clear();
    sessionStorage.clear();
    mocks.auth = {
      user: { id: "u1", accessToken: "tok-1==", organization: { id: "org-1" } },
      authenticated: true,
    };
  });

  afterEach(() => {
    __resetEpochSocketForTests();
    globalThis.WebSocket = originalWebSocket;
    vi.useRealTimers();
    localStorage.clear();
    sessionStorage.clear();
  });

  it("opens one subprotocol-authenticated socket per tab and shares across hooks", () => {
    sessionStorage.setItem("workspaceId", "ws-1");
    const onEventA = vi.fn();
    const onEventB = vi.fn();

    const hookA = renderHook(() => useEpochSocket({ onEvent: onEventA }));
    const hookB = renderHook(() => useEpochSocket({ onEvent: onEventB }));

    expect(FakeWebSocket.instances).toHaveLength(1);
    const ws = FakeWebSocket.instances[0];
    expect(ws.url).toBe(
      "wss://api.example.test/ws/simulation-updates/?scope=epochs&workspace_id=ws-1&organization_id=org-1",
    );
    expect(ws.protocols).toEqual(["fi.auth.v1", "bearer.tok-1%3D%3D"]);
    expect(hookA.result.current.connected).toBe(false);

    act(() => ws.open());
    expect(hookA.result.current.connected).toBe(true);
    expect(hookB.result.current.connected).toBe(true);

    const frame = {
      type: "epoch_update",
      data: {
        event: "stage_changed",
        fix_run_id: "f1",
        environment_id: "e1",
        workspace_id: "ws-1",
        state: "running",
        stage: "diagnose",
        step: "diagnose",
      },
    };
    act(() => ws.emitMessage(frame));
    expect(onEventA).toHaveBeenCalledWith(frame);
    expect(onEventB).toHaveBeenCalledWith(frame);

    // Keepalive ping every 30s
    act(() => vi.advanceTimersByTime(30_000));
    expect(ws.sent).toEqual([JSON.stringify({ type: "ping" })]);

    // Unmounting A keeps socket open while B is subscribed; unmounting B closes it
    hookA.unmount();
    expect(ws.readyState).toBe(FakeWebSocket.OPEN);
    hookB.unmount();
    expect(ws.readyState).toBe(FakeWebSocket.CLOSED);
  });

  it("reconnects with backoff on transient drop and emits synthetic reconnected", () => {
    const onEvent = vi.fn();
    const { result } = renderHook(() => useEpochSocket({ onEvent }));
    expect(FakeWebSocket.instances).toHaveLength(1);

    act(() => FakeWebSocket.instances[0].open());
    expect(result.current.connected).toBe(true);

    act(() => FakeWebSocket.instances[0].emitClose(1006));
    expect(result.current.connected).toBe(false);

    act(() => vi.advanceTimersByTime(1000));
    expect(FakeWebSocket.instances).toHaveLength(2);

    act(() => FakeWebSocket.instances[1].open());
    expect(result.current.connected).toBe(true);
    expect(onEvent).toHaveBeenCalledWith({ type: "reconnected" });
  });

  it.each([4001, 4401, 4403, 1008])(
    "stops reconnecting on auth/policy close code %s",
    (code) => {
      renderHook(() => useEpochSocket());
      expect(FakeWebSocket.instances).toHaveLength(1);

      act(() => FakeWebSocket.instances[0].emitClose(code));
      act(() => vi.advanceTimersByTime(60_000));
      expect(FakeWebSocket.instances).toHaveLength(1);
    },
  );
});
