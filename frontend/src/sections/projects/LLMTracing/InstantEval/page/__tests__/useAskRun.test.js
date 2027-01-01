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
  allSettled,
  isClosing,
  livePollMs,
  markRunDeleted,
  runStatus,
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

  // Every row answered while the server still closes the run: the page says
  // it finished at once, and reads on until the server says so too.
  it("shows a run finished once every row is answered, reading on until the server closes it", async () => {
    let closed = false;
    http.get.mockImplementation((url) => {
      if (url === "/summary")
        return Promise.resolve(
          ok({
            ...summary({
              status: closed ? "completed" : "running",
              answered: 3,
            }),
            // The server counts a settled run's time to its last answer,
            // before it closes the run as after.
            active_s: 28,
            idle_s: 0,
          }),
        );
      return Promise.resolve(
        ok({
          rows: ["s1", "s2", "s3"].map((id) => row(id, "Yes")),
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
      status: "done",
      answered: 3,
      pending: 0,
    });
    // Shown finished, its time holds: it doesn't tick on while it closes.
    expect(result.current.activeMs).toBe(28000);
    const before = calls("/summary").length;
    await tick(SUMMARY_POLL_MS);
    expect(calls("/summary").length).toBe(before + 1);
    expect(result.current.status).toBe("done");
    expect(result.current.activeMs).toBe(28000);

    closed = true;
    const atClose = calls("/summary").length;
    // Two polls: the first may still be landing when the clock stops.
    await tick(SUMMARY_POLL_MS);
    await tick(SUMMARY_POLL_MS);
    expect({
      read: calls("/summary").length > atClose,
      status: result.current.status,
      taskStatus: result.current.taskStatus,
      finishedAt: result.current.summary?.finished_at,
    }).toEqual({
      read: true,
      status: "done",
      taskStatus: "completed",
      finishedAt: "2026-10-15T10:00:30Z",
    });
    expect(result.current.elapsedMs).toBe(30000);
    expect(result.current.activeMs).toBe(28000);
    const polls = calls("/summary").length;
    await tick(SUMMARY_POLL_MS * 3);
    expect(calls("/summary")).toHaveLength(polls);
  });

  it("keeps a run with rows still to answer, or still picking them, live", () => {
    expect(runStatus(summary({ answered: 2 }))).toBe("running");
    expect(runStatus({ ...summary({ answered: 0 }), preparing: true })).toBe(
      "preparing",
    );
    expect(allSettled(summary({ answered: 2, failed: 1 }))).toBe(true);
    expect(allSettled(summary({ status: "completed", answered: 3 }))).toBe(
      false,
    );
    expect(allSettled(summary({ total: 0 }))).toBe(false);
    // Just after Read more: the 3 rows answered are all the server holds of
    // the 6 it now reads, so the run is still answering.
    const readingMore = summary({ answered: 3 });
    expect(
      runStatus({
        ...readingMore,
        sample: { ...readingMore.sample, requested: 6 },
      }),
    ).toBe("running");
    // A user question waits for the server to close it.
    expect(runStatus({ ...summary({ answered: 3 }), unit: "users" })).toBe(
      "running",
    );
    expect(isClosing({ status: "done", taskStatus: "running" })).toBe(true);
    expect(isClosing({ status: "done", taskStatus: "completed" })).toBe(false);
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

  // Deleted from the page, a run is never read again: the server would
  // answer 404. What was read of it stays until the page moves on.
  it("reads no more of a run being deleted, by poll or on demand", async () => {
    http.get.mockResolvedValue(
      ok(summary({ status: "running", total: 9000, answered: 10 })),
    );
    const { result } = renderHook(
      () =>
        useAskRun({ projectId: "p1", taskId: "task-gone", unit: "sessions" }),
      { wrapper: wrapper() },
    );
    await tick(0);
    expect(calls("/summary")).toHaveLength(1);
    markRunDeleted("TASK-GONE");
    await tick(SUMMARY_POLL_MS * 3);
    await act(async () => {
      result.current.readNow();
    });
    await tick(0);
    expect(calls("/summary")).toHaveLength(1);
    expect(result.current.answered).toBe(10);
    // A delete that failed reads it again.
    markRunDeleted("task-gone", false);
    await act(async () => {
      result.current.readNow();
    });
    await tick(0);
    expect(calls("/summary")).toHaveLength(2);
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
});
