import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: http.get, post: http.post },
  endpoints: {},
  readQuery: vi.fn(),
}));
// The paths as the generated contract will list them.
vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (template, params = {}) =>
    template.replace(/\{(\w+)\}/g, (_, key) => params[key]),
}));

import {
  TRACK_PATH,
  trackKeys,
  useTrackTopic,
  useTrackedCategories,
} from "../trackApi";

const ok = (result) => ({ data: { status: true, result } });

function hookWrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  // No JSX in a .js file.
  const wrapper = ({ children }) =>
    React.createElement(QueryClientProvider, { client }, children);
  return { client, wrapper };
}

beforeEach(() => {
  http.get.mockReset();
  http.post.mockReset();
});

describe("useTrackTopic", () => {
  it("posts the body unchanged to the track path and returns the result", async () => {
    const result = {
      topic_id: "t1",
      status: "sorting",
      already_exists: false,
      existing: null,
      near_duplicate: null,
    };
    http.post.mockResolvedValue(ok(result));
    const { wrapper } = hookWrapper();
    const { result: hook } = renderHook(() => useTrackTopic(), { wrapper });
    const body = {
      project_id: "p1",
      lens: "want",
      name: "Refunds",
      description: "",
      force: false,
      from: { kind: "insights", config_id: "c", run_id: "r", category_id: "k" },
    };
    await expect(hook.current.mutateAsync(body)).resolves.toEqual(result);
    expect(TRACK_PATH).toBe("/tracer/topics/track/");
    expect(http.post).toHaveBeenCalledWith("/tracer/topics/track/", body);
  });
});

describe("useTrackedCategories", () => {
  it("reads a report's tracked categories out of the result", async () => {
    const tracked = [
      {
        category_id: "c1",
        topic_id: "t1",
        lens: "want",
        name: "Refunds",
        status: "candidate",
        sorting: true,
      },
    ];
    http.get.mockResolvedValue(ok({ tracked }));
    const { client, wrapper } = hookWrapper();
    const { result } = renderHook(() => useTrackedCategories("p1", "cfg-1"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(tracked);
    const [url, options] = http.get.mock.calls[0];
    expect(url).toBe("/tracer/topics/track/");
    expect(options.params).toEqual({ project_id: "p1", config_id: "cfg-1" });
    const [query] = client.getQueryCache().findAll();
    expect(query.queryKey).toEqual(trackKeys.tracked("p1", "cfg-1"));
    expect(query.queryKey).toEqual([
      "topics",
      "track",
      "tracked",
      "p1",
      "cfg-1",
    ]);
    expect(query.meta).toEqual({ errorHandled: true });
  });

  it("reads an answer without a list as nothing tracked", async () => {
    http.get.mockResolvedValue(ok({}));
    const { wrapper } = hookWrapper();
    const { result } = renderHook(() => useTrackedCategories("p1", "cfg-1"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual([]);
  });

  // A row Topics already counts by name says so on load ("Open in Topics"),
  // not only once it was clicked.
  it("keeps the categories Topics counts by name as the report's matches", async () => {
    const match = {
      category_id: "c2",
      topic_id: "t9",
      name: "Orders",
      lens: "want",
      reason: "same_name",
    };
    http.get.mockResolvedValue(ok({ tracked: [], matches: [match] }));
    const { client, wrapper } = hookWrapper();
    const asked = { category_id: "c1", topic_id: "t1", reason: "matches" };
    client.setQueryData(trackKeys.matched("p1", "cfg-1"), { c1: asked });
    const { result } = renderHook(
      () => useTrackedCategories("p1", "cfg-1", { lens: "want" }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const [, options] = http.get.mock.calls[0];
    expect(options.params).toEqual({
      project_id: "p1",
      config_id: "cfg-1",
      lens: "want",
    });
    // The answer to an add stands beside the matches read up front.
    expect(client.getQueryData(trackKeys.matched("p1", "cfg-1"))).toEqual({
      c1: asked,
      c2: match,
    });
  });

  it("reads nothing while disabled or without a report", () => {
    const { wrapper } = hookWrapper();
    renderHook(() => useTrackedCategories("p1", "cfg-1", { enabled: false }), {
      wrapper,
    });
    renderHook(() => useTrackedCategories("p1", null), { wrapper });
    expect(http.get).not.toHaveBeenCalled();
  });
});
