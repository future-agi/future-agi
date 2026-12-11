import React from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import {
  QueryClient,
  QueryClientProvider,
  focusManager,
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

// The app's read defaults (app.jsx): one automatic retry, here at once.
const newClient = () =>
  new QueryClient({
    defaultOptions: { queries: { retry: 1, retryDelay: 0 } },
  });
const wrapper = (client = newClient()) => {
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
// The most runs the server lists for a report, its newest
// (tracer/views/insights.py), written out rather than taken from compare.js.
const FULL_PAGE = 50;
const urls = () => http.read.mock.calls.map(([url]) => url);
// A failed run s<n>, naming s<n+1> as the run before it.
const stopped = (id) => ({
  id,
  status: "failed",
  previous_run_id: `s${Number(id.slice(1)) + 1}`,
});
// The run reads /runs/s<from> to /runs/s<to - 1>, in order.
const runReads = (from, to) =>
  Array.from({ length: to - from }, (_, i) => `/runs/s${from + i}`);
const deferred = () => {
  let settle;
  const promise = new Promise((resolve, reject) => {
    settle = { resolve, reject };
  });
  return { promise, ...settle };
};
// Lets a read that should not happen have its chance.
const pause = () =>
  act(() => new Promise((resolve) => setTimeout(resolve, 20)));

beforeEach(() => {
  http.read.mockReset();
  flag.on = true;
  vi.useRealTimers();
  focusManager.setFocused(undefined);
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
      previousCompletedRun({ runs: newerRuns(50) }, current),
    ).toBeUndefined();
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
      "/configs/c1": () => ok({ id: "c1", runs: newerRuns(FULL_PAGE) }),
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
    [FULL_PAGE - 1, ["/configs/c1"]],
    [FULL_PAGE, ["/configs/c1", "/runs/r-before"]],
  ])(
    "with %i newer runs listed, reads past the list only when it is the server's full page",
    async (count, expected) => {
      const shown = {
        ...current,
        config_id: "c1",
        previous_run_id: "r-before",
      };
      serve({
        "/configs/c1": () => ok({ id: "c1", runs: newerRuns(count) }),
        "/runs/r-before": () =>
          ok({
            ...previousBody,
            ...runAt("r-before", "completed", "2026-10-01T00:00:00Z"),
            previous_run_id: null,
          }),
      });
      const { result } = renderHook(
        () => usePreviousReport({ id: "c1" }, shown),
        { wrapper: wrapper() },
      );
      await waitFor(() => expect(result.current.isLoading).toBe(false));
      await pause();
      expect(urls()).toEqual(expected);
    },
  );

  // The report's full first page of runs, for the config's read; for the
  // others, the tests below answer each older run as failed (stopped).
  const fullList = (url) =>
    url === "/configs/c1"
      ? ok({ id: "c1", runs: newerRuns(FULL_PAGE) })
      : null;

  it("reads at most 20 runs a lookup, then fails without retrying by itself", async () => {
    const shown = { ...current, config_id: "c1", previous_run_id: "s0" };
    http.read.mockImplementation(
      (url) => fullList(url) ?? ok(stopped(url.slice(6))),
    );
    // As in the app, a failed read is retried once.
    const { result } = renderHook(
      () => usePreviousReport({ id: "c1" }, shown),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(result.current.isError).toBe(true));
    await pause();
    expect(result.current).toMatchObject({
      previous: null,
      baseline: null,
      isLoading: false,
    });
    expect(urls()).toEqual(["/configs/c1", ...runReads(0, 20)]);
  });

  it("counts the shown run's own read among the 20", async () => {
    // Without its link, the shown run's detail is read for it.
    const shown = { ...current, config_id: "c1" };
    http.read.mockImplementation((url) => {
      if (url === "/runs/r3") return ok({ ...current, previous_run_id: "s0" });
      return fullList(url) ?? ok(stopped(url.slice(6)));
    });
    const { result } = renderHook(
      () => usePreviousReport({ id: "c1" }, shown),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(result.current.isError).toBe(true));
    await pause();
    expect(urls()).toEqual(["/configs/c1", "/runs/r3", ...runReads(0, 19)]);
  });

  it.each([
    ["names none, as the report's first run", null, false],
    ["does not say", undefined, true],
  ])(
    "ends the lookup at a failed run whose detail %s",
    async (_, before, failing) => {
      const shown = { ...current, config_id: "c1", previous_run_id: "s0" };
      const last = { id: "s0", status: "failed" };
      if (before !== undefined) last.previous_run_id = before;
      http.read.mockImplementation((url) => fullList(url) ?? ok(last));
      const { result } = renderHook(
        () => usePreviousReport({ id: "c1" }, shown),
        { wrapper: wrapper() },
      );
      await waitFor(() => expect(result.current.isLoading).toBe(false));
      await pause();
      expect(result.current).toMatchObject({
        previous: null,
        baseline: null,
        isError: failing,
      });
      // Read once either way: nothing retries it by itself.
      expect(urls()).toEqual(["/configs/c1", "/runs/s0"]);
    },
  );

  it("goes on from where it stopped when retried, then reads only the run found again once it is stale", async () => {
    const shown = { ...current, config_id: "c1", previous_run_id: "s0" };
    // The 21st run back is the last completed one.
    let found = {
      ...previousBody,
      ...runAt("s20", "completed", "2026-01-01T00:00:00Z"),
      previous_run_id: null,
    };
    http.read.mockImplementation((url) => {
      if (url === "/runs/s20") return ok(found);
      return fullList(url) ?? ok(stopped(url.slice(6)));
    });
    const { result } = renderHook(
      () => usePreviousReport({ id: "c1" }, shown),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(urls()).toEqual(["/configs/c1", ...runReads(0, 20)]);

    await act(() => result.current.refetch());
    await waitFor(() => expect(result.current.baseline?.run_id).toBe("s20"));
    expect(result.current.isError).toBe(false);
    // On from s20, with no run read twice.
    expect(urls()).toEqual(["/configs/c1", ...runReads(0, 21)]);
    expect(result.current.baseline.topics.t1.sessions).toBe(2);

    // A minute on the window regains focus: the run found is read again by
    // itself, its facts updated, and the walk from s0 is not repeated.
    found = {
      ...found,
      result: {
        ...found.result,
        categories: [{ id: "t1", level: 1, stats: { count: 5 } }],
      },
    };
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      vi.setSystemTime(Date.now() + 61_000);
      act(() => {
        focusManager.setFocused(false);
        focusManager.setFocused(true);
      });
      await waitFor(() =>
        expect(result.current.baseline?.topics.t1.sessions).toBe(5),
      );
      await pause();
      expect(urls().filter((url) => url.startsWith("/runs/"))).toEqual([
        ...runReads(0, 21),
        "/runs/s20",
      ]);
      expect(result.current.isError).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    [
      "another run before it",
      "s21",
      { baseline: { run_id: "s21" }, isError: false },
      ["/runs/s19", "/runs/s21"],
    ],
    [
      "none, as the report's first run",
      null,
      { previous: null, baseline: null, isError: false },
      ["/runs/s19"],
    ],
  ])(
    "reads again the run that named a run since gone, which now names %s",
    async (_, replacement, outcome, reread) => {
      const shown = { ...current, config_id: "c1", previous_run_id: "s0" };
      let retired = false;
      http.read.mockImplementation((url) => {
        if (retired && url === "/runs/s20") {
          return Promise.reject({ statusCode: 404, message: "Not found" });
        }
        if (retired && url === "/runs/s19") {
          return ok({ ...stopped("s19"), previous_run_id: replacement });
        }
        if (url === "/runs/s21") {
          return ok({
            ...previousBody,
            ...runAt("s21", "completed", "2026-01-01T00:00:00Z"),
            previous_run_id: null,
          });
        }
        return fullList(url) ?? ok(stopped(url.slice(6)));
      });
      const { result } = renderHook(
        () => usePreviousReport({ id: "c1" }, shown),
        { wrapper: wrapper() },
      );
      await waitFor(() => expect(result.current.isError).toBe(true));
      // s20, the next to read, is retired before the retry: still no facts.
      retired = true;
      await act(() => result.current.refetch());
      expect(result.current).toMatchObject({
        previous: null,
        baseline: null,
        isError: true,
      });
      expect(urls().slice(21)).toEqual(["/runs/s20"]);
      // The next retry reads s19 again, for the run before it now.
      await act(() => result.current.refetch());
      await waitFor(() => expect(result.current).toMatchObject(outcome));
      expect(result.current.isLoading).toBe(false);
      expect(urls().slice(21)).toEqual(["/runs/s20", ...reread]);
    },
  );

  it("stops a lookup under way when comparison is turned off, reading no further run", async () => {
    const shown = { ...current, config_id: "c1", previous_run_id: "s0" };
    const held = deferred();
    http.read.mockImplementation((url) => {
      if (url === "/runs/s0") return held.promise;
      return fullList(url) ?? ok(stopped(url.slice(6)));
    });
    const { result, rerender } = renderHook(
      ({ enabled }) => usePreviousReport({ id: "c1" }, shown, { enabled }),
      { wrapper: wrapper(), initialProps: { enabled: true } },
    );
    await waitFor(() => expect(urls()).toContain("/runs/s0"));
    const [, { signal }] = http.read.mock.calls.find(
      ([url]) => url === "/runs/s0",
    );
    expect(signal.aborted).toBe(false);
    rerender({ enabled: false });
    expect(signal.aborted).toBe(true);
    // The read it was waiting on comes back, naming the run before.
    await act(async () => {
      held.resolve({ data: { status: true, result: stopped("s0") } });
    });
    await pause();
    expect(urls()).toEqual(["/configs/c1", "/runs/s0"]);
    expect(result.current).toMatchObject({
      previous: null,
      baseline: null,
      isLoading: false,
      isError: false,
    });
  });

  it("starts another lookup when the shown run's link to the run before changes", async () => {
    const at = (id, created) => () =>
      ok({ ...previousBody, ...runAt(id, "completed", created) });
    serve({
      "/configs/c1": () => ok({ id: "c1", runs: newerRuns(FULL_PAGE) }),
      "/runs/a": at("a", "2026-10-01T00:00:00Z"),
      "/runs/b": at("b", "2026-09-01T00:00:00Z"),
      // The shown run's own detail, when it is read for its link.
      "/runs/r3": () => ok({ ...current, previous_run_id: "b" }),
    });
    const { result, rerender } = renderHook(
      ({ shown }) => usePreviousReport({ id: "c1" }, shown),
      {
        wrapper: wrapper(),
        initialProps: { shown: { ...current, previous_run_id: "a" } },
      },
    );
    await waitFor(() => expect(result.current.baseline?.run_id).toBe("a"));

    // The same run, now linked to b: a's facts are no longer its baseline.
    rerender({ shown: { ...current, previous_run_id: "b" } });
    expect(result.current.baseline?.run_id).not.toBe("a");
    await waitFor(() => expect(result.current.baseline?.run_id).toBe("b"));

    // Linked to none: the report's first run, so no baseline, and no read.
    rerender({ shown: { ...current, previous_run_id: null } });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current).toMatchObject({
      previous: null,
      baseline: null,
      isError: false,
    });

    // Without a link: the shown run's detail says (b).
    rerender({ shown: { ...current } });
    await waitFor(() => expect(result.current.baseline?.run_id).toBe("b"));
    expect(urls()).toEqual([
      "/configs/c1",
      "/runs/a",
      "/runs/b",
      "/runs/r3",
      "/runs/b",
    ]);
  });

  it.each([
    [
      "the run found in the list is gone",
      "/runs/r1",
      404,
      insightsKeys.run("r1"),
    ],
    [
      "the report is no longer the caller's to read",
      "/configs/c1",
      403,
      insightsKeys.config("c1"),
    ],
  ])(
    "shows no earlier facts once %s, even while that read is retried",
    async (_, refusedUrl, statusCode, queryKey) => {
      const client = newClient();
      const held = deferred();
      let refusing = false;
      const refusals = [];
      http.read.mockImplementation((url) => {
        if (refusing && url === refusedUrl) {
          refusals.push(url);
          // The first refusal; its automatic retry is held open.
          return refusals.length === 1
            ? Promise.reject({ statusCode })
            : held.promise;
        }
        if (url === "/configs/c1") return ok(config);
        if (url === "/runs/r1") return ok(previousBody);
        return down();
      });
      const { result } = renderHook(
        () => usePreviousReport({ id: "c1" }, current),
        { wrapper: wrapper(client) },
      );
      await waitFor(() => expect(result.current.baseline?.run_id).toBe("r1"));

      refusing = true;
      act(() => {
        client.refetchQueries({ queryKey });
      });
      await waitFor(() => expect(refusals).toHaveLength(2));
      // The retry is still out, and nothing read before shows meanwhile.
      await waitFor(() => expect(result.current.baseline).toBeNull());
      expect(client.isFetching()).toBeGreaterThan(0);
      expect(result.current).toMatchObject({
        previous: null,
        baseline: null,
        isError: true,
      });

      await act(async () => {
        held.reject({ statusCode });
      });
      await waitFor(() => expect(client.isFetching()).toBe(0));
      expect(result.current).toMatchObject({
        previous: null,
        baseline: null,
        isError: true,
      });
    },
  );

  it("shows no earlier facts once the run a lookup found is gone", async () => {
    const shown = {
      ...current,
      config_id: "c1",
      previous_run_id: "r-stopped",
    };
    const done = {
      ...previousBody,
      ...runAt("r-done", "completed", "2026-09-01T00:00:00Z"),
    };
    let retired = false;
    http.read.mockImplementation((url) => {
      if (url === "/runs/r-stopped") {
        return ok({
          id: "r-stopped",
          status: "failed",
          previous_run_id: "r-done",
        });
      }
      if (url === "/runs/r-done") {
        return retired ? Promise.reject({ statusCode: 404 }) : ok(done);
      }
      return fullList(url) ?? down();
    });
    const { result } = renderHook(
      () => usePreviousReport({ id: "c1" }, shown),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(result.current.baseline?.run_id).toBe("r-done"));

    retired = true;
    await act(() => result.current.refetch());
    // The answer can land after the refetch settles: wait for its render.
    await waitFor(() =>
      expect(result.current).toMatchObject({
        previous: null,
        baseline: null,
        isError: true,
      }),
    );
    // One read: the run found, by itself.
    expect(urls().slice(3)).toEqual(["/runs/r-done"]);
  });
});
