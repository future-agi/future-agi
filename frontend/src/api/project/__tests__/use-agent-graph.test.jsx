import React from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: mocks,
  readQuery: mocks.get,
  endpoints: {
    project: { getAgentGraph: () => "/tracer/trace/agent-graph/" },
  },
}));

import { useAgentGraph } from "../agent-graph";
import { AGGREGATION_POLL_MAX_ATTEMPTS } from "src/utils/queryReadState";

const pendingResponse = () => ({
  data: {
    status: true,
    result: {
      nodes: [],
      edges: [],
      path_edges: [],
      query_complete: false,
      query_status: "pending",
      query_sampled: false,
      query_refreshing: true,
      query_refresh_failed: false,
    },
  },
});

const exactResponse = () => ({
  data: {
    status: true,
    result: {
      nodes: [],
      edges: [],
      path_edges: [],
      query_complete: true,
      query_status: "complete",
      query_sampled: false,
      query_refreshing: false,
      query_refresh_failed: false,
    },
  },
});

function createQueryWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  function QueryWrapper({ children }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
  }
  QueryWrapper.propTypes = { children: PropTypes.node };
  return QueryWrapper;
}

afterEach(() => {
  vi.useRealTimers();
  mocks.get.mockReset();
});

describe("useAgentGraph bounded polling", () => {
  it("pauses without an error when a healthy exact job outlives the poll budget", async () => {
    vi.useFakeTimers();
    mocks.get.mockResolvedValue(pendingResponse());
    const { result } = renderHook(() => useAgentGraph("project-1"), {
      wrapper: createQueryWrapper(),
    });

    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(result.current.isLoading).toBe(true);
    expect(result.current.isError).toBe(false);

    await act(async () => vi.advanceTimersByTimeAsync(500_000));
    const boundedRequestCount = mocks.get.mock.calls.length;
    expect(boundedRequestCount).toBeLessThanOrEqual(
      AGGREGATION_POLL_MAX_ATTEMPTS + 1,
    );
    expect(result.current.isLoading).toBe(false);
    expect(result.current.isError).toBe(false);
    expect(result.current.pollingPaused).toBe(true);

    await act(async () => vi.advanceTimersByTimeAsync(500_000));
    expect(mocks.get).toHaveBeenCalledTimes(boundedRequestCount);

    mocks.get.mockResolvedValueOnce(exactResponse());
    await act(async () => result.current.refresh());
    expect(mocks.get).toHaveBeenCalledTimes(boundedRequestCount + 1);
    expect(mocks.get.mock.calls.at(-1)[1].params.refresh).toBe(true);
    expect(result.current.isError).toBe(false);
    expect(result.current.pollingPaused).toBe(false);
    expect(result.current.data?.query_complete).toBe(true);
  });

  it("keeps repeated polling transport failures terminal and retryable", async () => {
    vi.useFakeTimers();
    mocks.get
      .mockResolvedValueOnce(pendingResponse())
      .mockRejectedValueOnce(new Error("transport failed 1"))
      .mockRejectedValueOnce(new Error("transport failed 2"))
      .mockRejectedValueOnce(new Error("transport failed 3"));
    const { result } = renderHook(() => useAgentGraph("project-1"), {
      wrapper: createQueryWrapper(),
    });

    await act(async () => vi.advanceTimersByTimeAsync(7_010));

    expect(mocks.get).toHaveBeenCalledTimes(4);
    expect(result.current.isLoading).toBe(false);
    expect(result.current.isError).toBe(true);
    expect(result.current.pollingPaused).toBe(false);

    mocks.get.mockResolvedValueOnce(exactResponse());
    await act(async () => result.current.refresh());
    expect(mocks.get).toHaveBeenCalledTimes(5);
    expect(result.current.isError).toBe(false);
    expect(result.current.pollingPaused).toBe(false);
  });
});

describe("useAgentGraph revisits", () => {
  it("asks the server again when the graph remounts on the same window", async () => {
    // The toolbar window is hour-stable, so a remount replays the same key.
    // The server serves the cached graph and revalidates it when it is old;
    // a client-side cache hit would never learn that.
    mocks.get.mockResolvedValue(exactResponse());
    const wrapper = createQueryWrapper();
    const first = renderHook(() => useAgentGraph("project-1"), { wrapper });
    await act(async () => {});
    expect(mocks.get).toHaveBeenCalledTimes(1);
    first.unmount();

    renderHook(() => useAgentGraph("project-1"), { wrapper });
    await act(async () => {});

    expect(mocks.get).toHaveBeenCalledTimes(2);
    expect(mocks.get.mock.calls.at(-1)[1].params.refresh).toBeUndefined();
  });
});

describe("useAgentGraph over a topic's list", () => {
  it("asks for the topic, and again once the topic is taken off", async () => {
    mocks.get.mockResolvedValue(exactResponse());
    const topic = "want:0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e";
    const { rerender } = renderHook(
      (options) => useAgentGraph("project-1", [], options),
      { wrapper: createQueryWrapper(), initialProps: { topic } },
    );
    await act(async () => {});
    expect(mocks.get.mock.calls.at(-1)[1].params.topic).toBe(topic);

    rerender({});
    await act(async () => {});
    expect(mocks.get).toHaveBeenCalledTimes(2);
    expect(mocks.get.mock.calls.at(-1)[1].params).not.toHaveProperty("topic");
  });

  it("sends the span grain only when asked, under its own cache key", async () => {
    mocks.get.mockResolvedValue(exactResponse());
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    function GrainWrapper({ children }) {
      return (
        <QueryClientProvider client={queryClient}>
          {children}
        </QueryClientProvider>
      );
    }
    GrainWrapper.propTypes = { children: PropTypes.node };
    const { rerender } = renderHook(
      (options) => useAgentGraph("project-1", [], options),
      { wrapper: GrainWrapper, initialProps: {} },
    );
    await act(async () => {});
    expect(mocks.get).toHaveBeenCalledTimes(1);
    expect(mocks.get.mock.calls.at(-1)[1].params).not.toHaveProperty(
      "observe_type",
    );

    rerender({ observeType: "span" });
    await act(async () => {});
    expect(mocks.get).toHaveBeenCalledTimes(2);
    expect(mocks.get.mock.calls.at(-1)[1].params.observe_type).toBe("span");

    const keys = queryClient
      .getQueryCache()
      .getAll()
      .map((cached) => cached.queryKey);
    expect(keys).toEqual(
      expect.arrayContaining([
        ["agent-graph", "project-1", []],
        ["agent-graph", "project-1", [], { observeType: "span" }],
      ]),
    );
  });

  it("hands on why a topic too large for the graph has none, asking once", async () => {
    const message = "This topic has more than 200,000 sessions.";
    mocks.get.mockRejectedValue({
      statusCode: 400,
      code: "topic_too_large",
      message,
    });
    const { result } = renderHook(
      () => useAgentGraph("project-1", [], { topic: "want:t1" }),
      { wrapper: createQueryWrapper() },
    );
    await waitFor(() => expect(result.current.isError).toBe(true));

    expect(result.current.refusal).toBe(message);
    expect(mocks.get).toHaveBeenCalledTimes(1);
  });
});
