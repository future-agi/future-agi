import React from "react";
import PropTypes from "prop-types";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: http.get, post: http.post },
  endpoints: {
    project: {
      instantEvalSummary: () => "/summary",
      instantEvalRows: () => "/rows",
      instantEvalControl: () => "/control",
    },
  },
}));
vi.mock("../../useInstantEval", async (importOriginal) => ({
  ...(await importOriginal()),
  useInstantEvals: () => ({ all: [], items: [], isLoading: false }),
}));

import {
  SLOWER_POLL_MS,
  SLOW_POLL_MS,
  SUMMARY_POLL_MS,
  askRunKeys,
  livePollMs,
  useAskRun,
} from "../useAskRun";

const CONFIG = "config-1";
const QUESTION = "Did the agent resolve the customer's issue?";
const ok = (result) => ({
  status: 200,
  headers: {},
  data: { status: true, result },
});

const summary = ({
  status = "running",
  total = 3,
  answered = 0,
  failed = 0,
} = {}) => ({
  status,
  unit: "sessions",
  preparing: false,
  total,
  answered,
  failed,
  pending: total - answered - failed,
  not_read: 0,
  started_at: "2026-10-15T10:00:00Z",
  finished_at: status === "completed" ? "2026-10-15T10:00:30Z" : null,
  rate_per_min: 120,
  eta_s: 30,
  created_by: { id: "u1", name: "Nikhil", email: "n@example.com" },
  credits_estimate: 0.18,
  sample: {
    population: total,
    population_is_lower_bound: false,
    requested: total,
    read: total,
    is_sample: false,
    can_extend: false,
    next_size: 0,
  },
  window: { from: null, to: null },
  scope: { filters: [], sample_size: null, ids: null },
  questions: [
    {
      config_id: CONFIG,
      question: QUESTION,
      answer_type: "yes_no",
      labels: ["Yes", "No"],
    },
  ],
  counts: { [CONFIG]: { Yes: answered, No: 0, __error__: failed } },
  unsure: {},
  timeline: { bin_ms: 3600000, tz: "UTC", from: 0, to: 3600000, bins: [] },
  groups: {},
  cross: {},
});

const row = (id, answer) => ({
  id,
  time: "2026-10-13T14:10:00Z",
  user_id: "cust_ada",
  excerpt: "Where is my order?",
  facets: { model: "gpt-4o-mini", turns: 2, duration_ms: 30000, error: false },
  answers: { [CONFIG]: { answer, confidence: 0.9, status: "completed" } },
});

const wrapper = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) =>
    React.createElement(QueryClientProvider, { client }, children);
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
};

// Advance the fake clock and let the polls settle.
const tick = (ms) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });

const calls = (url) => http.get.mock.calls.filter(([u]) => u === url);

