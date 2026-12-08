import React from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import {
  focusManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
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

import { insightsKeys } from "src/sections/projects/Insights/insightsApi";
import {
  factsFromStats,
  previousCompletedRun,
  usePreviousReport,
} from "../compare";

const ok = (result) => Promise.resolve({ data: { status: true, result } });
const down = () => Promise.reject({ statusCode: 503, message: "down" });
const serve = (routes) =>
  http.read.mockImplementation((url) => (routes[url] ?? down)());

const makeClient = () =>
  new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 0 } } });

const wrapper = (client = makeClient()) => {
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
const full = { id: "c1", runs: newerRuns(50) };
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
    expect(previousCompletedRun(full, current)).toBeUndefined();
    expect(previousCompletedRun({ runs: newerRuns(49) }, current)).toBeNull();
    expect(
      previousCompletedRun({ runs: [...newerRuns(49), older] }, current),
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
      "/configs/c1": () => ok(full),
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
    await waitFor(() => expect(result.current.baseline?.run_id).toBe("r-done"));
    expect(result.current.isError).toBe(false);
    expect(urls()).toEqual(["/configs/c1", "/runs/r-stopped", "/runs/r-done"]);
  });

  it.each([
    [49, true],
    [50, true],
    [50, false],
  ])(
    "looks past %i listed runs only as needed (first link supplied: %s)",
    async (size, supplied) => {
      const shown = supplied ? { ...current, previous_run_id: "s0" } : current;
      const chain = Array.from({ length: 21 }, (_, i) => `/runs/s${i}`);
      let count = 2;
      http.read.mockImplementation((url) => {
        if (url === "/configs/c1") return ok({ id: "c1", runs: newerRuns(size) });
        if (url === "/runs/r3")
          return ok({ ...current, previous_run_id: "s0" });
        const index = chain.indexOf(url);
        if (index === -1) return down();
        if (index === 20) {
          return ok({ ...older, id: "s20", result: { totals: { count } } });
        }
        return ok({
          id: `s${index}`,
          status: "failed",
          previous_run_id: `s${index + 1}`,
        });
      });
      const { result } = renderHook(
        () => usePreviousReport({ id: "c1" }, shown),
        { wrapper: wrapper() },
      );
      if (size === 49) {
        await waitFor(() => expect(result.current.isLoading).toBe(false));
        expect(result.current).toMatchObject({ baseline: null, isError: false });
        expect(urls()).toEqual(["/configs/c1"]);
        return;
      }
      const reads = supplied ? chain : ["/runs/r3", ...chain];
      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(result.current).toMatchObject({ previous: null, baseline: null });
      expect(urls()).toEqual(["/configs/c1", ...reads.slice(0, 20)]);

      await act(async () => {
        await result.current.refetch();
      });
      await waitFor(() => expect(result.current.baseline?.run_id).toBe("s20"));
      expect(result.current.isError).toBe(false);
      expect(urls()).toEqual(["/configs/c1", ...reads]);

      count = 3;
      const laterTime = Date.now() + 61_000;
      const clock = vi.spyOn(Date, "now").mockReturnValue(laterTime);
      try {
        act(() => {
          focusManager.setFocused(false);
          focusManager.setFocused(true);
        });
        await waitFor(() =>
          expect(result.current.baseline?.totals.sessions).toBe(3),
        );
        expect(urls().filter((url) => url.startsWith("/runs/"))).toEqual([
          ...reads,
          "/runs/s20",
        ]);
      } finally {
        clock.mockRestore();
        focusManager.setFocused(undefined);
      }
    },
  );

  it.each([null, "s20"])(
    "refreshes the last live link on retry (new predecessor: %s)",
    async (replacement) => {
      const chain = Array.from({ length: 40 }, (_, i) => `/runs/s${i}`);
      let link = "retired";
      http.read.mockImplementation((url) => {
        if (url === "/configs/c1") return ok(full);
        if (url === "/runs/retired") return Promise.reject({ statusCode: 404 });
        const i = chain.indexOf(url);
        if (i < 0) return down();
        if (i === 39) return ok({ ...previousBody, id: "s39" });
        return ok({
          ...failed,
          id: `s${i}`,
          previous_run_id: i === 19 ? link : `s${i + 1}`,
        });
      });
      const shown = { ...current, previous_run_id: "s0" };
      const { result } = renderHook(() => usePreviousReport(config, shown), {
        wrapper: wrapper(),
      });
      const retry = () =>
        act(async () => {
          await result.current.refetch();
        });
      await waitFor(() => expect(result.current.isError).toBe(true));
      await retry();
      const beforeRecovery = [
        "/configs/c1",
        ...chain.slice(0, 20),
        "/runs/retired",
      ];
      expect(urls()).toEqual(beforeRecovery);
      await waitFor(() =>
        expect(result.current).toMatchObject({
          isError: true,
          previous: null,
          baseline: null,
        }),
      );

      link = replacement;
      await retry();
      if (!link) {
        await waitFor(() => expect(result.current.isError).toBe(false));
        expect(result.current).toMatchObject({ previous: null, baseline: null });
        expect(urls()).toEqual([...beforeRecovery, "/runs/s19"]);
      } else {
        expect(urls()).toEqual([...beforeRecovery, ...chain.slice(19, 39)]);
        await retry();
        await waitFor(() => expect(result.current.baseline?.run_id).toBe("s39"));
        expect(urls()).toEqual([...beforeRecovery, ...chain.slice(19)]);
      }
    },
  );

  it("stops reading predecessors when comparison is turned off", async () => {
    let finish;
    serve({
      "/configs/c1": () => ok(full),
      "/runs/r2": () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
      "/runs/r1": () => ok(previousBody),
    });
    const shown = { ...current, previous_run_id: "r2" };
    const { result, rerender } = renderHook(
      (enabled) => usePreviousReport(config, shown, { enabled }),
      { initialProps: true, wrapper: wrapper() },
    );
    await waitFor(() => expect(urls()).toEqual(["/configs/c1", "/runs/r2"]));
    const { signal } = http.read.mock.calls[1][1];
    rerender(false);
    await act(async () => {
      finish(await ok({ ...failed, previous_run_id: "r1" }));
    });
    expect(signal.aborted).toBe(true);
    expect(result.current).toMatchObject({ previous: null, baseline: null });
    expect(urls()).toEqual(["/configs/c1", "/runs/r2"]);
  });

  it("follows a refreshed predecessor for the same report run", async () => {
    serve({
      "/configs/c1": () => ok(full),
      "/runs/r1": () => ok(previousBody),
      "/runs/r0": () => ok(oldest),
      "/runs/r3": () => ok({ ...current, previous_run_id: "r1" }),
    });
    const { result, rerender } = renderHook(
      (run) => usePreviousReport(config, run),
      {
        initialProps: { ...current, previous_run_id: "r1" },
        wrapper: wrapper(),
      },
    );
    await waitFor(() => expect(result.current.baseline?.run_id).toBe("r1"));
    rerender({ ...current, previous_run_id: "r0" });
    expect(result.current.baseline).toBeNull();
    await waitFor(() => expect(result.current.baseline?.run_id).toBe("r0"));
    rerender({ ...current, previous_run_id: null });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current).toMatchObject({
      previous: null,
      baseline: null,
      isError: false,
    });
    rerender(current);
    await waitFor(() => expect(result.current.baseline?.run_id).toBe("r1"));
    expect(urls()).toEqual([
      "/configs/c1",
      "/runs/r1",
      "/runs/r0",
      "/runs/r3",
      "/runs/r1",
    ]);
  });

  it.each([
    ["history", full, "/runs/r1", 404],
    ["listed run", config, "/runs/r1", 404],
    ["config", full, "/configs/c1", 403],
  ])(
    "clears the comparison after a refused %s refresh",
    async (_, list, url, statusCode) => {
      const client = makeClient();
      const routes = {
        "/configs/c1": () => ok(list),
        "/runs/r1": () => ok(previousBody),
      };
      serve(routes);
      const { result } = renderHook(
        () => usePreviousReport(config, { ...current, previous_run_id: "r1" }),
        { wrapper: wrapper(client) },
      );
      await waitFor(() => expect(result.current.baseline?.run_id).toBe("r1"));
      let release;
      const pending = new Promise((resolve) => {
        release = resolve;
      });
      const refuse = () => Promise.reject({ statusCode });
      routes[url] = vi
        .fn(() => pending.then(refuse))
        .mockImplementationOnce(refuse);
      let refresh;
      act(() => {
        refresh =
          url === "/configs/c1"
            ? client.refetchQueries({ queryKey: insightsKeys.config("c1") })
            : result.current.refetch();
      });
      const unavailable = { previous: null, baseline: null, isError: true };
      try {
        await waitFor(() => expect(result.current).toMatchObject(unavailable));
      } finally {
        await act(async () => {
          release();
          await refresh;
        });
      }
      expect(result.current).toMatchObject(unavailable);
    },
  );

  it.each([
    ["explicit end", { previous_run_id: null }, false],
    ["missing link", {}, true],
  ])("settles history at the last failed run: %s", async (_, link, isError) => {
    serve({
      "/configs/c1": () => ok(full),
      "/runs/r2": () => ok({ ...failed, ...link }),
    });
    const { result } = renderHook(
      () => usePreviousReport(config, { ...current, previous_run_id: "r2" }),
      { wrapper: wrapper() },
    );
    await waitFor(() =>
      expect(result.current).toMatchObject({
        isError,
        isLoading: false,
        previous: null,
        baseline: null,
      }),
    );
    expect(urls()).toEqual(["/configs/c1", "/runs/r2"]);
  });
});
