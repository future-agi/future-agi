import type { ReactNode } from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  auth: {
    user: { id: "u1", accessToken: "tok-1==", organization: { id: "org-1" } },
    authenticated: true,
  },
  getHarnessJob: vi.fn(),
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => mocks.auth,
}));

vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test",
  CURRENT_ENVIRONMENT: "local",
}));

vi.mock("src/api/harness/harness", () => ({
  getHarnessJob: mocks.getHarnessJob,
  harnessIdempotencyKey: () => "progress-1",
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: async () => ({ data: {} }),
    post: async () => ({ data: {} }),
  },
}));

vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  useAgentDefinitionVersions: () => ({}),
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

  constructor(url: string, protocols?: string | string[]) {
    this.url = url;
    this.protocols = protocols;
    FakeWebSocket.instances.push(this);
  }

  send() {}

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

const { __resetEpochSocketForTests } = await import("../useEpochSocket");
const {
  ENVIRONMENT_UPDATE_RESOURCE,
  MAX_FALLBACK_POLL_MS,
  MIN_FALLBACK_POLL_MS,
  backedOffPollMs,
  createBackoffTracker,
  useEnvironmentStatusSocket,
} = await import("../useEnvironmentStatusSocket");
const { useHarnessJob } = await import(
  "src/api/simulate-environments/environment"
);

function setVisibility(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    value: state,
  });
  document.dispatchEvent(new Event("visibilitychange"));
}

describe("useEnvironmentStatusSocket helpers", () => {
  it("enforces the 5s minimum floor and backs off exponentially to maxMs", () => {
    expect(backedOffPollMs(1000, 0)).toBe(MIN_FALLBACK_POLL_MS);
    expect(backedOffPollMs(5000, 0)).toBe(5000);
    expect(backedOffPollMs(5000, 1)).toBe(10000);
    expect(backedOffPollMs(5000, 2)).toBe(20000);
    expect(backedOffPollMs(5000, 3)).toBe(MAX_FALLBACK_POLL_MS);
    expect(backedOffPollMs(5000, 8)).toBe(MAX_FALLBACK_POLL_MS);
    expect(backedOffPollMs(35000, 0, 30000)).toBe(35000);
  });

  it("backs off on unchanged query updates, ignores requestedAt, and resets on change", () => {
    const tracker = createBackoffTracker();
    expect(
      tracker.nextDelay({
        state: {
          dataUpdateCount: 1,
          data: { status: "running", requestedAt: 100 },
        },
      }),
    ).toBe(5000);
    expect(
      tracker.nextDelay({
        state: {
          dataUpdateCount: 2,
          data: { status: "running", requestedAt: 200 },
        },
      }),
    ).toBe(10000);
    expect(
      tracker.nextDelay({
        state: {
          dataUpdateCount: 3,
          data: { status: "running", requestedAt: 300 },
        },
      }),
    ).toBe(20000);
    expect(
      tracker.nextDelay({
        state: {
          dataUpdateCount: 4,
          data: { status: "running", requestedAt: 400 },
        },
      }),
    ).toBe(30000);
    expect(
      tracker.nextDelay({
        state: {
          dataUpdateCount: 5,
          data: { status: "evaluating", requestedAt: 500 },
        },
      }),
    ).toBe(5000);
  });
});