describe("useAskRun", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    vi.setSystemTime(new Date("2026-10-15T10:00:00Z"));
    http.get.mockReset();
    http.post.mockReset();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows the questions while the run is being created, reading nothing", () => {
    const { result } = renderHook(
      () =>
        useAskRun({
          projectId: "p1",
          taskId: null,
          unit: "sessions",
          questions: [
            { question: QUESTION, answerType: "yes_no", labels: ["Yes", "No"] },
          ],
          startedAt: "2026-10-15T10:00:00Z",
        }),
      { wrapper: wrapper() },
    );
    expect(http.get).not.toHaveBeenCalled();
    expect(result.current).toMatchObject({
      status: "loading",
      total: 0,
      questions: [{ configId: "", question: QUESTION, answerType: "yes_no" }],
    });
  });

  it("polls the summary every 2 s while Jev reads, then stops", async () => {
    let answered = 0;
    http.get.mockImplementation((url) => {
      if (url === "/summary")
        return Promise.resolve(
          ok(
            summary({
              status: answered >= 3 ? "completed" : "running",
              answered,
            }),
          ),
        );
      return Promise.resolve(
        ok({
          rows: ["s1", "s2", "s3"].map((id, i) =>
            row(id, i < answered ? "Yes" : null),
          ),
          next_cursor: null,
          total: 3,
        }),
      );
    });
    const { result } = renderHook(
      () =>
        useAskRun({
          projectId: "p1",
          taskId: "task-1",
          unit: "sessions",
          tz: "UTC",
        }),
      { wrapper: wrapper() },
    );
    await tick(0);
    await tick(0);
    expect(result.current).toMatchObject({
      status: "running",
      total: 3,
      answered: 0,
      rate: 120,
      eta: 30,
      questions: [
        { configId: CONFIG, question: QUESTION, answerType: "yes_no" },
      ],
    });
    // A run of a few rows also reads them, for the squares.
    expect(calls("/rows")).toHaveLength(1);
    expect(calls("/rows")[0][1].params).toMatchObject({
      compact: true,
      page_size: 1500,
      tz: "UTC",
    });
    expect(result.current.records.map((r) => r.id)).toEqual(["s1", "s2", "s3"]);

    answered = 2;
    await tick(SUMMARY_POLL_MS);
    expect(result.current.answered).toBe(2);
    // The rows are read again because answers landed.
    expect(calls("/rows").length).toBeGreaterThanOrEqual(2);

    answered = 3;
    await tick(SUMMARY_POLL_MS);
    expect(result.current.status).toBe("done");
    const polls = calls("/summary").length;
    await tick(SUMMARY_POLL_MS * 3);
    expect(calls("/summary")).toHaveLength(polls);
    expect(result.current.elapsedMs).toBe(30000);
  });

  it("stops polling a summary that keeps failing, until a retry", async () => {
    http.get.mockImplementation(() =>
      Promise.reject(
        Object.assign(new Error("unavailable"), { statusCode: 503 }),
      ),
    );
    const { result } = renderHook(
      () =>
        useAskRun({
          projectId: "p1",
          taskId: "task-1",
          unit: "sessions",
          tz: "UTC",
        }),
      { wrapper: wrapper() },
    );
    // The first read and its two retries (1 s, then 2 s later).
    await tick(0);
    for (let i = 0; i < 6; i += 1) await tick(1_000);
    expect(result.current.status).toBe("error");
    const reads = calls("/summary").length;
    expect(reads).toBe(3);
    await tick(60_000);
    expect(calls("/summary")).toHaveLength(reads);
  });

  it.each([404, 403])(
    "shows nothing read of a run once the server answers %i, cached or not",
    async (code) => {
      let refused = false;
      http.get.mockImplementation((url) => {
        if (refused)
          return Promise.reject(
            Object.assign(new Error("refused"), { statusCode: code }),
          );
        if (url === "/summary")
          return Promise.resolve(
            ok(summary({ status: "completed", answered: 3 })),
          );
        return Promise.resolve(
          ok({
            rows: ["s1", "s2", "s3"].map((id) => row(id, "Yes")),
            next_cursor: null,
            total: 3,
          }),
        );
      });
      // One cache, as the app keeps across the runs it opens.
      const shared = wrapper();
      const open = () =>
        renderHook(
          () =>
            useAskRun({
              projectId: "p1",
              taskId: "task-1",
              unit: "sessions",
              tz: "UTC",
            }),
          { wrapper: shared },
        );
      const first = open();
      await tick(0);
      await tick(0);
      expect(first.result.current.status).toBe("done");
      expect(first.result.current.records).toHaveLength(3);

      // Deleted, or no longer this person's, while the page is open.
      refused = true;
      await act(async () => {
        first.result.current.refetch();
      });
      await tick(0);
      expect(first.result.current).toMatchObject({
        status: "error",
        summary: null,
        records: null,
        questions: [],
        total: 0,
      });
      expect(first.result.current.error.statusCode).toBe(code);

      // Opened again on the same cache: what it held isn't shown either.
      first.unmount();
      const again = open();
      expect(again.result.current.summary).toBeNull();
      expect(again.result.current.records).toBeNull();
      expect(again.result.current.answered).toBe(0);
      again.unmount();
    },
  );

  it("doesn't retry a summary the server refused", async () => {
    http.get.mockImplementation(() =>
      Promise.reject(Object.assign(new Error("gone"), { statusCode: 404 })),
    );
    const { result } = renderHook(
      () =>
        useAskRun({
          projectId: "p1",
          taskId: "task-1",
          unit: "sessions",
          tz: "UTC",
        }),
      { wrapper: wrapper() },
    );
    await tick(0);
    await tick(30_000);
    expect(result.current.status).toBe("error");
    expect(calls("/summary")).toHaveLength(1);
  });

  it("polls a slow server less often", () => {
    expect(livePollMs(0)).toBe(SUMMARY_POLL_MS);
    expect(livePollMs(900)).toBe(SUMMARY_POLL_MS);
    expect(livePollMs(1500)).toBe(SLOW_POLL_MS);
    expect(livePollMs(7000)).toBe(SLOWER_POLL_MS);
  });

  it("reads no rows for a run too big to draw one square each", async () => {
    http.get.mockResolvedValue(
      ok(summary({ status: "running", total: 104233, answered: 5000 })),
    );
    const { result } = renderHook(
      () => useAskRun({ projectId: "p1", taskId: "task-1", unit: "sessions" }),
      { wrapper: wrapper() },
    );
    await tick(0);
    expect(result.current.total).toBe(104233);
    expect(result.current.records).toBeNull();
    expect(calls("/rows")).toHaveLength(0);
  });

  it("reads the squares again once a retry ends where the run ended before", async () => {
    // Five rows that all failed (a rejected key), retried and answered: the
    // run settles at five both times, its last answer later the second.
    let phase = "failed";
    const ids = ["s1", "s2", "s3", "s4", "s5"];
    http.get.mockImplementation((url) => {
      if (url === "/summary")
        return Promise.resolve(
          ok(
            phase === "failed"
              ? summary({ status: "completed", total: 5, failed: 5 })
              : phase === "retrying"
                ? summary({ status: "running", total: 5 })
                : {
                    ...summary({ status: "completed", total: 5, answered: 5 }),
                    finished_at: "2026-10-15T10:05:00Z",
                  },
          ),
        );
      return Promise.resolve(
        ok({
          rows: ids.map((id) =>
            phase === "failed"
              ? {
                  ...row(id, null),
                  answers: { [CONFIG]: { answer: null, status: "failed" } },
                }
              : row(id, phase === "answered" ? "Yes" : null),
          ),
          next_cursor: null,
          total: 5,
        }),
      );
    });
    http.post.mockImplementation(() => {
      phase = "retrying";
      return Promise.resolve(ok({ status: "running", message: "Retrying." }));
    });
    const { result } = renderHook(
      () =>
        useAskRun({
          projectId: "p1",
          taskId: "task-1",
          unit: "sessions",
          tz: "UTC",
        }),
      { wrapper: wrapper() },
    );
    await tick(0);
    await tick(0);
    expect(result.current.status).toBe("done");
    const statuses = () =>
      result.current.records.map((r) => r.answers[CONFIG].status);
    expect(statuses()).toEqual(Array(5).fill("failed"));

    await act(async () => {
      await result.current.control("retry_failed");
    });
    await tick(0);
    expect(result.current.status).toBe("running");

    phase = "answered";
    await tick(SUMMARY_POLL_MS);
    await tick(0);
    expect(result.current.status).toBe("done");
    expect(result.current.answered).toBe(5);
    // The squares agree with the counts, not the failures before the retry.
    expect(result.current.records.map((r) => r.answers[CONFIG].answer)).toEqual(
      Array(5).fill("Yes"),
    );
  });

  describe("a retry's squares on a page opened again", () => {
    // Five rows: the first `failed` failed, the next `answered` say Yes.
    const server = {};
    const FAILED = "2026-10-15T10:00:30Z";
    const ANSWERED = "2026-10-15T10:05:00Z";
    // The page, mounted on one cache as the app's is across runs.
    let shared;
    beforeEach(() => {
      shared = wrapper();
      Object.assign(server, {
        status: "running",
        answered: 0,
        failed: 0,
        finishedAt: null,
      });
      http.get.mockImplementation((url) => {
        const { status, answered, failed, finishedAt } = server;
        if (url === "/summary")
          return Promise.resolve(
            ok({
              ...summary({ status, total: 5, answered, failed }),
              finished_at: finishedAt,
            }),
          );
        return Promise.resolve(
          ok({
            rows: ["s1", "s2", "s3", "s4", "s5"].map((id, at) => {
              const answer =
                at >= failed && at < failed + answered ? "Yes" : null;
              const state =
                at < failed ? "failed" : answer ? "completed" : "pending";
              return {
                ...row(id, answer),
                answers: { [CONFIG]: { answer, status: state } },
              };
            }),
            next_cursor: null,
            total: 5,
          }),
        );
      });
      http.post.mockImplementation(() => {
        Object.assign(server, {
          status: "running",
          failed: 0,
          finishedAt: null,
        });
        return Promise.resolve(ok({ status: "running", message: "Retrying." }));
      });
    });
    const open = () =>
      renderHook(
        () =>
          useAskRun({
            projectId: "p1",
            taskId: "task-1",
            unit: "sessions",
            tz: "UTC",
          }),
        { wrapper: shared },
      );
    const squares = (page) =>
      page.result.current.records.map((r) => r.answers[CONFIG].status);
    const settle = async () => {
      await tick(0);
      await tick(0);
    };

    it("shows the answers when it comes back after the retry ended", async () => {
      Object.assign(server, {
        status: "completed",
        failed: 5,
        finishedAt: FAILED,
      });
      const first = open();
      await settle();
      expect(squares(first)).toEqual(Array(5).fill("failed"));
      await act(async () => {
        await first.result.current.control("retry_failed");
      });
      await tick(0);
      Object.assign(server, {
        status: "completed",
        answered: 5,
        finishedAt: ANSWERED,
      });
      await tick(SUMMARY_POLL_MS);
      await tick(0);
      expect(squares(first)).toEqual(Array(5).fill("completed"));

      // Another run opened from History, then this one again.
      first.unmount();
      await tick(10000);
      const again = open();
      await settle();
      expect(again.result.current.status).toBe("done");
      expect(again.result.current.answered).toBe(5);
      expect(squares(again)).toEqual(Array(5).fill("completed"));
      again.unmount();
    });

    it("shows the answers when it comes back while the retry reads", async () => {
      Object.assign(server, {
        status: "completed",
        failed: 5,
        finishedAt: FAILED,
      });
      const first = open();
      await settle();
      expect(squares(first)).toEqual(Array(5).fill("failed"));
      await act(async () => {
        await first.result.current.control("retry_failed");
      });
      await tick(0);
      expect(first.result.current.status).toBe("running");

      // Left while the retry reads, back before it ends.
      first.unmount();
      server.answered = 2;
      const again = open();
      await settle();
      expect(again.result.current.answered).toBe(2);
      expect(squares(again).slice(0, 2)).toEqual(["completed", "completed"]);
      Object.assign(server, {
        status: "completed",
        answered: 5,
        finishedAt: ANSWERED,
      });
      await tick(SUMMARY_POLL_MS);
      await tick(0);
      expect(again.result.current.status).toBe("done");
      expect(squares(again)).toEqual(Array(5).fill("completed"));
      again.unmount();
    });

    it("doesn't show the first reading's squares to a retry passing the same mark", async () => {
      // Watched as it read and failed.
      const first = open();
      await settle();
      server.failed = 2;
      await tick(SUMMARY_POLL_MS);
      await tick(0);
      expect(squares(first).slice(0, 2)).toEqual(["failed", "failed"]);
      Object.assign(server, {
        status: "completed",
        failed: 5,
        finishedAt: FAILED,
      });
      await tick(SUMMARY_POLL_MS);
      await tick(0);
      expect(squares(first)).toEqual(Array(5).fill("failed"));

      // Another run opened from History, then this one again, and retried.
      first.unmount();
      const again = open();
      await settle();
      expect(again.result.current.status).toBe("done");
      await act(async () => {
        await again.result.current.control("retry_failed");
      });
      await tick(0);
      server.answered = 2;
      await tick(SUMMARY_POLL_MS);
      await tick(0);
      expect(again.result.current.answered).toBe(2);
      expect(squares(again)).toEqual([
        "completed",
        "completed",
        "pending",
        "pending",
        "pending",
      ]);
      again.unmount();
    });
  });

  it("reads the summary now without cancelling a read in flight", async () => {
    let reply;
    http.get.mockResolvedValueOnce(
      ok(summary({ status: "running", total: 9000, answered: 10 })),
    );
    const { result } = renderHook(
      () => useAskRun({ projectId: "p1", taskId: "task-1", unit: "sessions" }),
      { wrapper: wrapper() },
    );
    await tick(0);
    expect(calls("/summary")).toHaveLength(1);
    // A slow read is in flight; readNow joins it rather than starting over.
    http.get.mockImplementation(
      () =>
        new Promise((resolve) => {
          reply = resolve;
        }),
    );
    await tick(SUMMARY_POLL_MS);
    expect(calls("/summary")).toHaveLength(2);
    const readNow = result.current.readNow;
    await act(async () => {
      readNow();
    });
    expect(calls("/summary")).toHaveLength(2);
    expect(calls("/summary")[1][1].signal.aborted).toBe(false);
    await act(async () => {
      reply(ok(summary({ status: "running", total: 9000, answered: 40 })));
    });
    await tick(0);
    expect(result.current.answered).toBe(40);
    // The same function from one render to the next.
    expect(result.current.readNow).toBe(readNow);
  });

  it("pauses through the control endpoint and reads the summary again", async () => {
    let status = "running";
    http.get.mockImplementation(() =>
      Promise.resolve(ok(summary({ status, total: 9000, answered: 10 }))),
    );
    http.post.mockImplementation(() => {
      status = "paused";
      return Promise.resolve(ok({ status: "paused", message: "Paused." }));
    });
    const { result } = renderHook(
      () => useAskRun({ projectId: "p1", taskId: "task-1", unit: "sessions" }),
      { wrapper: wrapper() },
    );
    await tick(0);
    await act(async () => {
      await result.current.control("pause");
    });
    await tick(0);
    expect(http.post).toHaveBeenCalledWith("/control", {
      project_id: "p1",
      eval_task_id: "task-1",
      action: "pause",
    });
    expect(result.current.status).toBe("paused");
  });

  describe("a split summary", () => {
    // The summary's split parameter, as splitRequest writes it.
    const SPLIT = JSON.stringify({ by: "model", value: "gpt-5" });
    // A finished run too big for squares: only its summary is read, once.
    const plainSummary = () =>
      summary({ status: "completed", total: 2000, answered: 2000 });
    const splitSummary = () => ({
      ...plainSummary(),
      split: { available: true },
    });
    const reply = (result, etag = null) => ({
      status: 200,
      headers: etag ? { etag } : {},
      data: { status: true, result },
    });
    const PROPS = {
      projectId: "p1",
      taskId: "task-1",
      unit: "sessions",
      tz: "UTC",
    };
    // One cache, held here so its entries can be looked at.
    const cache = () => {
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const Wrapper = ({ children }) =>
        React.createElement(QueryClientProvider, { client }, children);
      Wrapper.propTypes = { children: PropTypes.node };
      return { client, Wrapper };
    };
    const sent = () => calls("/summary").map(([, config]) => config);

    it("asks for the split and keeps its summary apart from the plain one", async () => {
      http.get.mockImplementation((url, { params }) =>
        Promise.resolve(reply(params.split ? splitSummary() : plainSummary())),
      );
      const { client, Wrapper } = cache();
      const plain = renderHook(() => useAskRun(PROPS), { wrapper: Wrapper });
      const split = renderHook(() => useAskRun({ ...PROPS, split: SPLIT }), {
        wrapper: Wrapper,
      });
      await tick(0);
      await tick(0);
      const asked = sent().map((config) => config.params.split);
      expect(asked).toHaveLength(2);
      expect(asked).toEqual(expect.arrayContaining([undefined, SPLIT]));
      expect(plain.result.current.summary.split).toBeUndefined();
      expect(split.result.current.summary.split).toEqual({ available: true });
      // Two entries: the plain summary, and the split one under its own key.
      const plainKey = askRunKeys.summary("p1", "task-1", "UTC");
      const keys = client
        .getQueryCache()
        .findAll({ queryKey: plainKey })
        .map((query) => query.queryKey);
      expect(keys).toHaveLength(2);
      expect(keys).toEqual(
        expect.arrayContaining([plainKey, [...plainKey, SPLIT]]),
      );
    });

    it("reads the split in full when its first read is answered 304", async () => {
      // The server says nothing changed to any read that names an etag.
      http.get.mockImplementation((url, { params, headers }) =>
        Promise.resolve(
          headers?.["If-None-Match"]
            ? { status: 304, headers: { etag: "v1" }, data: "" }
            : reply(params.split ? splitSummary() : plainSummary(), "v1"),
        ),
      );
      const { Wrapper } = cache();
      const page = renderHook(({ split }) => useAskRun({ ...PROPS, split }), {
        wrapper: Wrapper,
        initialProps: { split: null },
      });
      await tick(0);
      expect(sent()).toHaveLength(1);
      expect(sent()[0].params.split).toBeUndefined();

      // Split on the same page: the first split read names the plain
      // summary's etag, and the server answers 304.
      page.rerender({ split: SPLIT });
      await tick(0);
      await tick(0);
      expect(sent()).toHaveLength(3);
      const [, first, again] = sent();
      expect(first.params.split).toBe(SPLIT);
      expect(first.headers).toEqual({ "If-None-Match": "v1" });
      // No split summary was held, so it is read again in full, still split.
      expect(again.params.split).toBe(SPLIT);
      expect(again.headers).toBeUndefined();
      expect(page.result.current.summary.split).toEqual({ available: true });
    });
  });
});
