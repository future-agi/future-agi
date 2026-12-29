import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import type { ReactNode } from "react";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = (await importOriginal()) as {
    default: Record<string, unknown>;
    [k: string]: unknown;
  };
  return {
    ...actual,
    default: {
      ...(actual.default || {}),
      get: vi.fn(async () => ({
        data: {
          fix_run_id: "fix-outside-1",
          state: "running",
          stage: "verify",
          checks: [],
        },
      })),
    },
  };
});

const axios = (await import("src/utils/axios")).default as unknown as {
  get: ReturnType<typeof vi.fn>;
};
const { useAttemptVerdict, attemptVerdictKey } = await import("../codingAgent");

class FakeSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  static instances: FakeSocket[] = [];

  url: string;
  protocols: string | string[] | undefined;
  readyState = FakeSocket.CONNECTING;
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;

  constructor(url: string, protocols?: string | string[]) {
    this.url = url;
    this.protocols = protocols;
    FakeSocket.instances.push(this);
  }

  send() {}
  close() {
    this.readyState = FakeSocket.CLOSED;
  }
  open() {
    this.readyState = FakeSocket.OPEN;
    this.onopen?.(new Event("open"));
  }
  emitMessage(payload: unknown) {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent);
  }
}

describe("useAttemptVerdict WebSocket integration", () => {
  let originalWebSocket: typeof globalThis.WebSocket;

  beforeEach(() => {
    vi.useFakeTimers();
    axios.get.mockClear();
    originalWebSocket = globalThis.WebSocket;
    globalThis.WebSocket = FakeSocket as unknown as typeof WebSocket;
    FakeSocket.instances = [];
    localStorage.setItem("accessToken", "verdict-ws-token");
    // The signed-in tab knows its account, so its socket opens at once.
    sessionStorage.setItem("currentUserId", "u1");
  });

  afterEach(async () => {
    const { __resetEpochSocketForTests } = await import(
      "src/hooks/useEpochSocket"
    );
    __resetEpochSocketForTests();
    globalThis.WebSocket = originalWebSocket;
    localStorage.clear();
    sessionStorage.removeItem("currentUserId");
    vi.useRealTimers();
  });

  it("drops polling to 60s when connected and invalidates on matching epoch_update", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );

    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    const fix = {
      id: "fix-outside-1",
      state: "running",
      request: { outside_candidate: { number: 1 } },
    } as unknown as Parameters<typeof useAttemptVerdict>[0];
    const { result } = renderHook(
      () => useAttemptVerdict(fix, { enabled: true }),
      { wrapper: Wrapper },
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(result.current.verdict?.state).toBe("running");
    expect(FakeSocket.instances).toHaveLength(1);

    const ws = FakeSocket.instances[0];
    act(() => ws.open());
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });

    const callsBefore = axios.get.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });
    expect(axios.get.mock.calls.length).toBe(callsBefore);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(40_500);
    });
    expect(axios.get.mock.calls.length).toBeGreaterThan(callsBefore);

    invalidateSpy.mockClear();
    act(() => {
      ws.emitMessage({
        type: "epoch_update",
        data: {
          event: "stage_changed",
          fix_run_id: "fix-outside-1",
          environment_id: "env-1",
          workspace_id: null,
          state: "running",
          stage: "verify",
          step: "verify",
        },
      });
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: attemptVerdictKey("fix-outside-1"),
    });
  });
});
