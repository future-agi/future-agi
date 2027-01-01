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
import {
  REFRESH_POLL_MS,
  REFRESH_POLLS,
  refreshPoll,
} from "../../api/refreshing";
import {
  MAP_POLL_MS,
  SORTING_POLL_MS,
  mapPoll,
  prefetchLiveRead,
  sortingPoll,
  useLiveRead,
} from "../liveApi";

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

// A map past its time is served at once while the next one is built: the
// page asks again until that one answers, without a reload.
describe("a map served while a newer one is built", () => {
  const map = (meta) => ({
    data: { status: true, result: { meta: { state: "ok", ...meta } } },
  });
  const read = () =>
    renderHook(() => useLiveRead("map", { project_id: "p1", lens: "want" }), {
      wrapper,
    });

  it("is asked for again only while the server says one is coming", () => {
    const state = (meta, dataUpdateCount = 1, error = null) => ({
      data: { meta: { state: "ok", ...meta } },
      dataUpdateCount,
      error,
    });
    expect(mapPoll(state({ refreshing: true }))).toBe(MAP_POLL_MS);
    expect(mapPoll(state({ refreshing: false }))).toBe(false);
    expect(mapPoll(state({}))).toBe(false);
    expect(mapPoll(state({ refreshing: true }, 24))).toBe(false);
    expect(mapPoll(state({ refreshing: true }, 1, new Error()))).toBe(false);
    // As before: a grouping still sorting, and a first layout on its way.
    expect(mapPoll(state({ state: "sorting" }))).toBe(MAP_POLL_MS);
    expect(mapPoll(state({ state: "no_layout", layout_queued: true }))).toBe(
      MAP_POLL_MS,
    );
    expect(mapPoll(state({ state: "no_layout" }))).toBe(false);
  });

  it("takes the newer map on the page", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.mocked(axios.get)
        .mockResolvedValueOnce(map({ refreshing: true, total: 6 }))
        .mockResolvedValue(map({ refreshing: false, total: 7 }));
      const { result } = read();
      await waitFor(() => expect(result.current.data?.meta.total).toBe(6));
      await vi.advanceTimersByTimeAsync(MAP_POLL_MS);
      await waitFor(() => expect(result.current.data.meta.total).toBe(7));
      await vi.advanceTimersByTimeAsync(3 * MAP_POLL_MS);
      expect(axios.get).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the map on the page when asking again fails", async () => {
    vi.mocked(axios.get)
      .mockResolvedValueOnce(map({ refreshing: true, total: 6 }))
      .mockRejectedValueOnce({ response: { status: 502 } });
    const { result } = read();
    await waitFor(() => expect(result.current.data?.meta.total).toBe(6));
    expect(result.current.isError).toBe(false);
    await result.current.refetch();
    await waitFor(() =>
      expect(result.current.data.meta.refreshing).toBe(false),
    );
    expect(result.current.isError).toBe(false);
    expect(result.current.data.meta.total).toBe(6);
  });

  it("still says so when the reader may no longer see it", async () => {
    vi.mocked(axios.get)
      .mockResolvedValueOnce(map({ refreshing: true, total: 6 }))
      .mockRejectedValueOnce({ response: { status: 403 } });
    const { result } = read();
    await waitFor(() => expect(result.current.data?.meta.total).toBe(6));
    expect(result.current.isError).toBe(false);
    await result.current.refetch();
    await waitFor(() => expect(result.current.isError).toBe(true));
  });
});

// After a new batch of sessions the list and the cards are answered with
// their last build, and nothing said so: the numbers stayed up to 15 minutes
// behind the page's own live rows until a reload.
describe.each(["overview", "changes"])(
  "the %s served while a newer one is built",
  (kind) => {
    const page = (body) => ({ data: { status: true, result: body } });
    const read = () =>
      renderHook(() => useLiveRead(kind, { project_id: "p1", lens: "want" }), {
        wrapper,
      });

    it("is asked for again until the newer one is in, then no more", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        vi.mocked(axios.get)
          .mockResolvedValueOnce(page({ n: 6, refreshing: true }))
          .mockResolvedValueOnce(page({ n: 6, refreshing: true }))
          .mockResolvedValue(page({ n: 7 }));
        const { result } = read();
        await waitFor(() => expect(result.current.data?.n).toBe(6));
        await vi.advanceTimersByTimeAsync(REFRESH_POLL_MS);
        await vi.advanceTimersByTimeAsync(REFRESH_POLL_MS);
        await waitFor(() => expect(result.current.data.n).toBe(7));
        await vi.advanceTimersByTimeAsync(3 * REFRESH_POLL_MS);
        expect(axios.get).toHaveBeenCalledTimes(3);
      } finally {
        vi.useRealTimers();
      }
    });

    it("stays on the page when asking again fails, unless it is refused", async () => {
      vi.mocked(axios.get)
        .mockResolvedValueOnce(page({ n: 6, refreshing: true }))
        .mockRejectedValueOnce({ response: { status: 502 } })
        .mockRejectedValue({ response: { status: 403 } });
      const { result } = read();
      await waitFor(() => expect(result.current.data?.n).toBe(6));
      await result.current.refetch();
      await waitFor(() => expect(result.current.data.refreshing).toBe(false));
      expect(result.current.data.n).toBe(6);
      expect(result.current.isError).toBe(false);
      // It is no longer waited for: this read is the page's own.
      await result.current.refetch();
      await waitFor(() => expect(result.current.isError).toBe(true));
    });
  },
);

describe("refreshPoll", () => {
  const state = (data, dataUpdateCount = 1, error = null) => ({
    data,
    dataUpdateCount,
    error,
  });

  it("polls only an answer that says a newer one is coming, and not for ever", () => {
    expect(refreshPoll(state({ refreshing: true }))).toBe(REFRESH_POLL_MS);
    expect(refreshPoll(state({ meta: { refreshing: true } }))).toBe(
      REFRESH_POLL_MS,
    );
    expect(refreshPoll(state({ refreshing: false }))).toBe(false);
    expect(refreshPoll(state({}))).toBe(false);
    expect(refreshPoll(state(undefined, 0))).toBe(false);
    expect(refreshPoll(state({ refreshing: true }, REFRESH_POLLS))).toBe(false);
    expect(refreshPoll(state({ refreshing: true }, 1, new Error()))).toBe(
      false,
    );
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

  it("forwards quiet request options on useLiveRead and defaults them on prefetchLiveRead", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { status: true, result: { billed: true } },
    });
    const { result } = renderHook(
      () =>
        useLiveRead("pricing", { project_id: "p1" }, true, {
          upgradeRefusalHandled: true,
        }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(vi.mocked(axios.get).mock.calls[0][1]).toMatchObject({
      upgradeRefusalHandled: true,
    });

    vi.mocked(axios.get).mockClear();
    const client = new QueryClient();
    await prefetchLiveRead(client, "map", { project_id: "p1", lens: "want" });
    expect(vi.mocked(axios.get).mock.calls[0][1]).toMatchObject({
      upgradeRefusalHandled: true,
    });
  });
});
