import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ get: vi.fn() }));
const paths = vi.hoisted(() => ({ apiPath: vi.fn() }));

vi.mock("src/utils/axios", () => ({ default: { get: http.get } }));
vi.mock("src/api/contracts/api-surface", () => ({ apiPath: paths.apiPath }));
vi.mock("../../useTopicsRefetchInterval", () => ({
  useTopicsRefetchInterval: () => false,
}));

import { REFRESH_POLL_MS } from "../refreshing";
import { topicsKeys } from "../topicsKeys";
import {
  DETAIL_SORTING_POLL_MS,
  detailPoll,
  fetchTopicConcentration,
  fetchTopicDetail,
  fetchTopicUnits,
  prefetchTopicDetail,
  topicConcentrationKey,
  topicParams,
  topicRetry,
  useTopicDetail,
  useTopicUnits,
} from "../topicApi";

const SCOPE = {
  start: "2026-12-02T00:00:00.000Z",
  end: "2026-12-09T00:00:00.000Z",
  compare: "prev7",
  filters: [{ column_id: "model", filter_config: { filter_value: "gpt" } }],
  measure: null,
};
const DETAIL = { topic: { id: "t1", name: "Refund status" }, metrics: [] };
// The Topics list's read, naming the topic big or small.
const LIST_KEY = ["topics", "p1", "overview", { lens: "want" }];
const BIG = { topics: [{ id: "t1", sessions: 47900 }] };
const SMALL = { topics: [{ id: "t1", sessions: 1248 }] };
const listed = (list) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(LIST_KEY, list);
  const provide = ({ children }) =>
    React.createElement(QueryClientProvider, { client }, children);
  return provide;
};

const wrapper = ({ children }) =>
  React.createElement(
    QueryClientProvider,
    {
      client: new QueryClient({
        defaultOptions: { queries: { retry: false } },
      }),
    },
    children,
  );

beforeEach(() => {
  vi.clearAllMocks();
  paths.apiPath.mockImplementation((template, params = {}) =>
    template.replace("{topic_id}", params.topic_id),
  );
  http.get.mockResolvedValue({ data: { status: true, result: DETAIL } });
});

describe("topicParams", () => {
  it("sends the filters as JSON and drops nullish values", () => {
    expect(
      topicParams("p1", { ...SCOPE, measure: null, compare: undefined }),
    ).toEqual({
      project_id: "p1",
      start: SCOPE.start,
      end: SCOPE.end,
      filters: JSON.stringify(SCOPE.filters),
    });
    expect(topicParams("p1", {})).toEqual({ project_id: "p1", filters: "[]" });
  });
});

describe("E10 · useTopicDetail", () => {
  it("reads the literal template with the page's scope", async () => {
    const { result } = renderHook(
      () => useTopicDetail("p1", "t1", { ...SCOPE, measure: "ended_badly" }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.data).toEqual(DETAIL));
    expect(paths.apiPath).toHaveBeenCalledWith("/tracer/topics/{topic_id}/", {
      topic_id: "t1",
    });
    const [[url, config]] = http.get.mock.calls;
    expect(url).toBe("/tracer/topics/t1/");
    expect(config.params).toEqual({
      project_id: "p1",
      start: SCOPE.start,
      end: SCOPE.end,
      compare: "prev7",
      measure: "ended_badly",
      filters: JSON.stringify(SCOPE.filters),
    });
  });

  it.each([
    [null, "t1"],
    ["p1", null],
  ])("reads nothing without a project or topic (%s, %s)", (pid, id) => {
    const { result } = renderHook(() => useTopicDetail(pid, id, SCOPE), {
      wrapper,
    });
    expect(result.current.fetchStatus).toBe("idle");
    expect(http.get).not.toHaveBeenCalled();
  });

  it("reads nothing when switched off", () => {
    renderHook(() => useTopicDetail("p1", "t1", { ...SCOPE, enabled: false }), {
      wrapper,
    });
    expect(http.get).not.toHaveBeenCalled();
  });

  it("keys under the project's topic key", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const own = ({ children }) =>
      React.createElement(QueryClientProvider, { client }, children);
    renderHook(() => useTopicDetail("p1", "t1", SCOPE), { wrapper: own });
    await waitFor(() => expect(http.get).toHaveBeenCalled());
    const [query] = client.getQueryCache().getAll();
    expect(query.queryKey).toEqual(
      topicsKeys.topic("p1", "t1", {
        start: SCOPE.start,
        end: SCOPE.end,
        compare: "prev7",
        measure: null,
        filters: SCOPE.filters,
      }),
    );
    expect(query.queryKey.slice(0, 2)).toEqual(["topics", "p1"]);
  });

  it("returns null when the result is missing", async () => {
    http.get.mockResolvedValue({ data: {} });
    expect(await fetchTopicDetail("p1", "t1", SCOPE)).toBeNull();
  });
});

