import { describe, it, expect, beforeEach, vi } from "vitest";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

// Mock only the axios default instance; keep the real `endpoints` so the URL
// is the genuine one.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn() } };
});

const axiosMod = await import("src/utils/axios");
const axios = axiosMod.default;
const { endpoints } = axiosMod;
const { default: useKpis, kpisQueryOptions } = await import("../useKpis");
const { extractKpis } = await import("src/sections/test-detail/common");
const { useRunsSummary } = await import(
  "src/sections/simulate/environments/workspace/runs/summary/useRunsSummary"
);

const BODY = {
  agent_type: "text",
  total_calls: 16,
  completed_calls: 12,
  task_completion: 0.75,
  debug_failures_connected_calls: 16,
  failing_calls: 2,
  has_debug_failures_analysis: true,
};

const SUMMARY_BODY = {
  agent_type: "text",
  total_calls: 16,
  completed_calls: 12,
  task_completion: 0.75,
  debug_failures_connected_calls: null,
  failing_calls: null,
  has_debug_failures_analysis: null,
};

// One real run, carrying no inline `scores` — a mock run's inline scores would
// skip the fetch and the summary would never observe the key at all.
const RUN = {
  id: "ex-1",
  executionId: "ex-1",
  ordinal: 1,
  label: "Run 1",
  total: 4,
  passed: 3,
};
// Held outside the render so the runs array keeps its identity across renders.
const ENV_STATE = { runs: [RUN] };

const makeWrapper = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  // The summary reads the `?mockRuns=1` switch off the URL, so its hook needs
  // a router around it.
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>{children}</MemoryRouter>
    </QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return { queryClient, Wrapper };
};

beforeEach(() => {
  axios.get.mockReset();
  axios.get.mockResolvedValue({ data: BODY, status: 200 });
});

describe("kpisQueryOptions", () => {
  it("is the one definition of the key, the fetch and the freshness", () => {
    const options = kpisQueryOptions("ex-1");
    expect(options.queryKey).toEqual(["test-execution-detail", "KPIS", "ex-1"]);
    expect(options.staleTime).toBe(1000 * 60 * 5);
  });

  it("caches the response body, not the AxiosResponse", async () => {
    const body = await kpisQueryOptions("ex-1").queryFn();
    expect(axios.get).toHaveBeenCalledWith(endpoints.testExecutions.kpis("ex-1"));
    expect(body).toEqual(BODY);
    expect(body).not.toHaveProperty("data");
    expect(body).not.toHaveProperty("status");
  });

  it("uses a distinct summary key and opt-out query param when includeDebugCounts is false", async () => {
    axios.get.mockResolvedValueOnce({ data: SUMMARY_BODY, status: 200 });
    const options = kpisQueryOptions("ex-1", { includeDebugCounts: false });
    expect(options.queryKey).toEqual([
      "test-execution-detail",
      "KPIS",
      "ex-1",
      "summary",
    ]);
    expect(options.staleTime).toBe(1000 * 60 * 5);

    const body = await options.queryFn();
    expect(axios.get).toHaveBeenCalledWith(
      endpoints.testExecutions.kpis("ex-1"),
      { params: { include_debug_counts: "false" } },
    );
    expect(body).toEqual(SUMMARY_BODY);
  });
});

describe("useKpis", () => {
  it("writes the body under the shared key", async () => {
    const { queryClient, Wrapper } = makeWrapper();
    const { result } = renderHook(() => useKpis("ex-1"), { wrapper: Wrapper });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(BODY);
    expect(queryClient.getQueryData(kpisQueryOptions("ex-1").queryKey)).toEqual(
      BODY,
    );
  });

  it("stays disabled without an execution id", () => {
    const { Wrapper } = makeWrapper();
    renderHook(() => useKpis(undefined), { wrapper: Wrapper });
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("keeps the summary opt-out fetch isolated from the full detail cache entry", async () => {
    axios.get.mockImplementation((_url, config) =>
      Promise.resolve({
        data:
          config?.params?.include_debug_counts === "false"
            ? SUMMARY_BODY
            : BODY,
        status: 200,
      }),
    );

    const { queryClient, Wrapper } = makeWrapper();
    const summary = renderHook(() => useRunsSummary(undefined, ENV_STATE), {
      wrapper: Wrapper,
    });

    await waitFor(() =>
      expect(summary.result.current.rows[0].scores).toEqual(
        extractKpis(SUMMARY_BODY, SUMMARY_BODY.agent_type).evalMetrics,
      ),
    );
    expect(summary.result.current.rows[0].scores).toMatchObject({
      task_completion: 0.75,
    });
    expect(axios.get).toHaveBeenCalledWith(
      endpoints.testExecutions.kpis("ex-1"),
      {
        signal: expect.any(AbortSignal),
        params: { include_debug_counts: "false" },
      },
    );

    const summaryKey = kpisQueryOptions("ex-1", {
      includeDebugCounts: false,
    }).queryKey;
    expect(
      queryClient.getQueryCache().find({ queryKey: summaryKey }).observers[0]
        .options.staleTime,
    ).toBe(1000 * 60 * 5);

    // Detail view still fetches the full KPI payload under its own key so
    // lighter summary responses never drop debug-failure counts.
    const kpis = renderHook(() => useKpis(RUN.executionId), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(kpis.result.current.isSuccess).toBe(true));
    expect(kpis.result.current.data).toEqual(BODY);
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(axios.get).toHaveBeenLastCalledWith(
      endpoints.testExecutions.kpis("ex-1"),
      { signal: expect.any(AbortSignal) },
    );
  });
});
