import React from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const paths = vi.hoisted(() => ({ apiPath: vi.fn() }));
const keys = vi.hoisted(() => ({ invalidateTopics: vi.fn() }));
// The hub's refresh interval, as useTopicsRefetchInterval gives it.
const hub = vi.hoisted(() => ({ interval: false }));

vi.mock("src/utils/axios", () => ({
  default: { get: http.get, post: http.post },
}));
vi.mock("src/api/contracts/api-surface", () => ({ apiPath: paths.apiPath }));
vi.mock("../../useTopicsRefetchInterval", () => ({
  useTopicsRefetchInterval: () => hub.interval,
}));
vi.mock("../topicsKeys", async () => {
  const actual = await vi.importActual("../topicsKeys");
  return { ...actual, invalidateTopics: keys.invalidateTopics };
});

import { topicsKeys } from "../topicsKeys";
import {
  errorCode,
  errorMessage,
  errorStatus,
  fetchTopicSessions,
  postRootCause,
  readingQuery,
  sessionsParams,
  tracesQuery,
  useRootCause,
  useTopicSessions,
  useTranscript,
} from "../topicSessionsApi";

const FILTERS = [
  {
    column_id: "model",
    filter_config: {
      filter_type: "text",
      filter_op: "equals",
      filter_value: "x",
    },
  },
];

let client;
const wrapper = ({ children }) =>
  React.createElement(QueryClientProvider, { client }, children);

beforeEach(() => {
  vi.clearAllMocks();
  hub.interval = false;
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  paths.apiPath.mockImplementation((template, params = {}) =>
    Object.entries(params).reduce(
      (path, [key, value]) => path.replace(`{${key}}`, value),
      template,
    ),
  );
  http.get.mockResolvedValue({
    data: { status: true, result: { total: 1, rows: [] } },
  });
  http.post.mockResolvedValue({
    data: { status: true, result: { text: "Cause" } },
  });
});

describe("sessionsParams", () => {
  it("sends the filters as a JSON string and leaves empty values out", () => {
    expect(
      sessionsParams("p1", {
        kind: "examples",
        start: "2026-12-02T00:00:00Z",
        end: "2026-12-09T00:00:00Z",
        filters: FILTERS,
        sub_topic_id: null,
        cursor: "",
        page_size: 0,
      }),
    ).toEqual({
      project_id: "p1",
      kind: "examples",
      start: "2026-12-02T00:00:00Z",
      end: "2026-12-09T00:00:00Z",
      page_size: 0,
      filters: JSON.stringify(FILTERS),
    });
    expect(sessionsParams("p1", { filters: [] })).toEqual({
      project_id: "p1",
      kind: "all",
    });
  });

  it("sends a switch only when it is on", () => {
    expect(
      sessionsParams("p1", { kind: "ids", outcomes: true, words: false }),
    ).toEqual({ project_id: "p1", kind: "ids", outcomes: true });
  });
});