describe("retry", () => {
  it.each([402, 403, 404, 409])("never retries a %s", (status) => {
    expect(topicRetry(0, { statusCode: status })).toBe(false);
    expect(topicRetry(0, { response: { status } })).toBe(false);
  });

  it("retries anything else up to twice", () => {
    expect(topicRetry(0, { statusCode: 500 })).toBe(true);
    expect(topicRetry(1, new Error("network"))).toBe(true);
    expect(topicRetry(2, { statusCode: 500 })).toBe(false);
  });
});

// QA: after a split the Topics list hid the source topic while its page,
// read once, still said it kept its place until the parts finished.
describe("detailPoll", () => {
  const splitting = {
    topic: {
      id: "t1",
      chips: ["sorting"],
      origin_ref: { split_into: ["a", "b"] },
    },
  };

  it("reads again every few seconds while the topic sorts", () => {
    expect(detailPoll({ data: splitting, dataUpdateCount: 1 }, false)).toBe(
      DETAIL_SORTING_POLL_MS,
    );
    expect(
      detailPoll({ data: { topic: { id: "t1", sorting: {} } } }, 10000),
    ).toBe(DETAIL_SORTING_POLL_MS);
  });

  it("falls back to the auto refresh once the sort is done", () => {
    const done = { topic: { id: "t1", chips: [], sorting: null } };
    expect(detailPoll({ data: done, dataUpdateCount: 2 }, false)).toBe(false);
    expect(detailPoll({ data: done, dataUpdateCount: 2 }, 10000)).toBe(10000);
  });

  it("stops polling a failed read or a sort that never finishes", () => {
    expect(detailPoll({ data: splitting, error: new Error("x") }, false)).toBe(
      false,
    );
    expect(detailPoll({ data: splitting, dataUpdateCount: 60 }, false)).toBe(
      false,
    );
  });

  it("is the page read's interval", async () => {
    http.get.mockResolvedValue({ data: { status: true, result: splitting } });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const provide = ({ children }) =>
      React.createElement(QueryClientProvider, { client }, children);
    const { result } = renderHook(() => useTopicDetail("p1", "t1", SCOPE), {
      wrapper: provide,
    });
    await waitFor(() => expect(result.current.data).toEqual(splitting));
    const [query] = client.getQueryCache().getAll();
    expect(query.options.refetchInterval(query)).toBe(DETAIL_SORTING_POLL_MS);
  });

  // After a new batch the page is answered with its last build: its strip
  // read an older count than the live rows below it until a reload.
  it("reads again while a newer page is built, then goes back to the auto refresh", () => {
    const behind = { ...DETAIL, refreshing: true };
    expect(detailPoll({ data: behind, dataUpdateCount: 1 }, 60000)).toBe(
      REFRESH_POLL_MS,
    );
    expect(detailPoll({ data: DETAIL, dataUpdateCount: 2 }, 60000)).toBe(60000);
    expect(detailPoll({ data: behind, dataUpdateCount: 24 }, false)).toBe(
      false,
    );
  });

  it("keeps the page on the screen when asking for the newer one fails", async () => {
    http.get
      .mockResolvedValueOnce({
        data: { result: { ...DETAIL, refreshing: true } },
      })
      .mockRejectedValue({ response: { status: 502 } });
    const { result } = renderHook(() => useTopicDetail("p1", "t1", SCOPE), {
      wrapper,
    });
    await waitFor(() => expect(result.current.data?.refreshing).toBe(true));
    await result.current.refetch();
    await waitFor(() => expect(result.current.data.refreshing).toBe(false));
    expect(result.current.isError).toBe(false);
    expect(result.current.data.topic).toEqual(DETAIL.topic);
  });
});

describe("E10b · one card", () => {
  it("sends the property as JSON and the kind", async () => {
    http.get.mockResolvedValue({
      data: { result: { card: { kind: "incidence", values: [] } } },
    });
    const property = { key: "prompt_version", type: "system" };
    const card = await fetchTopicConcentration("p1", "t1", {
      property,
      kind: "incidence",
      start: SCOPE.start,
      end: SCOPE.end,
      filters: [],
      measure: "ended_badly",
    });
    expect(card).toEqual({ kind: "incidence", values: [] });
    expect(paths.apiPath).toHaveBeenCalledWith(
      "/tracer/topics/{topic_id}/concentration/",
      { topic_id: "t1" },
    );
    const [[url, config]] = http.get.mock.calls;
    expect(url).toBe("/tracer/topics/t1/concentration/");
    expect(config.params).toEqual({
      project_id: "p1",
      start: SCOPE.start,
      end: SCOPE.end,
      measure: "ended_badly",
      filters: "[]",
      property: JSON.stringify(property),
      kind: "incidence",
    });
  });

  it("keys a card under the topic, by property and kind", () => {
    const key = topicConcentrationKey("p1", "t1", {
      property: { key: "env" },
      kind: "measure",
    });
    expect(key.slice(0, 3)).toEqual(["topics", "p1", "topic"]);
    expect(key.slice(-3)).toEqual(["concentration", "env", "measure"]);
  });
});

