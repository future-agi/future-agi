import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";

const mocks = vi.hoisted(() => ({
  auth: {
    user: { id: "u1", accessToken: "tok-1==", organization: { id: "org-1" } },
    authenticated: true,
  },
  get: vi.fn(),
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => mocks.auth,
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

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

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

  emitClose(code: number, reason = "") {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code, reason } as CloseEvent);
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
    // The signed-in tab knows its account, so its socket opens at once.
    sessionStorage.setItem("currentUserId", "u1");
    sessionStorage.setItem("wsAuthUidSupported", "1");
    mocks.get.mockReset();
    vi.mocked(enqueueSnackbar).mockClear();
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
    expect(ws.protocols).toEqual([
      "fi.auth.v1",
      "bearer.tok-1%3D%3D",
      "uid.u1",
    ]);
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

    const envFrame = {
      type: "environment_update",
      data: {
        resource: "harness_job",
        organization_id: "org-1",
        job_id: "job-1",
        environment_id: "job-1",
        workspace_id: "ws-1",
        state: "completed",
      },
    };
    act(() => ws.emitMessage(envFrame));
    expect(onEventA).toHaveBeenCalledWith(envFrame);
    expect(onEventB).toHaveBeenCalledWith(envFrame);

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

  it("refreshes rejected token on 4003 via refreshRejectedSocketToken before reconnecting", async () => {
    localStorage.setItem("rememberMe", "true");
    localStorage.setItem("refreshToken", "refresh-1");
    localStorage.setItem("accessToken", "tok-1==");
    mocks.get.mockImplementation(async () => {
      localStorage.setItem("accessToken", "tok-2==");
      return { data: {} };
    });

    renderHook(() => useEpochSocket());
    expect(FakeWebSocket.instances).toHaveLength(1);

    await act(async () => {
      FakeWebSocket.instances[0].open();
      FakeWebSocket.instances[0].emitClose(4003);
    });
    expect(mocks.get).toHaveBeenCalledWith("/accounts/user-info/");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(FakeWebSocket.instances[1].protocols).toEqual([
      "fi.auth.v1",
      "bearer.tok-2%3D%3D",
      "uid.u1",
    ]);
  });

  it("stops reconnecting on 4003 when token cannot refresh or max rejections reached", async () => {
    // 1. No refresh token -> stops immediately after 4003
    localStorage.setItem("accessToken", "tok-1==");
    const hookA = renderHook(() => useEpochSocket());
    await act(async () => {
      FakeWebSocket.instances[0].open();
      FakeWebSocket.instances[0].emitClose(4003);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(FakeWebSocket.instances).toHaveLength(1);
    hookA.unmount();

    // 2. Repeated 4003 up to MAX_AUTH_FAILURES (3) stops permanently
    FakeWebSocket.instances = [];
    let n = 1;
    localStorage.setItem("rememberMe", "true");
    localStorage.setItem("refreshToken", "refresh-1");
    localStorage.setItem("accessToken", "tok-1==");
    mocks.get.mockImplementation(async () => {
      n += 1;
      localStorage.setItem("accessToken", `tok-${n}==`);
      return { data: {} };
    });
    renderHook(() => useEpochSocket());
    for (let i = 0; i < 3; i += 1) {
      const ws = FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
      await act(async () => {
        ws.open();
        ws.emitClose(4003);
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000);
      });
    }
    expect(FakeWebSocket.instances).toHaveLength(3);
  });

  it("scopes socket query and connection pool by environmentId and fixRunId when provided", () => {
    sessionStorage.setItem("workspaceId", "ws-1");
    const envA = renderHook(() =>
      useEpochSocket({ environmentId: "env-a", onEvent: vi.fn() }),
    );
    const envB = renderHook(() =>
      useEpochSocket({
        environmentId: "env-b",
        fixRunId: "fix-2",
        onEvent: vi.fn(),
      }),
    );

    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(FakeWebSocket.instances[0].url).toBe(
      "wss://api.example.test/ws/simulation-updates/?scope=epochs&workspace_id=ws-1&organization_id=org-1&environment_id=env-a",
    );
    expect(FakeWebSocket.instances[1].url).toBe(
      "wss://api.example.test/ws/simulation-updates/?scope=epochs&workspace_id=ws-1&organization_id=org-1&environment_id=env-b&fix_run_id=fix-2",
    );

    envA.unmount();
    envB.unmount();
  });

  it("shows the reload message on a 4001 account_switched close and stays silent on plain 4001", () => {
    const { unmount } = renderHook(() => useEpochSocket());
    const ws = FakeWebSocket.instances[0];

    act(() => {
      ws.emitClose(4001, "account_switched");
    });

    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Another account signed in from a different tab. Reload this page to continue.",
      {
        variant: "error",
        key: "account_switched",
        preventDuplicate: true,
      },
    );
    unmount();
    __resetEpochSocketForTests();
    vi.mocked(enqueueSnackbar).mockClear();

    const second = renderHook(() => useEpochSocket());
    act(() => {
      FakeWebSocket.instances[1].emitClose(4001);
    });
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    second.unmount();
  });
});
