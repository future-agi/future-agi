import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mocks.get(...args) },
  endpoints: {
    develop: {
      eval: { getEvalsList: (id) => `/evals/${id}` },
      runPrompt: { getEvaluationConfigs: vi.fn() },
    },
  },
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

import { getUserEvalListKey, useEvalsList } from "../getEvalsList";

const WARMUP_OPTIONS = { refetchInterval: false, notifyOnChangeProps: [] };
const PAYLOAD = { eval_type: "user" };

const createClient = () =>
  new QueryClient({ defaultOptions: { queries: { retry: false } } });

function createQueryWrapper(queryClient) {
  function QueryWrapper({ children }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
  }
  QueryWrapper.propTypes = { children: PropTypes.node };
  return QueryWrapper;
}

const advance = async (ms) => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
};

const evalsListCalls = () =>
  mocks.get.mock.calls.filter(([url]) => url === "/evals/ds1");

describe("useEvalsList polling", () => {
  let queryClient;

  beforeEach(() => {
    vi.useFakeTimers();
    mocks.get.mockReset();
    mocks.get.mockResolvedValue({ data: { result: { evals: [] } } });
    queryClient = createClient();
  });

  afterEach(() => {
    queryClient.clear();
    vi.useRealTimers();
  });

  it("fetches once and does not poll when the caller only warms the cache", async () => {
    const { unmount } = renderHook(
      () => useEvalsList("ds1", PAYLOAD, "dataset", undefined, WARMUP_OPTIONS),
      { wrapper: createQueryWrapper(queryClient) },
    );

    await advance(15000);

    expect(mocks.get).toHaveBeenCalledTimes(1);
    expect(mocks.get).toHaveBeenCalledWith(
      "/evals/ds1",
      expect.objectContaining({ params: PAYLOAD }),
    );
    unmount();
  });

  it("keeps polling every 5s when no options are passed", async () => {
    const { unmount } = renderHook(
      () => useEvalsList("ds1", PAYLOAD, "dataset"),
      { wrapper: createQueryWrapper(queryClient) },
    );

    await advance(15000);

    expect(evalsListCalls().length).toBeGreaterThanOrEqual(3);
    unmount();
  });

  it("keeps polling for an open drawer while the warm-up observer is mounted", async () => {
    const { unmount } = renderHook(
      () => {
        useEvalsList("ds1", PAYLOAD, "dataset", undefined, WARMUP_OPTIONS);
        useEvalsList("ds1", PAYLOAD, "dataset");
      },
      { wrapper: createQueryWrapper(queryClient) },
    );

    await advance(10000);

    expect(evalsListCalls().length).toBeGreaterThan(1);
    unmount();
  });

  it("does not re-render the warm-up caller when the list is refetched", async () => {
    let renders = 0;
    const { unmount } = renderHook(
      () => {
        renders += 1;
        return useEvalsList(
          "ds1",
          PAYLOAD,
          "dataset",
          undefined,
          WARMUP_OPTIONS,
        );
      },
      { wrapper: createQueryWrapper(queryClient) },
    );
    await advance(100);
    const rendersBefore = renders;
    const callsBefore = mocks.get.mock.calls.length;

    await act(async () => {
      queryClient.invalidateQueries({
        queryKey: getUserEvalListKey("dataset", "ds1"),
      });
    });
    await advance(100);

    expect(mocks.get.mock.calls.length).toBe(callsBefore + 1);
    expect(renders).toBe(rendersBefore);
    unmount();
  });

  it("re-renders a default caller when the list is refetched", async () => {
    let renders = 0;
    const { unmount } = renderHook(
      () => {
        renders += 1;
        return useEvalsList("ds1", PAYLOAD, "dataset");
      },
      { wrapper: createQueryWrapper(queryClient) },
    );
    await advance(100);
    const rendersBefore = renders;

    await act(async () => {
      queryClient.invalidateQueries({
        queryKey: getUserEvalListKey("dataset", "ds1"),
      });
    });
    await advance(100);

    expect(renders).toBeGreaterThan(rendersBefore);
    unmount();
  });
});