describe("useTopicSessions", () => {
  it("reads E11 by its contract template and keys under topicsKeys.sessions", async () => {
    const { result } = renderHook(
      () =>
        useTopicSessions("p1", "t1", {
          kind: "ended_badly",
          page_size: 0,
          filters: FILTERS,
        }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(paths.apiPath).toHaveBeenCalledWith(
      "/tracer/topics/{topic_id}/sessions/",
      { topic_id: "t1" },
    );
    const [[url, config]] = http.get.mock.calls;
    expect(url).toBe("/tracer/topics/t1/sessions/");
    expect(config.params).toEqual({
      project_id: "p1",
      kind: "ended_badly",
      page_size: 0,
      filters: JSON.stringify(FILTERS),
    });
    const [query] = client.getQueryCache().getAll();
    expect(query.queryKey).toEqual(
      topicsKeys.sessions("p1", "t1", {
        kind: "ended_badly",
        page_size: 0,
        filters: JSON.stringify(FILTERS),
      }),
    );
    expect(query.queryKey.slice(0, 2)).toEqual(["topics", "p1"]);
  });

  it("reads nothing without a project or a topic", () => {
    renderHook(() => useTopicSessions("p1", null, { kind: "all" }), {
      wrapper,
    });
    renderHook(() => useTopicSessions(null, "t1", { kind: "all" }), {
      wrapper,
    });
    renderHook(() => useTopicSessions("p1", "t1", { enabled: false }), {
      wrapper,
    });
    expect(http.get).not.toHaveBeenCalled();
  });

  it("returns the result", async () => {
    await expect(
      fetchTopicSessions("p1", "t1", { kind: "all" }),
    ).resolves.toEqual({
      total: 1,
      rows: [],
    });
  });

  // The observer's options, as the hook asked for them.
  const observed = () =>
    client.getQueryCache().getAll()[0].observers[0].options;

  it("keeps the hub's refresh by default", async () => {
    hub.interval = 600_000;
    const { result } = renderHook(
      () => useTopicSessions("p1", "t1", { kind: "all" }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(observed().refetchInterval).toBe(600_000);
  });

  it("stops refreshing with refetch false, and sends no refetch param", async () => {
    hub.interval = 600_000;
    const { result } = renderHook(
      () => useTopicSessions("p1", "t1", { kind: "examples", refetch: false }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(observed().refetchInterval).toBe(false);
    expect(http.get.mock.calls[0][1].params).toEqual({
      project_id: "p1",
      kind: "examples",
    });
    expect(client.getQueryCache().getAll()[0].queryKey).toEqual(
      topicsKeys.sessions("p1", "t1", { kind: "examples" }),
    );
  });
});

describe("useTranscript", () => {
  it("reads E12 with the project, unit and lens", async () => {
    http.get.mockResolvedValue({ data: { result: { unit_id: "u1" } } });
    const { result } = renderHook(() => useTranscript("p1", "u1", "short"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.data).toEqual({ unit_id: "u1" }));
    expect(paths.apiPath).toHaveBeenCalledWith("/tracer/topics/transcript/");
    expect(http.get.mock.calls[0][1].params).toEqual({
      project_id: "p1",
      unit_id: "u1",
      lens: "short",
    });
    const [query] = client.getQueryCache().getAll();
    expect(query.queryKey.slice(0, 4)).toEqual(
      topicsKeys.transcript("p1", "u1"),
    );
  });

  it("does not retry a unit that is gone", async () => {
    client = new QueryClient();
    http.get.mockRejectedValue({ statusCode: 404, message: "gone" });
    const { result } = renderHook(() => useTranscript("p1", "u1", "want"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(http.get).toHaveBeenCalledTimes(1);
  });
});

describe("a reading without its words", () => {
  beforeEach(() => {
    http.get.mockResolvedValue({
      data: { result: { exchanges: [{ turn: 1, trace_id: "t-1" }] } },
    });
  });

  it("is asked for without them, and a refusal is not told of", async () => {
    await client.fetchQuery(readingQuery("p1", "u1"));
    const [[url, config]] = http.get.mock.calls;
    expect(url).toBe("/tracer/topics/transcript/");
    expect(config).toMatchObject({ upgradeRefusalHandled: true });
    expect(config.params).toEqual({
      project_id: "p1",
      unit_id: "u1",
      lens: "want",
      words: false,
    });
  });

  it("reads every trace of the conversation only when somebody asks", async () => {
    const every = await client.fetchQuery(tracesQuery("p1", "u1"));
    expect(every).toEqual([{ turn: 1, trace_id: "t-1" }]);
    expect(http.get.mock.calls[0][1].params).toMatchObject({
      words: false,
      all_traces: true,
    });
  });

  it("is refreshed by whatever refreshes the conversation", () => {
    const whole = topicsKeys.transcript("p1", "u1", "want");
    [readingQuery("p1", "u1", "want"), tracesQuery("p1", "u1")].forEach(
      ({ queryKey }) => {
        expect(queryKey.slice(0, whole.length)).toEqual(whole);
        expect(queryKey).not.toEqual(whole);
      },
    );
  });
});

describe("useRootCause", () => {
  it("posts E13 and refreshes the project's topics", async () => {
    const { result } = renderHook(() => useRootCause(), { wrapper });
    await act(() =>
      result.current.mutateAsync({
        projectId: "p1",
        topicId: "t1",
        refresh: true,
      }),
    );
    expect(paths.apiPath).toHaveBeenCalledWith(
      "/tracer/topics/{topic_id}/root-cause/",
      { topic_id: "t1" },
    );
    expect(http.post).toHaveBeenCalledWith("/tracer/topics/t1/root-cause/", {
      project_id: "p1",
      refresh: true,
    });
    expect(keys.invalidateTopics).toHaveBeenCalledWith(client, "p1");
  });

  it("sends refresh false by default", async () => {
    await postRootCause({ projectId: "p1", topicId: "t1" });
    expect(http.post.mock.calls[0][1]).toEqual({
      project_id: "p1",
      refresh: false,
    });
  });
});

describe("errors", () => {
  it("reads the status, code and message of a refused request", () => {
    const error = {
      statusCode: 409,
      code: "needs_sorting",
      message: "Wait for sorting.",
    };
    expect(errorStatus(error)).toBe(409);
    expect(errorCode(error)).toBe("needs_sorting");
    expect(errorMessage(error, "fallback")).toBe("Wait for sorting.");
    expect(errorMessage({}, "fallback")).toBe("fallback");
    expect(errorStatus(null)).toBeNull();
  });
});
