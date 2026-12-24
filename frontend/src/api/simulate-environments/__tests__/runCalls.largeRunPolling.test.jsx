import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MIN_FALLBACK_POLL_MS } from "src/hooks/useEnvironmentStatusSocket";

const axiosGet = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: axiosGet,
    },
  };
});

vi.mock("src/hooks/useEpochSocket", () => ({
  ENVIRONMENT_UPDATE_RESOURCE: {
    SIMULATION_RUN: "simulation_run",
    HARNESS_JOB: "harness_job",
  },
  useEpochSocket: () => ({ connected: false }),
  usePageVisible: () => true,
}));

const {
  LARGE_RUN_FALLBACK_POLL_MS,
  LARGE_RUN_POLL_CALL_THRESHOLD,
  runCallsPollBaseMs,
  useRunCalls,
} = await import("../runCalls");

describe("runCallsPollBaseMs and large-run polling backoff", () => {
  beforeEach(() => {
    axiosGet.mockReset();
  });

  it("keeps MIN_FALLBACK_POLL_MS below the threshold and backs off at or above it", () => {
    expect(
      runCallsPollBaseMs({
        summary: { total: LARGE_RUN_POLL_CALL_THRESHOLD - 1 },
      }),
    ).toBe(MIN_FALLBACK_POLL_MS);

    expect(
      runCallsPollBaseMs({
        summary: { total: LARGE_RUN_POLL_CALL_THRESHOLD },
      }),
    ).toBe(LARGE_RUN_FALLBACK_POLL_MS);

    expect(
      runCallsPollBaseMs(
        { summary: { total: 10 }, count: 10 },
        { summary: { total: LARGE_RUN_POLL_CALL_THRESHOLD + 50 } },
      ),
    ).toBe(LARGE_RUN_FALLBACK_POLL_MS);
  });

  it("uses the large-run base interval when polling an active run above threshold", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };

    axiosGet.mockResolvedValue({
      data: {
        execution: { status: "running" },
        evaluation_columns: [],
        results: [],
        groups: [],
        facets: {},
        count: 500,
        summary: { total: 500, scoring: { pending: 10 } },
      },
    });

    const { unmount } = renderHook(() => useRunCalls("ex-large"), {
      wrapper: Wrapper,
    });

    await waitFor(() =>
      expect(
        queryClient
          .getQueryCache()
          .findAll({ queryKey: ["simulation-run-results-v3", "ex-large"] })[0]
          ?.state.data?.summary?.total,
      ).toBe(500),
    );

    const query = queryClient
      .getQueryCache()
      .findAll({ queryKey: ["simulation-run-results-v3", "ex-large"] })[0];

    expect(query.options.refetchInterval(query)).toBe(
      LARGE_RUN_FALLBACK_POLL_MS,
    );
    unmount();
  });
});