describe("useEnvironmentStatusSocket", () => {
  let originalWebSocket: typeof globalThis.WebSocket;

  beforeEach(() => {
    vi.useFakeTimers();
    originalWebSocket = globalThis.WebSocket;
    globalThis.WebSocket = FakeWebSocket as unknown as typeof WebSocket;
    FakeWebSocket.instances = [];
    localStorage.clear();
    sessionStorage.clear();
    sessionStorage.setItem("currentUserId", "u1");
    sessionStorage.setItem("workspaceId", "ws-1");
    setVisibility("visible");
    mocks.getHarnessJob.mockReset();
    mocks.auth = {
      user: { id: "u1", accessToken: "tok-1==", organization: { id: "org-1" } },
      authenticated: true,
    };
  });

  afterEach(() => {
    __resetEpochSocketForTests();
    setVisibility("visible");
    globalThis.WebSocket = originalWebSocket;
    vi.useRealTimers();
    localStorage.clear();
    sessionStorage.clear();
  });

  it("keeps polling when only the organization socket opens", () => {
    sessionStorage.removeItem("workspaceId");
    const { result } = renderHook(() => useEnvironmentStatusSocket());
    act(() => FakeWebSocket.instances[0].open());
    expect(result.current.connected).toBe(false);
    expect(
      result.current.fallbackRefetchInterval(undefined, { active: true }),
    ).toBe(MIN_FALLBACK_POLL_MS);
  });

  it("stops fallback polling when socket is connected and invalidates only matching events", () => {
    const onInvalidate = vi.fn();
    const { result } = renderHook(() =>
      useEnvironmentStatusSocket({
        matches: (event) =>
          event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB &&
          event.job_id === "job-1",
        onInvalidate,
      }),
    );

    expect(FakeWebSocket.instances).toHaveLength(1);
    const socket = FakeWebSocket.instances[0];
    act(() => socket.open());
    expect(result.current.connected).toBe(true);

    // Socket up => no polling even while active (default, no connectedPollMs).
    expect(
      result.current.fallbackRefetchInterval(
        { state: { dataUpdateCount: 1, data: { stage: "running" } } },
        { active: true, baseMs: 5000 },
      ),
    ).toBe(false);

    // Optional connectedPollMs enables low-frequency safety polling only while active and visible.
    expect(
      result.current.fallbackRefetchInterval(
        { state: { dataUpdateCount: 1, data: { stage: "running" } } },
        { active: true, baseMs: 5000, connectedPollMs: 10_000 },
      ),
    ).toBe(10_000);
    // Floor enforced at MIN_FALLBACK_POLL_MS.
    expect(
      result.current.fallbackRefetchInterval(
        { state: { dataUpdateCount: 1, data: { stage: "running" } } },
        { active: true, baseMs: 5000, connectedPollMs: 1_000 },
      ),
    ).toBe(MIN_FALLBACK_POLL_MS);
    // Stops immediately when inactive.
    expect(
      result.current.fallbackRefetchInterval(
        { state: { dataUpdateCount: 2, data: { stage: "completed" } } },
        { active: false, baseMs: 5000, connectedPollMs: 10_000 },
      ),
    ).toBe(false);

    // Non-matching job is ignored.
    act(() => {
      socket.emitMessage({
        type: "environment_update",
        data: {
          resource: ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB,
          organization_id: "org-1",
          workspace_id: "ws-1",
          job_id: "job-other",
          environment_id: "job-other",
          state: "completed",
        },
      });
      vi.advanceTimersByTime(1000);
    });
    expect(onInvalidate).not.toHaveBeenCalled();

    // Burst of matching events coalesces into one invalidation within 250ms.
    act(() => {
      socket.emitMessage({
        type: "environment_update",
        data: {
          resource: ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB,
          organization_id: "org-1",
          workspace_id: "ws-1",
          job_id: "job-1",
          environment_id: "job-1",
          state: "running",
          stage: "validating_scenarios",
        },
      });
      socket.emitMessage({
        type: "environment_update",
        data: {
          resource: ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB,
          organization_id: "org-1",
          workspace_id: "ws-1",
          job_id: "job-1",
          environment_id: "job-1",
          state: "completed",
          stage: "completed",
        },
      });
      vi.advanceTimersByTime(250);
    });
    expect(onInvalidate).toHaveBeenCalledTimes(1);
    expect(onInvalidate).toHaveBeenLastCalledWith({
      type: "environment_update",
      data: expect.objectContaining({
        resource: ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB,
        job_id: "job-1",
        state: "completed",
      }),
    });
  });

  it("invalidates a shared key once per event however many hooks hold it", () => {
    const jobEvent = {
      type: "environment_update",
      data: {
        resource: ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB,
        organization_id: "org-1",
        workspace_id: "ws-1",
        job_id: "job-1",
        environment_id: "job-1",
        state: "running",
      },
    };
    const first = vi.fn();
    const second = vi.fn();
    const other = vi.fn();
    const hold = (onInvalidate: () => void, key: string) =>
      renderHook(() =>
        useEnvironmentStatusSocket({
          dedupeKey: ["harness-job", key],
          onInvalidate,
        }),
      );
    const leader = hold(first, "job-1");
    hold(second, "job-1");
    hold(other, "job-2");
    act(() => FakeWebSocket.instances[0].open());

    act(() => {
      FakeWebSocket.instances[0].emitMessage(jobEvent);
      vi.advanceTimersByTime(250);
    });
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).not.toHaveBeenCalled();
    expect(other).toHaveBeenCalledTimes(1);

    leader.unmount();
    act(() => {
      FakeWebSocket.instances[0].emitMessage(jobEvent);
      vi.advanceTimersByTime(250);
    });
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(1);
    expect(other).toHaveBeenCalledTimes(2);
  });

  it("keeps every hook invalidating when none passes a shared key", () => {
    const first = vi.fn();
    const second = vi.fn();
    renderHook(() => useEnvironmentStatusSocket({ onInvalidate: first }));
    renderHook(() => useEnvironmentStatusSocket({ onInvalidate: second }));
    act(() => FakeWebSocket.instances[0].open());

    act(() => {
      FakeWebSocket.instances[0].emitMessage({
        type: "environment_update",
        data: {
          resource: ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB,
          organization_id: "org-1",
          workspace_id: "ws-1",
          job_id: "job-1",
          environment_id: "job-1",
          state: "running",
        },
      });
      vi.advanceTimersByTime(250);
    });
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(1);
  });

  it("falls back to >= 5s polling with backoff while socket is disconnected", () => {
    const { result } = renderHook(() => useEnvironmentStatusSocket());
    expect(result.current.connected).toBe(false);

    const sample = { stage: "generating_environment" };
    expect(
      result.current.fallbackRefetchInterval(
        { state: { dataUpdateCount: 1, data: sample } },
        { active: true, baseMs: 1000 },
      ),
    ).toBe(5000);
    expect(
      result.current.fallbackRefetchInterval(
        { state: { dataUpdateCount: 2, data: sample } },
        { active: true, baseMs: 1000 },
      ),
    ).toBe(10000);
    expect(
      result.current.fallbackRefetchInterval(
        { state: { dataUpdateCount: 3, data: sample } },
        { active: true, baseMs: 1000 },
      ),
    ).toBe(20000);
    expect(
      result.current.fallbackRefetchInterval(
        { state: { dataUpdateCount: 4, data: sample } },
        { active: true, baseMs: 1000 },
      ),
    ).toBe(30000);

    // Turning inactive stops polling and resets backoff.
    expect(
      result.current.fallbackRefetchInterval(
        { state: { dataUpdateCount: 5, data: { stage: "completed" } } },
        { active: false, baseMs: 5000 },
      ),
    ).toBe(false);
  });

  it("pauses all fallback polling in hidden tabs and refreshes on returning visible", () => {
    const onInvalidate = vi.fn();
    const { result } = renderHook(() =>
      useEnvironmentStatusSocket({ onInvalidate }),
    );
    expect(result.current.connected).toBe(false);

    act(() => setVisibility("hidden"));
    expect(result.current.pageVisible).toBe(false);
    expect(
      result.current.fallbackRefetchInterval(
        { state: { dataUpdateCount: 1, data: { stage: "running" } } },
        { active: true, baseMs: 5000 },
      ),
    ).toBe(false);

    act(() => setVisibility("visible"));
    expect(result.current.pageVisible).toBe(true);
    expect(onInvalidate).toHaveBeenCalledWith({ type: "visible" });
    expect(
      result.current.fallbackRefetchInterval(
        { state: { dataUpdateCount: 2, data: { stage: "running" } } },
        { active: true, baseMs: 5000 },
      ),
    ).toBe(5000);
  });

  it("invalidates fit and adapted versions only for matching agent IDs", async () => {
    const { useAdaptedVersion, useFit } = await import(
      "src/sections/simulate/environments/buildDrawer/starts/useAgentFit"
    );
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const { unmount } = renderHook(
      () => {
        useAdaptedVersion("agent-1");
        useFit({ suiteId: "suite-1", agentVersionId: "version-1" });
      },
      {
        wrapper: ({ children }: { children: ReactNode }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );
    const socket = FakeWebSocket.instances[0];
    act(() => socket.open());
    const emit = (ids: Record<string, string>) =>
      act(() => {
        socket.emitMessage({
          type: "environment_update",
          data: {
            resource: ENVIRONMENT_UPDATE_RESOURCE.VERSIONING,
            organization_id: "org-1",
            workspace_id: "ws-1",
            ...ids,
          },
        });
        vi.advanceTimersByTime(300);
      });
    emit({});
    expect(invalidate).not.toHaveBeenCalled();
    emit({ agent_definition_id: "agent-1" });
    expect(invalidate).toHaveBeenCalledTimes(1);
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["agent-definition-versions", "agent-1"],
    });
    emit({ agent_version_id: "version-1" });
    expect(invalidate).toHaveBeenCalledTimes(2);
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["harness-release-fit", "suite-1", "version-1", null],
    });
    unmount();
  });

  it("drives useHarnessJob with zero polling when connected, push refetch < 2s, >= 5s backoff when down, and zero polls when hidden", async () => {
    vi.useRealTimers();
    vi.useFakeTimers({ shouldAdvanceTime: true });

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );

    const runningJob = {
      job: { job_id: "job-1", metadata: { name: "Env 1" } },
      status: { stage: "generating_environment", updated_at: "2026-12-15T10:00:00Z" },
    };
    const completedJob = {
      job: { job_id: "job-1", metadata: { name: "Env 1" } },
      status: { stage: "completed", updated_at: "2026-12-15T10:01:00Z" },
    };
    mocks.getHarnessJob.mockResolvedValue(runningJob);

    const { result, unmount } = renderHook(() => useHarnessJob("job-1"), {
      wrapper,
    });
    await waitFor(() => expect(mocks.getHarnessJob).toHaveBeenCalledTimes(1));

    // Connect socket: no polling occurs over 60 seconds.
    const socket = FakeWebSocket.instances[0];
    act(() => socket.open());
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(mocks.getHarnessJob).toHaveBeenCalledTimes(1);

    // Status push triggers a refetch within 500ms (< 2s SLA).
    mocks.getHarnessJob.mockResolvedValue(completedJob);
    act(() => {
      socket.emitMessage({
        type: "environment_update",
        data: {
          resource: ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB,
          organization_id: "org-1",
          workspace_id: "ws-1",
          job_id: "job-1",
          environment_id: "job-1",
          state: "completed",
          stage: "completed",
        },
      });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(300);
    });
    await waitFor(() =>
      expect(result.current.data?.status?.stage).toBe("completed"),
    );
    expect(mocks.getHarnessJob).toHaveBeenCalledTimes(2);
    unmount();

    // Disconnected fallback on a live job polls at >= 5s with backoff, and stops when hidden.
    mocks.getHarnessJob.mockReset().mockResolvedValue(runningJob);
    __resetEpochSocketForTests();
    FakeWebSocket.instances = [];
    const clientDown = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapperDown = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={clientDown}>{children}</QueryClientProvider>
    );
    const downHook = renderHook(() => useHarnessJob("job-2"), {
      wrapper: wrapperDown,
    });
    await waitFor(() => expect(mocks.getHarnessJob).toHaveBeenCalledTimes(1));

    // Before 5s, no poll fires.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4_000);
    });
    expect(mocks.getHarnessJob).toHaveBeenCalledTimes(1);

    // At 5s, first fallback poll fires.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_100);
    });
    await waitFor(() => expect(mocks.getHarnessJob).toHaveBeenCalledTimes(2));

    // Unchanged response backs off to 10s (nothing at +6s).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(6_000);
    });
    expect(mocks.getHarnessJob).toHaveBeenCalledTimes(2);

    // Hide the tab: zero polls occur over 60 seconds.
    act(() => setVisibility("hidden"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(mocks.getHarnessJob).toHaveBeenCalledTimes(2);
    downHook.unmount();
  });
});
