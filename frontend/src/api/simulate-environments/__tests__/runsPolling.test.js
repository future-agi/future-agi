import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import {
  ACTIVE_RUN_POLL_MAX_MS,
  ACTIVE_RUN_POLL_MIN_MS,
  listRunFilterIndex,
  nextActivePollInterval,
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

const rawRun = (id, status = "COMPLETED") => ({
  id,
  status,
  start_time: "2026-12-19T00:00:00Z",
});

describe("runs filter index incremental polling and backoff", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("fetches all pages on initial load, then polls only page 1 on subsequent refreshes", async () => {
    axios.get
      .mockResolvedValueOnce({
        data: {
          count: 1500,
          total_pages: 3,
          results: [rawRun("r-1", "RUNNING")],
        },
      })
      .mockResolvedValueOnce({
        data: { count: 1500, total_pages: 3, results: [rawRun("r-2")] },
      })
      .mockResolvedValueOnce({
        data: { count: 1500, total_pages: 3, results: [rawRun("r-3")] },
      });

    const initial = await listRunFilterIndex("rt-1");
    expect(axios.get).toHaveBeenCalledTimes(3);
    expect(initial.runs.map((r) => r.id)).toEqual(["r-1", "r-2", "r-3"]);

    axios.get.mockClear();
    axios.get.mockResolvedValueOnce({
      data: {
        count: 1500,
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

  it("refreshes older active runs by targeted ids without refetching immutable pages", async () => {
    const previous = {
      count: 1500,
      runs: [
        { id: "r-1", executionId: "r-1", executionStatus: "completed" },
        { id: "r-old", executionId: "r-old", executionStatus: "running" },
      ],
    };

    axios.get
      .mockResolvedValueOnce({
        data: {
          count: 1500,
          total_pages: 3,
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
    expect(axios.get.mock.calls[1][1].params.ids).toBe("r-old");
    expect(refreshed.runs.find((r) => r.id === "r-old").executionStatus).toBe(
      "completed",
    );
  });

  it("backs off active poll intervals exponentially up to the configured ceiling", () => {
    expect(nextActivePollInterval(0)).toBe(ACTIVE_RUN_POLL_MIN_MS);
    expect(nextActivePollInterval(1)).toBe(4000);
    expect(nextActivePollInterval(2)).toBe(8000);
    expect(nextActivePollInterval(3)).toBe(ACTIVE_RUN_POLL_MAX_MS);
    expect(nextActivePollInterval(10)).toBe(ACTIVE_RUN_POLL_MAX_MS);
  });
});
