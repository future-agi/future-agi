import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import * as epoch from "src/hooks/useEpochSocket";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn(() => Promise.resolve({ data: {} })) },
}));

import axios from "src/utils/axios";
import {
  approveHarnessAdaptation,
  fitHarnessRelease,
  getHarnessFitProgress,
  useHarnessAdaptationDesign,
  useHarnessReleaseFit,
  useHarnessRunReport,
} from "./releases";

const ID = "6f7f0a44-7f5b-4b6d-9d62-1ad9a4a5cf16";

beforeEach(() => {
  axios.get.mockReset();
  axios.post.mockReset().mockResolvedValue({ data: {} });
});

describe("ready agent preparation", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    axios.post.mockReset();
  });
  afterEach(() => vi.useRealTimers());

  const setup = () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    return renderHook(
      () => useHarnessReleaseFit({ suiteId: ID, agentVersionId: ID }),
      {
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );
  };

  it("polls preparation and automatically returns the matching result", async () => {
    axios.post
      .mockRejectedValueOnce({ error: "agent_reading_pending" })
      .mockResolvedValue({ data: { agent_tools: [{ name: "lookup_order" }] } });
    const { result, unmount } = setup();
    await act(() => vi.advanceTimersByTimeAsync(100));
    expect(result.current.error.error).toBe("agent_reading_pending");
    await act(() => vi.advanceTimersByTimeAsync(10100));
    expect(result.current.data.agent_tools).toEqual([{ name: "lookup_order" }]);
    expect(axios.post).toHaveBeenCalledTimes(2);
    expect(
      axios.post.mock.calls.every(
        ([, body]) => body.retry_reading === undefined,
      ),
    ).toBe(true);
    unmount();
  });

  it("stops on failure and sends an explicit retry only once", async () => {
    axios.post.mockRejectedValue({ error: "agent_reading_failed" });
    const { result, unmount } = setup();
    await act(() => vi.advanceTimersByTimeAsync(30000));
    expect(axios.post).toHaveBeenCalledTimes(1);
    axios.post.mockRejectedValue({ error: "agent_reading_pending" });
    await act(() => result.current.retryReading());
    expect(axios.post.mock.calls[1][1].retry_reading).toBe(true);
    const [url, data] = axios.post.mock.calls[1];
    expect(
      validateContractedRequestConfig({ url, method: "post", data }),
    ).toMatchObject({ ok: true });
    await act(() => vi.advanceTimersByTimeAsync(10100));
    expect(axios.post.mock.calls[2][1].retry_reading).toBeUndefined();
    unmount();
  });

  it("caps pending polling and resumes only on an explicit retry", async () => {
    axios.post.mockRejectedValue({ error: "agent_reading_pending" });
    const { result, unmount } = setup();
    await act(() => vi.advanceTimersByTimeAsync(700000));
    expect(axios.post).toHaveBeenCalledTimes(60);
    await act(() => vi.advanceTimersByTimeAsync(60000));
    expect(axios.post).toHaveBeenCalledTimes(60);
    await act(() => result.current.retryReading());
    expect(axios.post.mock.calls[60][1].retry_reading).toBe(true);
    await act(() => vi.advanceTimersByTimeAsync(10100));
    expect(axios.post).toHaveBeenCalledTimes(62);
    expect(axios.post.mock.calls[61][1].retry_reading).toBeUndefined();
    unmount();
  });

  it("asks again with the live socket connected, and still gives up after ten minutes", async () => {
    // The refusal's own body (HostedHarnessError.as_dict): no update follows when
    // the agent's tools can never be read.
    axios.post.mockRejectedValue({
      error: "agent_tools_unavailable",
      message: "this agent's tools can't be read from its provider",
      retryable: false,
      statusCode: 409,
    });
    const socket = vi.spyOn(epoch, "useEpochSocket").mockReturnValue({
      connected: true,
      workspaceConnected: true,
    });
    try {
      const { unmount } = setup();
      await act(() => vi.advanceTimersByTimeAsync(10100));
      expect(axios.post).toHaveBeenCalledTimes(2);
      await act(() => vi.advanceTimersByTimeAsync(700000));
      expect(axios.post).toHaveBeenCalledTimes(60);
      unmount();
    } finally {
      socket.mockRestore();
    }
  });
});

