import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (path, params) => path.replace("{view}", params?.view ?? ""),
}));
vi.mock("../../api/configApi", () => ({
  errorStatus: (error) => error?.response?.status ?? null,
}));
vi.mock("../liveCohort", () => ({ cohortCacheParams: (params) => params }));

import axios from "src/utils/axios";
import { SORTING_POLL_MS, sortingPoll, useLiveRead } from "../liveApi";

function wrapper({ children }) {
  const client = new QueryClient();
  return React.createElement(QueryClientProvider, { client }, children);
}

const answer = (state) =>
  Promise.resolve({
    data: { status: true, result: { view: "spend", state, items: [] } },
  });

beforeEach(() => {
  vi.mocked(axios.get).mockReset();
});

describe("useLiveRead freshness", () => {
  it.each([
    ["cannot_draw", true],
    ["sorting", true],
    ["ok", false],
    ["weak", false],
  ])(
    "an explore answer in state %s is stale at once: %s",
    async (state, stale) => {
      vi.mocked(axios.get).mockReturnValue(answer(state));
      const { result } = renderHook(
        () => useLiveRead("explore", { project_id: "p1", view: "spend" }),
        { wrapper },
      );
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(result.current.data.state).toBe(state);
      expect(result.current.isStale).toBe(stale);
    },
  );

  it("keeps any other read fresh for a while, whatever it says", async () => {
    vi.mocked(axios.get).mockReturnValue(answer("cannot_draw"));
    const { result } = renderHook(
      () => useLiveRead("overview", { project_id: "p1" }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.isStale).toBe(false);
  });
});

// A topic just added kept "Sorting" on its row after the server had
// finished: the list was not read again until a reload.
describe("the Topics list while a topic sorts in", () => {
  const state = (sorting, dataUpdateCount = 1, error = null) => ({
    data: {
      topics: [
        { id: "t1", sorting },
        { id: "t2", sorting: null },
      ],
    },
    dataUpdateCount,
    error,
  });

  it("reads the list again until no topic is sorting", () => {
    const sorting = { done: 0, total: 0, pct: 0 };
    expect(sortingPoll("overview", state(sorting))).toBe(SORTING_POLL_MS);
    expect(sortingPoll("overview", state(null))).toBe(false);
    // Only the list polls, never while its read fails, and not forever.
    expect(sortingPoll("changes", state(sorting))).toBe(false);
    expect(sortingPoll("overview", state(sorting, 1, new Error()))).toBe(false);
    expect(sortingPoll("overview", state(sorting, 60))).toBe(false);
  });
});

describe("what Simulate found for each topic's fix", () => {
  it("reads the lens's results", async () => {
    const results = [{ topic_id: "t1", with_fix: 0.88, was: 0.61 }];
    vi.mocked(axios.get).mockReturnValue(
      Promise.resolve({
        data: { status: true, result: { lens: "short", results } },
      }),
    );
    const { result } = renderHook(
      () => useLiveRead("simulations", { project_id: "p1", lens: "short" }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data.results).toEqual(results);
    const [url, { params }] = vi.mocked(axios.get).mock.calls[0];
    expect(url).toBe("/tracer/topics/simulations/");
    expect(params).toMatchObject({ project_id: "p1", lens: "short" });
  });
});
