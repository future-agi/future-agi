import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: vi.fn(),
    },
  };
});

const axios = (await import("src/utils/axios")).default;
const {
  RUN_COST_NOT_IN_TOTAL_STATUS,
  RUN_COST_PROVISIONAL_BACKOFF_MS,
  RUN_COST_PROVISIONAL_POLL_INTERVAL_MS,
  RUN_COST_STATE,
  fetchRunCost,
  provisionalPollIntervalMs,
  runCostKey,
  runCostPath,
  useRunCost,
} = await import("../runCost");

const clone = (value) => JSON.parse(JSON.stringify(value));

function createWrapper(queryClient) {
  function Wrapper({ children }) {
    return createElement(
      QueryClientProvider,
      { client: queryClient },
      children,
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
}

describe("runCost API and hook", () => {
  let queryClient;

  beforeEach(() => {
    axios.get.mockReset();
    queryClient = new QueryClient({
      defaultOptions: {
        queries: {
          retry: false,
        },
      },
    });
  });

  afterEach(() => {
    queryClient.clear();
  });

  it("builds the canonical run cost path via apiPath and stable query key", () => {
    expect(runCostPath(LIVE_VIEW_IDS.testExecutionId)).toBe(
      `/simulate/v3/test-executions/${LIVE_VIEW_IDS.testExecutionId}/cost/`,
    );
    expect(runCostKey(LIVE_VIEW_IDS.testExecutionId)).toEqual([
      "simulation-run-cost",
      LIVE_VIEW_IDS.testExecutionId,
    ]);
  });

  it("fetches provisional cost payload and forwards AbortSignal", async () => {
    const payload = clone(LIVE_VIEW_FIXTURES.costProvisional);
    const controller = new AbortController();
    axios.get.mockResolvedValueOnce({ data: payload });

    const result = await fetchRunCost(LIVE_VIEW_IDS.testExecutionId, {
      signal: controller.signal,
    });

    expect(axios.get).toHaveBeenCalledWith(
      `/simulate/v3/test-executions/${LIVE_VIEW_IDS.testExecutionId}/cost/`,
      { signal: controller.signal },
    );
    expect(result).toEqual(payload);
    const byActionTotal = result.by_action.reduce(
      (sum, row) => sum + row.credits,
      0,
    );
    expect(byActionTotal).toBeCloseTo(result.credits_total, 6);
  });

  it("resolves provisional cost state via useRunCost", async () => {
    const payload = clone(LIVE_VIEW_FIXTURES.costProvisional);
    axios.get.mockResolvedValueOnce({ data: payload });

    const { result } = renderHook(
      () => useRunCost(LIVE_VIEW_IDS.testExecutionId),
      { wrapper: createWrapper(queryClient) },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(result.current.cost).toEqual(payload);
    expect(result.current.isProvisional).toBe(true);
    expect(result.current.isFinal).toBe(false);
    expect(result.current.cost.not_in_total[0].status).toBe(
      RUN_COST_NOT_IN_TOTAL_STATUS.BILLED_BY_PROVIDER,
    );
  });

  it("resolves final cost state via useRunCost", async () => {
    const payload = {
      ...clone(LIVE_VIEW_FIXTURES.costProvisional),
      state: RUN_COST_STATE.FINAL,
      final_reason: "Usage sealed and provider billing settled.",
    };
    axios.get.mockResolvedValueOnce({ data: payload });

    const { result } = renderHook(
      () => useRunCost(LIVE_VIEW_IDS.testExecutionId),
      { wrapper: createWrapper(queryClient) },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(result.current.isFinal).toBe(true);
    expect(result.current.isProvisional).toBe(false);
  });

  it("does not fetch when disabled or executionId is missing", () => {
    renderHook(
      () => useRunCost(LIVE_VIEW_IDS.testExecutionId, { enabled: false }),
      { wrapper: createWrapper(queryClient) },
    );
    renderHook(() => useRunCost(null), {
      wrapper: createWrapper(queryClient),
    });

    expect(axios.get).not.toHaveBeenCalled();
  });

  it("backs off provisional polling across bounded steps and stops after the cap", () => {
    expect(RUN_COST_PROVISIONAL_BACKOFF_MS).toEqual([
      15000, 30000, 60000, 120000, 300000,
    ]);
    for (
      let attempt = 0;
      attempt < RUN_COST_PROVISIONAL_BACKOFF_MS.length;
      attempt += 1
    ) {
      expect(
        provisionalPollIntervalMs({
          state: {
            data: { state: RUN_COST_STATE.PROVISIONAL },
            dataUpdateCount: attempt + 1,
          },
        }),
      ).toBe(RUN_COST_PROVISIONAL_BACKOFF_MS[attempt]);
    }
    expect(
      provisionalPollIntervalMs({
        state: {
          data: { state: RUN_COST_STATE.PROVISIONAL },
          dataUpdateCount: RUN_COST_PROVISIONAL_BACKOFF_MS.length + 1,
        },
      }),
    ).toBe(false);
    expect(
      provisionalPollIntervalMs({
        state: {
          data: { state: RUN_COST_STATE.FINAL },
          dataUpdateCount: 1,
        },
      }),
    ).toBe(false);
  });

  it("polls while provisional when pollWhileProvisional is true and stops when final", async () => {
    const provisional = clone(LIVE_VIEW_FIXTURES.costProvisional);
    const finalized = {
      ...provisional,
      state: RUN_COST_STATE.FINAL,
      final_reason: "Usage sealed.",
    };

    axios.get
      .mockResolvedValueOnce({ data: provisional })
      .mockResolvedValueOnce({ data: finalized });

    const { result } = renderHook(
      () =>
        useRunCost(LIVE_VIEW_IDS.testExecutionId, {
          pollWhileProvisional: true,
        }),
      { wrapper: createWrapper(queryClient) },
    );

    await waitFor(() => expect(result.current.isProvisional).toBe(true));
    const query = queryClient
      .getQueryCache()
      .find({ queryKey: runCostKey(LIVE_VIEW_IDS.testExecutionId) });
    expect(typeof query.options.refetchInterval).toBe("function");
    expect(query.options.refetchInterval(query)).toBe(
      RUN_COST_PROVISIONAL_POLL_INTERVAL_MS,
    );

    await result.current.refetch();
    await waitFor(() => expect(result.current.isFinal).toBe(true));
    expect(query.options.refetchInterval(query)).toBe(false);
  });

  it("bounds unsuccessful polling attempts after a provisional response and stops after 5 failed polls", async () => {
    vi.useFakeTimers();
    try {
      const provisional = clone(LIVE_VIEW_FIXTURES.costProvisional);
      axios.get
        .mockResolvedValueOnce({ data: provisional })
        .mockRejectedValue(new Error("503 Service Unavailable"));

      const { result } = renderHook(
        () =>
          useRunCost(LIVE_VIEW_IDS.testExecutionId, {
            pollWhileProvisional: true,
          }),
        { wrapper: createWrapper(queryClient) },
      );

      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(result.current.isProvisional).toBe(true);
      expect(axios.get).toHaveBeenCalledTimes(1);

      for (
        let index = 0;
        index < RUN_COST_PROVISIONAL_BACKOFF_MS.length;
        index += 1
      ) {
        const delayMs = RUN_COST_PROVISIONAL_BACKOFF_MS[index];
        await act(async () => {
          await vi.advanceTimersByTimeAsync(delayMs);
        });
        expect(axios.get).toHaveBeenCalledTimes(index + 2);
      }

      // After exhausting the 5-attempt cap, polling stops permanently even across long idle windows.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1_000_000);
      });
      expect(axios.get).toHaveBeenCalledTimes(
        RUN_COST_PROVISIONAL_BACKOFF_MS.length + 1,
      );
    } finally {
      vi.useRealTimers();
    }
  });
});
