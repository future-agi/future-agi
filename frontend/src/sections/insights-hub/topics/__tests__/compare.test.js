import React from "react";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ read: vi.fn() }));
const flag = vi.hoisted(() => ({ on: true }));

vi.mock("src/utils/axios", () => ({
  default: {},
  readQuery: (...args) => http.read(...args),
  endpoints: {
    project: {
      insightsConfig: (id) => `/configs/${id}`,
      insightsRun: (id) => `/runs/${id}`,
    },
  },
}));

vi.mock("../../topicsExploreFlag", () => ({
  useTopicsExploreEnabled: () => flag.on,
}));

import {
  HISTORY_READS,
  RUN_LIST_LIMIT,
  factsFromStats,
  previousCompletedRun,
  usePreviousReport,
} from "../compare";

const ok = (result) => Promise.resolve({ data: { status: true, result } });
const down = () => Promise.reject({ statusCode: 503, message: "down" });
const serve = (routes) =>
  http.read.mockImplementation((url) => (routes[url] ?? down)());

const wrapper = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) =>
    React.createElement(QueryClientProvider, { client }, children);
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
};

const runAt = (id, status, created_at) => ({
  id,
  status,
  created_at,
  finished_at: status === "completed" ? created_at : null,
});

const current = runAt("r3", "completed", "2026-10-15T00:00:00Z");
const failed = runAt("r2", "failed", "2026-10-14T00:00:00Z");
const older = runAt("r1", "completed", "2026-10-12T00:00:00Z");
const oldest = runAt("r0", "completed", "2026-10-10T00:00:00Z");
const later = runAt("r4", "completed", "2026-10-16T00:00:00Z");
// The run list is newest first.
const config = { id: "c1", runs: [later, current, failed, older, oldest] };
// Runs after every one above, filling a run list.
const newerRuns = (count) =>
  Array.from({ length: count }, (_, i) =>
    runAt(`n${i}`, "completed", "2026-11-01T00:00:00Z"),
  );
const urls = () => http.read.mock.calls.map(([url]) => url);

beforeEach(() => {
  http.read.mockReset();
  flag.on = true;
});

describe("previousCompletedRun", () => {
  it("skips unfinished and later runs", () => {
    expect(previousCompletedRun(config, current)).toBe(older);
  });

  it("has none for the first run or without a run list", () => {
    expect(previousCompletedRun(config, oldest)).toBeNull();
    expect(previousCompletedRun({ id: "c1" }, current)).toBeNull();
    expect(previousCompletedRun(config, null)).toBeNull();
  });

  it("cannot rule out an earlier run past a full list", () => {
    expect(
      previousCompletedRun({ runs: newerRuns(RUN_LIST_LIMIT) }, current),
    ).toBeUndefined();
    expect(
      previousCompletedRun({ runs: newerRuns(RUN_LIST_LIMIT - 1) }, current),
    ).toBeNull();
    expect(
      previousCompletedRun(
        { runs: [...newerRuns(RUN_LIST_LIMIT - 1), older] },
        current,
      ),
    ).toBe(older);
  });
});

describe("factsFromStats", () => {
  it("reads a run's stats, with no p95 or sentiment bands", () => {
    const facts = factsFromStats({
      count: 4,
      cost: 0.02,
      latency_ms: 900,
      sentiment: 2.5,
      error_rate: 0.25,
      outcomes: { resolved: 2, abandoned: 1, unclear: 1 },
      daily: { "2026-10-02": 1, "2026-10-01": 3 },
    });
    expect(facts).toMatchObject({
      sessions: 4,
      outcomes: { resolved: 2, partial: 0, escalated: 0, unresolved: 1 },
      error_share: 0.25,
      latency: { p50: 900, p95: null },
      sentiment: { avg: 2.5, rated: null },
    });
    expect(facts.cost.total).toBeCloseTo(0.08);
    expect(facts.daily.map((d) => d.date)).toEqual([
      "2026-10-01",
      "2026-10-02",
    ]);
  });
});

