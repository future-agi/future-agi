import React from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ read: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: {},
  readQuery: (...args) => http.read(...args),
  endpoints: {
    project: {
      insightsConfigs: () => "/configs",
      insightsConfig: (id) => `/configs/${id}`,
      insightsRun: (id) => `/runs/${id}`,
    },
  },
}));

import { useTopicSources, useTopicsOverview } from "../topicsApi";

const ok = (result) => Promise.resolve({ data: { status: true, result } });
const down = () => Promise.reject({ statusCode: 503, message: "down" });

// Each URL's reply; any other read fails.
const serve = (routes) =>
  http.read.mockImplementation((url) => (routes[url] ?? down)());
const urlsRead = () => http.read.mock.calls.map(([url]) => url);

const wrapper = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) =>
    React.createElement(QueryClientProvider, { client }, children);
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
};

const older = {
  id: "r-old",
  status: "completed",
  created_at: "2026-10-10T00:00:00Z",
  finished_at: "2026-10-10T01:00:00Z",
};
const failed = {
  id: "r-new",
  status: "failed",
  created_at: "2026-10-12T00:00:00Z",
  finished_at: null,
};
// The list holds only the failed latest run; the report's own read holds
// its run list, with the older finished run.
const listItem = {
  id: "c1",
  unit: "sessions",
  lens: "usage",
  latest_run: failed,
};
const detail = { ...listItem, runs: [failed, older] };

beforeEach(() => {
  http.read.mockReset();
});

describe("useTopicSources", () => {
  it("reads a report whose latest run is not finished for an older finished run", async () => {
    serve({
      "/configs": () => ok({ configs: [listItem] }),
      "/configs/c1": () => ok(detail),
    });
    const { result } = renderHook(() => useTopicSources("p1"), {
      wrapper: wrapper(),
    });
    await waitFor(() =>
      expect(result.current.sources.want?.run).toEqual(older),
    );
    expect(result.current.sources.want.config).toEqual(detail);
    expect(result.current.isError).toBe(false);
    expect(urlsRead()).toContain("/configs/c1");
  });

  it("reports a failed report read as an error and retries it", async () => {
    let detailUp = false;
    serve({
      "/configs": () => ok({ configs: [listItem] }),
      "/configs/c1": () => (detailUp ? ok(detail) : down()),
    });
    const { result } = renderHook(() => useTopicSources("p1"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    // Without the run list only the failed latest run is known.
    expect(result.current.sources.want.run).toBeNull();

    detailUp = true;
    await act(async () => {
      await result.current.refetch();
    });
    await waitFor(() => expect(result.current.isError).toBe(false));
    expect(result.current.sources.want.run).toEqual(older);
  });
});

describe("useTopicsOverview", () => {
  const latest = {
    id: "r1",
    status: "completed",
    created_at: "2026-10-15T09:44:09Z",
    finished_at: "2026-10-15T09:46:54Z",
  };
  const item = {
    id: "c2",
    unit: "sessions",
    lens: "failures",
    latest_run: latest,
  };
  const runBody = {
    ...latest,
    config_id: "c2",
    sample_size: 108,
    result: {
      totals: { count: 2 },
      categories: [
        { id: "t1", name: "Refunds", level: 1, stats: { count: 2, share: 1 } },
      ],
    },
  };

  it("builds the lens overview from its finished run, with no report read", async () => {
    serve({
      "/configs": () => ok({ configs: [item] }),
      "/runs/r1": () => ok(runBody),
    });
    const { result } = renderHook(() => useTopicsOverview("p1", "short"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.overview).not.toBeNull());
    expect(result.current.isLoading).toBe(false);
    expect(result.current.overview.topics.map((t) => t.id)).toEqual(["t1"]);
    expect(result.current.overview.sample).toMatchObject({
      n: 108,
      report_id: "c2",
      run_id: "r1",
    });
    expect(urlsRead()).not.toContain("/configs/c2");
  });

  it.each([
    [{}, true],
    [{ project_id: "p2" }, false],
    [{ config_id: "another" }, false],
    [{ status: "pending" }, false],
    [{ id: "r1" }, false],
  ])(
    "pins only a completed run owned by the project and lens (%j)",
    async (overrides, accepted) => {
      serve({
        "/configs": () => ok({ configs: [item] }),
        "/runs/r-old": () =>
          ok({ ...runBody, id: "r-old", project_id: "p1", ...overrides }),
      });
      const { result } = renderHook(
        () => useTopicsOverview("p1", "short", "r-old"),
        { wrapper: wrapper() },
      );
      await waitFor(() => expect(result.current.isLoading).toBe(false));
      expect(result.current.run?.id ?? null).toBe(accepted ? "r-old" : null);
      expect(Boolean(result.current.overview)).toBe(accepted);
      expect(urlsRead()).not.toContain("/runs/r1");
    },
  );

  it("keeps the lens's report when only its run read fails", async () => {
    serve({ "/configs": () => ok({ configs: [item] }) });
    const { result } = renderHook(() => useTopicsOverview("p1", "short"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.listOk).toBe(true);
    expect(result.current.source.run).toEqual(latest);
    expect(result.current.run).toBeNull();
  });

  it("is not settled when the report list fails", async () => {
    serve({});
    const { result } = renderHook(() => useTopicsOverview("p1", "short"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.listOk).toBe(false);
    expect(result.current.source).toBeNull();
  });

  it("has no overview for a lens with no report", async () => {
    serve({ "/configs": () => ok({ configs: [item] }) });
    const { result } = renderHook(() => useTopicsOverview("p1", "want"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current).toMatchObject({
      source: null,
      run: null,
      overview: null,
      isError: false,
    });
  });
});