describe("E10u · the topic's units", () => {
  it("reads the literal template with the limit", async () => {
    http.get.mockResolvedValue({
      data: {
        result: { unit: "sessions", unit_ids: ["u1"], truncated: false },
      },
    });
    const found = await fetchTopicUnits("p1", "t1", {
      start: SCOPE.start,
      end: SCOPE.end,
      filters: SCOPE.filters,
      limit: 1000,
    });
    expect(found.unit_ids).toEqual(["u1"]);
    expect(paths.apiPath).toHaveBeenCalledWith(
      "/tracer/topics/{topic_id}/units/",
      { topic_id: "t1" },
    );
    const [[, config]] = http.get.mock.calls;
    expect(config.params).toEqual({
      project_id: "p1",
      start: SCOPE.start,
      end: SCOPE.end,
      filters: JSON.stringify(SCOPE.filters),
      limit: 1000,
    });
  });

  it("is opt-in", () => {
    renderHook(() => useTopicUnits("p1", "t1", SCOPE, { enabled: false }), {
      wrapper,
    });
    expect(http.get).not.toHaveBeenCalled();
  });

  it("reads a big topic's header and strip beside the page and shows them until the page has read", async () => {
    const HEAD = { ...DETAIL, partial: true };
    let finish;
    http.get.mockImplementation((url, config) =>
      config.params.part === "head"
        ? Promise.resolve({ data: { status: true, result: HEAD } })
        : new Promise((resolve) => {
            finish = () => resolve({ data: { status: true, result: DETAIL } });
          }),
    );
    const { result } = renderHook(
      () => useTopicDetail("p1", "t1", { ...SCOPE, filters: [] }),
      { wrapper: listed(BIG) },
    );
    await waitFor(() => expect(result.current.partial).toBe(true));
    expect(result.current.data).toEqual(HEAD);
    expect(result.current.isLoading).toBe(false);
    const parts = http.get.mock.calls.map(([, config]) => config.params.part);
    expect(parts).toEqual([undefined, "head"]);
    finish();
    await waitFor(() => expect(result.current.data).toEqual(DETAIL));
    expect(result.current.partial).toBeUndefined();
  });

  // A small topic's whole page is as quick as its head: one read, and the
  // same under filters.
  it("reads a small topic, or any under filters, in one read", async () => {
    const { result } = renderHook(
      () => useTopicDetail("p1", "t1", { ...SCOPE, filters: [] }),
      { wrapper: listed(SMALL) },
    );
    await waitFor(() => expect(result.current.data).toEqual(DETAIL));
    expect(http.get.mock.calls.map(([, c]) => c.params.part)).toEqual([
      undefined,
    ]);
    http.get.mockClear();
    const filtered = renderHook(() => useTopicDetail("p1", "t1", SCOPE), {
      wrapper: listed(BIG),
    });
    await waitFor(() => expect(filtered.result.current.data).toEqual(DETAIL));
    expect(http.get.mock.calls.map(([, c]) => c.params.part)).toEqual([
      undefined,
    ]);
  });

  it("starts both reads ahead on the keys the page reads", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    client.setQueryData(LIST_KEY, BIG);
    const noFilters = { ...SCOPE, filters: [] };
    await prefetchTopicDetail(client, "p1", "t1", noFilters);
    const queries = client.getQueryCache().getAll();
    const keys = queries.map((query) => JSON.stringify(query.queryKey));
    const page = topicsKeys.topic("p1", "t1", {
      start: SCOPE.start,
      end: SCOPE.end,
      compare: "prev7",
      measure: null,
      filters: [],
    });
    expect(keys).toContain(JSON.stringify(page));
    expect(keys).toContain(JSON.stringify([...page, "head"]));
    expect(
      http.get.mock.calls.map(([, config]) => config.params.part).sort(),
    ).toEqual(["head", undefined]);
    expect(
      http.get.mock.calls.every(
        ([, config]) => config.upgradeRefusalHandled === true,
      ),
    ).toBe(true);
  });

  it("shows a topic the early read found missing without asking again", async () => {
    http.get.mockRejectedValue({ statusCode: 404 });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const noFilters = { ...SCOPE, filters: [] };
    await prefetchTopicDetail(client, "p1", "t1", noFilters);
    expect(http.get).toHaveBeenCalledTimes(1);
    const own = ({ children }) =>
      React.createElement(QueryClientProvider, { client }, children);
    const { result } = renderHook(() => useTopicDetail("p1", "t1", noFilters), {
      wrapper: own,
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toEqual({ statusCode: 404 });
    // The page mounted on the early read's answer: one read in all.
    expect(http.get).toHaveBeenCalledTimes(1);
  });

  it("turns a missing path into a failed read, not a throw at render", async () => {
    paths.apiPath.mockImplementation(() => {
      throw new Error("API path is not in generated contract");
    });
    // Resolving the path happens inside the request.
    const pending = fetchTopicDetail("p1", "t1", SCOPE);
    await expect(pending).rejects.toThrow(/generated contract/);
    expect(() =>
      renderHook(() => useTopicDetail("p1", "t1", SCOPE), { wrapper }),
    ).not.toThrow();
  });
});