describe("usePreviousReport", () => {
  const previousBody = {
    ...older,
    config_id: "c1",
    result: {
      totals: { count: 2, outcomes: { resolved: 1, escalated: 1 } },
      categories: [{ id: "t1", level: 1, stats: { count: 2 } }],
    },
  };

  it("reads the report's runs, then its previous completed run", async () => {
    serve({
      "/configs/c1": () => ok(config),
      "/runs/r1": () => ok(previousBody),
    });
    const { result } = renderHook(
      () => usePreviousReport({ id: "c1" }, current),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(result.current.baseline).not.toBeNull());
    expect(result.current.previous).toEqual(older);
    expect(result.current.baseline).toMatchObject({
      run_id: "r1",
      as_of: older.finished_at,
      subset: false,
    });
    expect(result.current.baseline.topics.t1.sessions).toBe(2);
    expect(result.current.isError).toBe(false);
  });

  it("reads nothing while the explore views are off", () => {
    flag.on = false;
    serve({ "/configs/c1": () => ok(config) });
    const { result } = renderHook(
      () => usePreviousReport({ id: "c1" }, current),
      { wrapper: wrapper() },
    );
    expect(http.read).not.toHaveBeenCalled();
    expect(result.current).toMatchObject({
      previous: null,
      baseline: null,
      isLoading: false,
    });
  });

  it("has no baseline when the report has no earlier finished run", async () => {
    serve({ "/configs/c1": () => ok({ id: "c1", runs: [current, failed] }) });
    const { result } = renderHook(
      () => usePreviousReport({ id: "c1" }, current),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(http.read).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current).toMatchObject({ previous: null, baseline: null });
    expect(http.read.mock.calls.map(([url]) => url)).toEqual(["/configs/c1"]);
  });

  it("reads the run the report compared itself with, without the run list", async () => {
    const far = runAt("r-far", "completed", "2026-08-01T00:00:00Z");
    const shown = {
      ...current,
      result: { changes: { previous_run_id: "r-far" } },
    };
    serve({ "/runs/r-far": () => ok({ ...previousBody, ...far }) });
    const { result } = renderHook(
      () => usePreviousReport({ id: "c1" }, shown),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(result.current.baseline).not.toBeNull());
    expect(result.current.baseline).toMatchObject({
      run_id: "r-far",
      as_of: far.finished_at,
    });
    expect(result.current.previous).toEqual({ id: "r-far" });
    expect(urls()).toEqual(["/runs/r-far"]);
  });

  it("reads no recorded run while the explore views are off", async () => {
    flag.on = false;
    const shown = {
      ...current,
      result: { changes: { previous_run_id: "r-far" } },
    };
    serve({ "/runs/r-far": () => ok({ ...previousBody, id: "r-far" }) });
    const { result } = renderHook(
      () => usePreviousReport({ id: "c1" }, shown),
      { wrapper: wrapper() },
    );
    // Nor does a retry.
    await result.current.refetch();
    expect(http.read).not.toHaveBeenCalled();
    expect(result.current).toMatchObject({ previous: null, baseline: null });
  });

  it("walks back past a full run list to the last completed run", async () => {
    const shown = {
      ...runAt("r-shown", "completed", "2026-09-03T00:00:00Z"),
      config_id: "c1",
      previous_run_id: "r-stopped",
    };
    serve({
      "/configs/c1": () => ok({ id: "c1", runs: newerRuns(RUN_LIST_LIMIT) }),
      "/runs/r-stopped": () =>
        ok({
          ...runAt("r-stopped", "failed", "2026-09-02T00:00:00Z"),
          previous_run_id: "r-done",
        }),
      "/runs/r-done": () =>
        ok({
          ...previousBody,
          ...runAt("r-done", "completed", "2026-09-01T00:00:00Z"),
          previous_run_id: null,
        }),
    });
    const { result } = renderHook(
      () => usePreviousReport({ id: "c1" }, shown),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(result.current.baseline).not.toBeNull());
    expect(result.current.baseline.run_id).toBe("r-done");
    expect(result.current.isError).toBe(false);
    expect(urls()).toEqual(["/configs/c1", "/runs/r-stopped", "/runs/r-done"]);
  });

  it("fails rather than find no earlier run when the walk runs long", async () => {
    const shown = { ...current, config_id: "c1", previous_run_id: "s0" };
    const full = { id: "c1", runs: newerRuns(RUN_LIST_LIMIT) };
    // Every older run failed, each naming the one before it.
    const stopped = (id) => ({
      id,
      status: "failed",
      previous_run_id: `s${Number(id.slice(1)) + 1}`,
    });
    http.read.mockImplementation((url) =>
      url === "/configs/c1" ? ok(full) : ok(stopped(url.slice(6))),
    );
    const { result } = renderHook(
      () => usePreviousReport({ id: "c1" }, shown),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current).toMatchObject({ previous: null, baseline: null });
    expect(urls()).toHaveLength(1 + HISTORY_READS);
  });
});
