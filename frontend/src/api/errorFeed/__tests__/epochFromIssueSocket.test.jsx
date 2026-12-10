import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import PropTypes from "prop-types";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn(async (url) => {
        if (
          String(url).includes("/agent-fix-issues/") &&
          !String(url).endsWith("/agent-fix-issues/")
        ) {
          return {
            data: {
              id: "job-1",
              phase: "measuring",
              environment: { id: "env-1" },
              epoch: { id: "fix-1", state: "running" },
            },
          };
        }
        return {
          data: {
            results: [
              {
                project_id: "p1",
                cluster_id: "c1",
                job: {
                  id: "job-1",
                  phase: "measuring",
                  environment: { id: "env-1" },
                  epoch: { id: "fix-1", state: "running" },
                },
              },
            ],
          },
        };
      }),
    },
  };
});

const axios = (await import("src/utils/axios")).default;
const { useIssueEpochs, useIssueEpochJob, issueEpochJobKey } = await import(
  "../epochFromIssue"
);

class FakeSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  static instances = [];

  constructor(url, protocols) {
    this.url = url;
    this.protocols = protocols;
    this.readyState = FakeSocket.CONNECTING;
    this.onopen = null;
    this.onmessage = null;
    this.onerror = null;
    this.onclose = null;
    FakeSocket.instances.push(this);
  }

  send() {}
  close() {
    this.readyState = FakeSocket.CLOSED;
  }
  open() {
    this.readyState = FakeSocket.OPEN;
    this.onopen?.({});
  }
  emitMessage(payload) {
    this.onmessage?.({ data: JSON.stringify(payload) });
  }
}

describe("epochFromIssue WebSocket integration", () => {
  let originalWebSocket;

  beforeEach(() => {
    vi.useFakeTimers();
    axios.get.mockClear();
    originalWebSocket = globalThis.WebSocket;
    globalThis.WebSocket = FakeSocket;
    FakeSocket.instances = [];
    localStorage.setItem("accessToken", "issue-ws-token");
  });

  afterEach(async () => {
    const { __resetEpochSocketForTests } = await import(
      "src/hooks/useEpochSocket"
    );
    __resetEpochSocketForTests();
    globalThis.WebSocket = originalWebSocket;
    localStorage.clear();
    vi.useRealTimers();
  });

  it("invalidates useIssueEpochJob on issue_epoch_update and uses 60s poll when connected", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };

    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useIssueEpochJob("job-1"), {
      wrapper: Wrapper,
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(result.current.data?.id).toBe("job-1");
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
        type: "issue_epoch_update",
        data: {
          job_id: "job-1",
          environment_id: "env-1",
          workspace_id: null,
          fix_run_id: null,
        },
      });
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: issueEpochJobKey("job-1"),
    });
  });

  it("debounces useIssueEpochs list refresh on issue_epoch_update and epoch_update", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };

    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useIssueEpochs(["c1"]), {
      wrapper: Wrapper,
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(result.current.jobs["p1:c1"]?.id).toBe("job-1");
    expect(FakeSocket.instances).toHaveLength(1);

    const ws = FakeSocket.instances[0];
    act(() => ws.open());

    invalidateSpy.mockClear();
    act(() => {
      ws.emitMessage({
        type: "epoch_update",
        data: {
          event: "stage_changed",
          fix_run_id: "fix-1",
          environment_id: "env-1",
          workspace_id: null,
          state: "running",
          stage: "fix",
          step: "fix",
        },
      });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(450);
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["agent-fix-issues"],
    });
  });
});
