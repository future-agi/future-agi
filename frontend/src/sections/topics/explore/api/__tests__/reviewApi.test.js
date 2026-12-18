import React from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (template, params = {}) =>
    template.replace(/\{(\w+)\}/g, (_, key) => params[key]),
}));
vi.mock("../topicsKeys", () => ({
  topicsKeys: {
    all: ["topics"],
    review: (pid, lens) => ["topics", pid, "review", lens],
  },
  invalidateTopics: vi.fn(),
}));
vi.mock("../../useTopicsRefetchInterval", () => ({
  useTopicsRefetchInterval: () => false,
}));

import axios from "src/utils/axios";
import { invalidateTopics } from "../topicsKeys";
import {
  useReviewDecision,
  useReviewMiniMap,
  useTopicReview,
} from "../reviewApi";

const ITEMS = [
  { id: "r1", lens: "want", name: "Price match request" },
  { id: "r2", lens: "want", name: "Gift cards" },
];
const LIST_KEY = ["topics", "p1", "review", null];

function setup() {
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 }, mutations: { retry: 0 } },
  });
  // A .js file: no JSX.
  const wrapper = ({ children }) =>
    React.createElement(QueryClientProvider, { client }, children);
  return { client, wrapper };
}

beforeEach(() => {
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.post).mockReset();
  vi.mocked(invalidateTopics).mockReset();
});

describe("useTopicReview", () => {
  it("reads every lens's open suggestions without a lens", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { items: ITEMS } },
    });
    const { wrapper } = setup();
    const { result } = renderHook(() => useTopicReview("p1", null), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data.items).toEqual(ITEMS);
    expect(axios.get).toHaveBeenCalledWith("/tracer/topics/review/", {
      params: { project_id: "p1" },
      signal: expect.anything(),
    });
  });

  it("sends the lens when one is named", async () => {
    vi.mocked(axios.get).mockResolvedValue({ data: { result: { items: [] } } });
    const { wrapper } = setup();
    const { result } = renderHook(() => useTopicReview("p1", "short"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith("/tracer/topics/review/", {
      params: { project_id: "p1", lens: "short" },
      signal: expect.anything(),
    });
  });

  it("reads nothing without a project", () => {
    const { wrapper } = setup();
    renderHook(() => useTopicReview(null, null), { wrapper });
    expect(axios.get).not.toHaveBeenCalled();
  });
});

describe("useReviewDecision", () => {
  it.each(["accept", "merge", "ignore"])(
    "takes the item off the list at once on %s and posts the body",
    async (action) => {
      let answer;
      vi.mocked(axios.post).mockReturnValue(
        new Promise((resolve) => {
          answer = resolve;
        }),
      );
      const { client, wrapper } = setup();
      client.setQueryData(LIST_KEY, { items: ITEMS });
      const { result } = renderHook(() => useReviewDecision(), { wrapper });

      let done;
      act(() => {
        done = result.current.mutateAsync({
          projectId: "p1",
          itemId: "r1",
          action,
          into: action === "merge" ? "t9" : null,
        });
      });

      await waitFor(() =>
        expect(client.getQueryData(LIST_KEY).items.map((i) => i.id)).toEqual([
          "r2",
        ]),
      );
      expect(axios.post).toHaveBeenCalledWith("/tracer/topics/review/r1/", {
        action,
        into: action === "merge" ? "t9" : null,
        name: null,
      });
      answer({
        data: {
          result: { topic_id: "t1", taxonomy_version: 2, resort: "none" },
        },
      });
      await expect(done).resolves.toEqual({
        topic_id: "t1",
        taxonomy_version: 2,
        resort: "none",
      });
      await waitFor(() =>
        expect(invalidateTopics).toHaveBeenCalledWith(client, "p1"),
      );
    },
  );

  it("answers a decision without waiting for the reads it refreshes", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: {
        result: { topic_id: "t1", taxonomy_version: 2, resort: "none" },
      },
    });
    // The refresh never ends here: the decision still resolves.
    vi.mocked(invalidateTopics).mockReturnValue(new Promise(() => {}));
    const { wrapper } = setup();
    const { result } = renderHook(() => useReviewDecision(), { wrapper });

    let done;
    await act(async () => {
      done = await result.current.mutateAsync({
        projectId: "p1",
        itemId: "r1",
        action: "accept",
      });
    });

    expect(done).toMatchObject({ topic_id: "t1" });
    expect(invalidateTopics).toHaveBeenCalled();
  });

  it("puts the item back when the server refuses", async () => {
    vi.mocked(axios.post).mockRejectedValue({
      statusCode: 409,
      code: "already_decided",
    });
    const { client, wrapper } = setup();
    client.setQueryData(LIST_KEY, { items: ITEMS });
    const { result } = renderHook(() => useReviewDecision(), { wrapper });

    await act(async () => {
      await expect(
        result.current.mutateAsync({
          projectId: "p1",
          itemId: "r1",
          action: "ignore",
        }),
      ).rejects.toMatchObject({ code: "already_decided" });
    });

    expect(client.getQueryData(LIST_KEY).items).toEqual(ITEMS);
    expect(invalidateTopics).toHaveBeenCalledWith(client, "p1");
  });

  it("leaves the list as it is on reopen", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: {
        result: { topic_id: null, taxonomy_version: 0, resort: "none" },
      },
    });
    const { client, wrapper } = setup();
    client.setQueryData(LIST_KEY, { items: ITEMS });
    const { result } = renderHook(() => useReviewDecision(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({
        projectId: "p1",
        itemId: "r1",
        action: "reopen",
      });
    });
    expect(client.getQueryData(LIST_KEY).items).toEqual(ITEMS);
    expect(axios.post).toHaveBeenCalledWith("/tracer/topics/review/r1/", {
      action: "reopen",
      into: null,
      name: null,
    });
  });
});

describe("useReviewMiniMap", () => {
  it("reads the suggestion's mini-map", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { points: [], island: { centroid: [0, 0], radius: 1 } } },
    });
    const { wrapper } = setup();
    const { result } = renderHook(() => useReviewMiniMap("p1", "r1"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith("/tracer/topics/map/mini/", {
      params: { project_id: "p1", review_id: "r1" },
      signal: expect.anything(),
    });
  });

  it("does not retry a 404", async () => {
    vi.mocked(axios.get).mockRejectedValue({ statusCode: 404 });
    const { wrapper } = setup();
    const { result } = renderHook(() => useReviewMiniMap("p1", "r1"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it("retries a server fault twice", async () => {
    vi.mocked(axios.get).mockRejectedValue({ statusCode: 500 });
    const { wrapper } = setup();
    const { result } = renderHook(() => useReviewMiniMap("p1", "r1"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(axios.get).toHaveBeenCalledTimes(3);
  });

  it("reads nothing without a suggestion", () => {
    const { wrapper } = setup();
    renderHook(() => useReviewMiniMap("p1", null), { wrapper });
    expect(axios.get).not.toHaveBeenCalled();
  });
});