describe("a live run's report", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("is read as trials land with the live socket connected, until the run ends", async () => {
    // simulate/serializers/harness_run_report.py HarnessRunReportSerializer.
    const report = (trial) => ({
      run_mode: "canonical",
      manifest: {
        digest: `sha256:${"ab".repeat(32)}`,
        environment: [],
        suite: {},
        binding: {},
        agent: {},
        selection: {},
        simulator: {},
        scorer: {},
        runtime: {},
      },
      comparability: null,
      coverage: {
        runnable: 1,
        suite_scenarios: 1,
        base_scenarios: 1,
        unscorable: [],
        extension_tools: [],
      },
      use_cases: [],
      scenarios: [
        {
          scenario_key: "refund",
          name: "Refund",
          use_case: "",
          origin: "base",
          trials: [trial],
          pass_1: null,
          passed_all: false,
        },
      ],
      environment_faults: 0,
      official_benchmark_score: null,
    });
    axios.get
      .mockResolvedValueOnce({ data: report(null) })
      .mockResolvedValue({ data: report("failed") });
    const socket = vi.spyOn(epoch, "useEpochSocket").mockReturnValue({
      connected: true,
      workspaceConnected: true,
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    try {
      const { result, rerender, unmount } = renderHook(
        ({ live }) => useHarnessRunReport(ID, ID, null, { live }),
        {
          initialProps: { live: true },
          wrapper: ({ children }) => (
            <QueryClientProvider client={client}>
              {children}
            </QueryClientProvider>
          ),
        },
      );
      await act(() => vi.advanceTimersByTimeAsync(100));
      expect(result.current.data.scenarios[0].trials).toEqual([null]);

      await act(() => vi.advanceTimersByTimeAsync(5000));
      expect(result.current.data.scenarios[0].trials).toEqual(["failed"]);

      rerender({ live: false });
      await act(() => vi.advanceTimersByTimeAsync(30000));
      expect(axios.get).toHaveBeenCalledTimes(2);
      unmount();
    } finally {
      socket.mockRestore();
    }
  });
});

describe("approveHarnessAdaptation", () => {
  it("sends the empty object its contract takes", async () => {
    await approveHarnessAdaptation(ID);
    const [url, data] = axios.post.mock.calls[0];
    expect(url).toBe(`/simulate/api/harness-adaptations/${ID}/approve/`);
    expect(
      validateContractedRequestConfig({ url, method: "post", data }),
    ).toMatchObject({ ok: true });
  });
});

describe("a fit followed by a key that is not a UUID", () => {
  // Without crypto.randomUUID or getRandomValues the page's key is `harness-…`; the fit
  // still goes out and its progress is still read.
  const progressId = "harness-lx2k9a1b-4f8q0z3w";

  it("sends the fit within its contract", async () => {
    await fitHarnessRelease({
      suite_id: ID,
      agent_version_id: ID,
      progress_id: progressId,
    });
    const [url, data] = axios.post.mock.calls[0];
    expect(data.progress_id).toBe(progressId);
    expect(
      validateContractedRequestConfig({ url, method: "post", data }),
    ).toMatchObject({ ok: true });
  });

  it("reads its progress", async () => {
    axios.get.mockResolvedValue({ data: { done: 0 } });
    await getHarnessFitProgress(progressId);
    expect(axios.get).toHaveBeenCalledWith(
      `/simulate/api/harness-releases/fit/progress/${progressId}/`,
    );
  });
});

describe("useHarnessAdaptationDesign", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  const poll = async (ms) => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { result, unmount } = renderHook(
      () => useHarnessAdaptationDesign(ID),
      {
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );
    await act(() => vi.advanceTimersByTimeAsync(100));
    await act(() => vi.advanceTimersByTimeAsync(ms));
    return { result, unmount };
  };

  it.each([403, 404, 409])(
    "stops polling a design refused with %s before it was ever read",
    async (statusCode) => {
      axios.get.mockRejectedValue({ statusCode });
      const { result, unmount } = await poll(21000);
      expect(result.current.isError).toBe(true);
      expect(axios.get).toHaveBeenCalledTimes(1);
      unmount();
    },
  );

  it("keeps polling through a server error, and once it has been read", async () => {
    axios.get
      .mockRejectedValueOnce({ statusCode: 502 })
      .mockResolvedValueOnce({ data: { state: "checking" } })
      .mockRejectedValueOnce({ statusCode: 429 })
      .mockResolvedValue({ data: { state: "ready" } });
    const { result, unmount } = await poll(30000);
    expect(result.current.data).toEqual({ state: "ready" });
    expect(axios.get).toHaveBeenCalledTimes(4);
    unmount();
  });
});
