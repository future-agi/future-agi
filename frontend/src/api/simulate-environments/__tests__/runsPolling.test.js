import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import axios from "src/utils/axios";
import { MIN_FALLBACK_POLL_MS } from "src/hooks/useEnvironmentStatusSocket";
import * as epoch from "src/hooks/useEpochSocket";
import {
  ACTIVE_INDEX_POLL_MS,
  ACTIVE_RUN_POLL_MAX_MS,
  ACTIVE_RUN_POLL_MIN_MS,
  RUN_INDEX_FULL_RESYNC_POLLS,
  RUN_INDEX_MAX_TARGETED_IDS,
  listRunFilterIndex,
  nextActivePollInterval,
  useEnvironmentRuns,
  useRunFilterIndex,
} from "../runs";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn(),
    },
  };
});

// Contract-shaped execution summary/detail payload matching listRunTestExecutions.
const rawRun = (id, status = "COMPLETED", overrides = {}) => ({
  id,
  status,
  start_time: "2026-12-19T00:00:00Z",
  completed_at: status === "COMPLETED" ? "2026-12-19T00:05:00Z" : null,
  total_calls: 10,
  completed_calls: status === "COMPLETED" ? 10 : 2,
  failed_calls: 0,
  outcome_passed: status === "COMPLETED" ? 10 : 2,
  outcome_failed: 0,
  outcome_errored: 0,
  outcome_skipped: 0,
  trials_evaluated: status === "COMPLETED" ? 10 : 2,
  trials_passed: status === "COMPLETED" ? 10 : 2,
  graded_measured: status === "COMPLETED" ? 10 : 2,
  graded_passed: status === "COMPLETED" ? 10 : 2,
  scored: status === "COMPLETED",
  stop: null,
  status_reason: null,
  ...overrides,
});

function createWrapper() {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
    },
  });
  function Wrapper({ children }) {
    return React.createElement(
      MemoryRouter,
      null,
      React.createElement(QueryClientProvider, { client }, children),
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
}

describe("runs filter index incremental polling and backoff", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("fetches all pages on initial load, then polls only page 1 on subsequent refreshes", async () => {
    axios.get
      .mockResolvedValueOnce({
        data: {
          count: 3,
          total_pages: 3,
          results: [rawRun("r-1", "RUNNING")],
        },
      })
      .mockResolvedValueOnce({
        data: { count: 3, total_pages: 3, results: [rawRun("r-2")] },
      })
      .mockResolvedValueOnce({
        data: { count: 3, total_pages: 3, results: [rawRun("r-3")] },
      });

    const initial = await listRunFilterIndex("rt-1");
    expect(axios.get).toHaveBeenCalledTimes(3);
    expect(initial.runs.map((r) => r.id)).toEqual(["r-1", "r-2", "r-3"]);

    axios.get.mockClear();
    axios.get.mockResolvedValueOnce({
      data: {
        count: 3,
        total_pages: 3,
        results: [rawRun("r-1", "COMPLETED")],
      },
    });

    const refreshed = await listRunFilterIndex("rt-1", initial);
    // Only page 1 is fetched on poll — pages 2 and 3 are NOT refetched.
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(refreshed.runs.map((r) => r.id)).toEqual(["r-1", "r-2", "r-3"]);
    expect(refreshed.runs[0].executionStatus).toBe("completed");
  });

  it("refreshes older active runs by targeted ids without sending summary=true", async () => {
    const previous = {
      count: 2,
      incrementalPolls: 0,
      runs: [
        { id: "r-1", executionId: "r-1", executionStatus: "completed" },
        { id: "r-old", executionId: "r-old", executionStatus: "running" },
      ],
    };

    axios.get
      .mockResolvedValueOnce({
        data: {
          count: 2,
          total_pages: 2,
          results: [rawRun("r-1", "COMPLETED")],
        },
      })
      .mockResolvedValueOnce({
        data: {
          count: 1,
          total_pages: 1,
          results: [rawRun("r-old", "COMPLETED")],
        },
      });

    const refreshed = await listRunFilterIndex("rt-1", previous);
    expect(axios.get).toHaveBeenCalledTimes(2);
    const targetedParams = axios.get.mock.calls[1][1].params;
    expect(targetedParams.ids).toBe("r-old");
    expect(targetedParams.summary).toBeUndefined();
    expect(refreshed.runs.find((r) => r.id === "r-old").executionStatus).toBe(
      "completed",
    );
  });

  it("skips incremental merge when pages === 1 and full-refreshes when merged length diverges from count", async () => {
    const previousSinglePage = {
      count: 2,
      incrementalPolls: 0,
      runs: [
        { id: "r-2", executionId: "r-2", executionStatus: "completed" },
        { id: "r-1", executionId: "r-1", executionStatus: "completed" },
      ],
    };

    // Single-page response where r-1 was deleted and r-3 was added (same count=2).
    axios.get.mockResolvedValueOnce({
      data: {
        count: 2,
        total_pages: 1,
        results: [rawRun("r-3", "COMPLETED"), rawRun("r-2", "COMPLETED")],
      },
    });
    const singlePageResult = await listRunFilterIndex(
      "rt-1",
      previousSinglePage,
    );
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(singlePageResult.runs.map((r) => r.id)).toEqual(["r-3", "r-2"]);

    // Multi-page response where r-1 (page 2) was deleted and r-3 was added on page 1:
    // merged would have 3 runs while count is 2 -> must fall back to full multi-page refresh.
    axios.get.mockClear();
    axios.get
      .mockResolvedValueOnce({
        data: {
          count: 2,
          total_pages: 2,
          results: [rawRun("r-3", "COMPLETED")],
        },
      })
      .mockResolvedValueOnce({
        data: {
          count: 2,
          total_pages: 2,
          results: [rawRun("r-2", "COMPLETED")],
        },
      });

    const resynced = await listRunFilterIndex("rt-1", previousSinglePage);
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(resynced.runs.map((r) => r.id)).toEqual(["r-3", "r-2"]);
  });

  it("forces a periodic full multi-page resync after RUN_INDEX_FULL_RESYNC_POLLS incremental polls", async () => {
    const previous = {
      count: 2,
      incrementalPolls: RUN_INDEX_FULL_RESYNC_POLLS,
      runs: [
        { id: "r-1", executionId: "r-1", executionStatus: "completed" },
        { id: "r-2", executionId: "r-2", executionStatus: "completed" },
      ],
    };

    axios.get
      .mockResolvedValueOnce({
        data: {
          count: 2,
          total_pages: 2,
          results: [rawRun("r-1", "COMPLETED")],
        },
      })
      .mockResolvedValueOnce({
        data: {
          count: 2,
          total_pages: 2,
          results: [rawRun("r-2", "COMPLETED")],
        },
      });

    const refreshed = await listRunFilterIndex("rt-1", previous);
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(refreshed.incrementalPolls).toBe(0);
  });

  it("falls back to full multi-page refresh when older active ids exceed 100 or targeted fetch errors", async () => {
    const manyOlderActive = Array.from(
      { length: RUN_INDEX_MAX_TARGETED_IDS + 1 },
      (_, i) => ({
        id: `r-old-${i}`,
        executionId: `r-old-${i}`,
        executionStatus: "running",
      }),
    );
    const previousOverCap = {
      count: manyOlderActive.length + 1,
      incrementalPolls: 0,
      runs: [
        { id: "r-new", executionId: "r-new", executionStatus: "completed" },
        ...manyOlderActive,
      ],
    };

    axios.get
      .mockResolvedValueOnce({
        data: {
          count: previousOverCap.count,
          total_pages: 2,
          results: [rawRun("r-new", "COMPLETED")],
        },
      })
      .mockResolvedValueOnce({
        data: {
          count: previousOverCap.count,
          total_pages: 2,
          results: [rawRun("r-old-0", "COMPLETED")],
        },
      });

    const overCapResult = await listRunFilterIndex("rt-1", previousOverCap);
    // Page 1 + page 2 full refresh; never sends a targeted ids query over 100.
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(axios.get.mock.calls[1][1].params.ids).toBeUndefined();
    expect(axios.get.mock.calls[1][1].params.page).toBe(2);
    expect(overCapResult.incrementalPolls).toBe(0);

    // Targeted fetch error (e.g. 400) also falls through cleanly to full refresh.
    axios.get.mockClear();
    const previousOneOlder = {
      count: 2,
      incrementalPolls: 0,
      runs: [
        { id: "r-1", executionId: "r-1", executionStatus: "completed" },
        { id: "r-old", executionId: "r-old", executionStatus: "running" },
      ],
    };
    axios.get
      .mockResolvedValueOnce({
        data: {
          count: 2,
          total_pages: 2,
          results: [rawRun("r-1", "COMPLETED")],
        },
      })
      .mockRejectedValueOnce(new Error("Request failed with status code 400"))
      .mockResolvedValueOnce({
        data: {
          count: 2,
          total_pages: 2,
          results: [rawRun("r-old", "COMPLETED")],
        },
      });

    const recovered = await listRunFilterIndex("rt-1", previousOneOlder);
    expect(axios.get).toHaveBeenCalledTimes(3);
    expect(axios.get.mock.calls[2][1].params.page).toBe(2);
    expect(recovered.runs.find((r) => r.id === "r-old").executionStatus).toBe(
      "completed",
    );
    expect(recovered.incrementalPolls).toBe(0);
  });

  it("passes cached index in useRunFilterIndex so the second poll makes only one page-1 GET", async () => {
    vi.useFakeTimers();
    const env = { id: "env-1", platform: { runTestId: "rt-hook" } };

    // Initial load: 3 pages (page 1 has an active run so polling stays enabled).
    axios.get
      .mockResolvedValueOnce({
        data: {
          count: 3,
          total_pages: 3,
          results: [rawRun("r-1", "RUNNING")],
        },
      })
      .mockResolvedValueOnce({
        data: { count: 3, total_pages: 3, results: [rawRun("r-2")] },
      })
      .mockResolvedValueOnce({
        data: { count: 3, total_pages: 3, results: [rawRun("r-3")] },
      })
      // Second poll: page 1 only (r-1 settles to COMPLETED).
      .mockResolvedValueOnce({
        data: {
          count: 3,
          total_pages: 3,
          results: [rawRun("r-1", "COMPLETED")],
        },
      });

    const { result, unmount } = renderHook(() => useRunFilterIndex(env, null), {
      wrapper: createWrapper(),
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(axios.get).toHaveBeenCalledTimes(3);
    expect(result.current.runs.map((r) => r.id)).toEqual(["r-1", "r-2", "r-3"]);

    axios.get.mockClear();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(ACTIVE_INDEX_POLL_MS);
      for (let i = 0; i < 10; i += 1) {
        // eslint-disable-next-line no-await-in-loop
        await Promise.resolve();
      }
    });

    // Cached index was passed -> only 1 page-1 GET, never refetches pages 2 & 3.
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(axios.get.mock.calls[0][1].params.page).toBe(1);

    // Once r-1 settles to COMPLETED, polling stops on further timer advances.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ACTIVE_INDEX_POLL_MS * 2);
    });
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(result.current.runs.map((r) => r.id)).toEqual(["r-1", "r-2", "r-3"]);

    unmount();
  });

  it("backs off unchanged active-run polls in useEnvironmentRuns and resets when real progress fields advance", async () => {
    vi.useFakeTimers();
    const env = { id: "env-1", platform: { runTestId: "rt-1" } };

    // With no live socket the page falls back to a backed-off poll:
    // Poll 1 (initial): 2 passed
    // Poll 2 (+5000ms): unchanged (2 passed) -> backs off to 10000ms
    // Poll 3 (+10000ms): progress advances (5 passed) -> resets backoff to 5000ms
    // Poll 4 (+5000ms): settles to COMPLETED -> polling stops
    axios.get
      .mockResolvedValueOnce({
        data: {
          count: 1,
          total_pages: 1,
          results: [rawRun("r-1", "RUNNING", { outcome_passed: 2 })],
        },
      })
      .mockResolvedValueOnce({
        data: {
          count: 1,
          total_pages: 1,
          results: [rawRun("r-1", "RUNNING", { outcome_passed: 2 })],
        },
      })
      .mockResolvedValueOnce({
        data: {
          count: 1,
          total_pages: 1,
          results: [rawRun("r-1", "RUNNING", { outcome_passed: 5 })],
        },
      })
      .mockResolvedValueOnce({
        data: {
          count: 1,
          total_pages: 1,
          results: [rawRun("r-1", "COMPLETED", { outcome_passed: 10 })],
        },
      });

    const { unmount } = renderHook(() => useEnvironmentRuns(env, null), {
      wrapper: createWrapper(),
    });

    // Flush initial fetch
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(axios.get).toHaveBeenCalledTimes(1);

    // First poll fires at MIN_FALLBACK_POLL_MS (5000ms)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(MIN_FALLBACK_POLL_MS);
    });
    expect(axios.get).toHaveBeenCalledTimes(2);

    // Unchanged response -> backed off to 10000ms, so 5000ms is NOT enough
    await act(async () => {
      await vi.advanceTimersByTimeAsync(MIN_FALLBACK_POLL_MS);
    });
    expect(axios.get).toHaveBeenCalledTimes(2);

    // Remaining 5000ms triggers poll 3 (total 10000ms since poll 2)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(MIN_FALLBACK_POLL_MS);
    });
    expect(axios.get).toHaveBeenCalledTimes(3);

    // Poll 3 advanced outcome_passed 2 -> 5, resetting interval back to 5000ms
    await act(async () => {
      await vi.advanceTimersByTimeAsync(MIN_FALLBACK_POLL_MS);
    });
    expect(axios.get).toHaveBeenCalledTimes(4);

    // Poll 4 settled to COMPLETED -> no further polls even after a long wait
    await act(async () => {
      await vi.advanceTimersByTimeAsync(MIN_FALLBACK_POLL_MS * 12);
    });
    expect(axios.get).toHaveBeenCalledTimes(4);

    unmount();
  });

  // One failed call and a move up the queue behind another environment's run send
  // no update this list takes, so a connected live socket does not end the poll.
  it.each([
    ["page rows", useEnvironmentRuns, MIN_FALLBACK_POLL_MS],
    ["filter index", useRunFilterIndex, ACTIVE_INDEX_POLL_MS],
  ])(
    "polls the %s of an active run on a steady beat while the live socket is connected",
    async (_, useRead, everyMs) => {
      vi.useFakeTimers();
      const socket = vi.spyOn(epoch, "useEpochSocket").mockReturnValue({
        connected: true,
        workspaceConnected: true,
      });
      try {
        const env = { id: "env-1", platform: { runTestId: "rt-1" } };
        const page = (run) => ({
          data: { count: 1, total_pages: 1, results: [run] },
        });
        axios.get
          .mockReset()
          .mockResolvedValueOnce(page(rawRun("r-1", "RUNNING")))
          .mockResolvedValueOnce(page(rawRun("r-1", "RUNNING")))
          .mockResolvedValue(page(rawRun("r-1", "COMPLETED")));
        const { unmount } = renderHook(() => useRead(env, null), {
          wrapper: createWrapper(),
        });
        const wait = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));
        await wait(100);
        expect(axios.get).toHaveBeenCalledTimes(1);

        // An unchanged answer does not slow it down.
        await wait(everyMs);
        expect(axios.get).toHaveBeenCalledTimes(2);
        await wait(everyMs);
        expect(axios.get).toHaveBeenCalledTimes(3);

        // The run ended, so nothing is left to wait for.
        await wait(everyMs * 6);
        expect(axios.get).toHaveBeenCalledTimes(3);
        unmount();
      } finally {
        socket.mockRestore();
      }
    },
  );

  it("backs off active poll intervals exponentially up to the configured ceiling", () => {
    expect(nextActivePollInterval(0)).toBe(ACTIVE_RUN_POLL_MIN_MS);
    expect(nextActivePollInterval(1)).toBe(4000);
    expect(nextActivePollInterval(2)).toBe(8000);
    expect(nextActivePollInterval(3)).toBe(ACTIVE_RUN_POLL_MAX_MS);
    expect(nextActivePollInterval(10)).toBe(ACTIVE_RUN_POLL_MAX_MS);
  });
});
