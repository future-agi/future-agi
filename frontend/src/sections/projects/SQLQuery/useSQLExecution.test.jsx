import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import useSQLExecution from "./useSQLExecution";
import { sqlApi } from "./api";

vi.mock("./api", () => ({
  errorMessage: (e) => e.message,
  sqlApi: { run: vi.fn(), runSaved: vi.fn(), result: vi.fn(), cancel: vi.fn() },
}));

afterEach(() => {
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe("SQL execution lifecycle", () => {
  it.each([403, 404, 503, undefined])(
    "releases Run after persistent %s result errors",
    async (statusCode) => {
      vi.useFakeTimers();
      sqlApi.run.mockResolvedValue({ id: "unreachable", state: "running" });
      sqlApi.result.mockRejectedValue({
        statusCode,
        message: "Result unavailable",
      });
      const { result } = renderHook(() => useSQLExecution("project"));
      await act(async () => result.current.run({ sql: "SELECT 1" }));
      const inaccessible = [403, 404].includes(statusCode);
      await act(async () =>
        vi.advanceTimersByTimeAsync(inaccessible ? 500 : 125_000),
      );
      expect(result.current.busy).toBe(false);
      expect(result.current.job).toMatchObject({
        id: "unreachable",
        state: "unavailable",
      });
      expect(result.current.error).toContain(
        inaccessible
          ? "no longer accessible"
          : "server query was not cancelled",
      );
      const polls = sqlApi.result.mock.calls.length;
      if (inaccessible) expect(polls).toBe(1);
      await act(async () => vi.advanceTimersByTimeAsync(120_000));
      expect(sqlApi.result).toHaveBeenCalledTimes(polls);
      expect(sqlApi.cancel).not.toHaveBeenCalled();
      sqlApi.run.mockResolvedValue({ id: "retry", state: "succeeded" });
      await act(async () => result.current.run({ sql: "SELECT 2" }));
      expect(result.current.job.id).toBe("retry");
      expect(result.current.error).toBe("");
    },
  );

  it("recovers from a transient poll failure", async () => {
    vi.useFakeTimers();
    sqlApi.run.mockResolvedValue({ id: "job", state: "running" });
    sqlApi.result
      .mockRejectedValueOnce({
        statusCode: 503,
        message: "Temporarily unavailable",
      })
      .mockResolvedValue({
        id: "job",
        state: "succeeded",
        finished_at: "2026-11-03T12:30:00.123456Z",
      });
    const { result } = renderHook(() => useSQLExecution("project"));
    await act(async () => result.current.run({ sql: "SELECT 1" }));
    await act(async () => vi.advanceTimersByTimeAsync(500));
    expect(result.current.busy).toBe(true);
    await act(async () => vi.advanceTimersByTimeAsync(3000));
    expect(result.current.busy).toBe(false);
    expect(result.current.error).toBe("");
    expect(result.current.job.finished_at).toBe("2026-11-03T12:30:00.123456Z");
  });

  it.each(["project", "run", "unmount"])(
    "ignores late poll errors after %s changes",
    async (change) => {
      vi.useFakeTimers();
      let rejectPoll;
      sqlApi.run.mockResolvedValue({ id: "old", state: "running" });
      sqlApi.cancel.mockResolvedValue({ id: "old", state: "cancelled" });
      sqlApi.result.mockImplementation(
        () =>
          new Promise((_, reject) => {
            rejectPoll = reject;
          }),
      );
      const { result, rerender, unmount } = renderHook(
        ({ project }) => useSQLExecution(project),
        { initialProps: { project: "a" } },
      );
      await act(async () => result.current.run({ sql: "SELECT 1" }));
      await act(async () => vi.advanceTimersByTimeAsync(500));
      if (change === "project") rerender({ project: "b" });
      if (change === "unmount") unmount();
      if (change === "run") {
        sqlApi.run.mockResolvedValue({ id: "new", state: "succeeded" });
        await act(async () => result.current.run({ sql: "SELECT 2" }));
      }
      await act(async () => rejectPoll({ statusCode: 404 }));
      expect(result.current.error).toBe("");
      if (change === "project") expect(result.current.job).toBeNull();
      if (change === "run") expect(result.current.job.id).toBe("new");
      await act(async () => vi.advanceTimersByTimeAsync(125_000));
      expect(sqlApi.result).toHaveBeenCalledTimes(1);
    },
  );
  it("does not publish an old project's delayed response after navigation", async () => {
    let resolve;
    sqlApi.run.mockReturnValue(
      new Promise((done) => {
        resolve = done;
      }),
    );
    const { result, rerender } = renderHook(
      ({ project }) => useSQLExecution(project),
      { initialProps: { project: "a" } },
    );
    let pending;
    act(() => {
      pending = result.current.run({ sql: "SELECT * FROM spans" });
    });
    rerender({ project: "b" });
    await act(async () => {
      resolve({
        id: "old",
        state: "succeeded",
        result: { rows: [["private"]] },
      });
      await pending;
    });
    expect(result.current.job).toBeNull();
    expect(result.current.busy).toBeFalsy();
  });
  it("polls the owner's bounded async job and cancels through the same project", async () => {
    sqlApi.run.mockResolvedValue({ id: "job", state: "running" });
    sqlApi.result.mockResolvedValue({
      id: "job",
      state: "succeeded",
      result: { rows: [[1]] },
    });
    const { result } = renderHook(() => useSQLExecution("project"));
    await act(async () =>
      result.current.run({ sql: "SELECT count() FROM spans" }),
    );
    expect(sqlApi.run).toHaveBeenCalledWith(
      {
        project_id: "project",
        sql: "SELECT count() FROM spans",
      },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    await waitFor(() => expect(result.current.job.state).toBe("succeeded"));
    expect(sqlApi.result.mock.calls[0][0]).toBe("project");
    expect(result.current.job.result.rows).toEqual([[1]]);
  });
  it("keeps polling when active-job cancellation fails", async () => {
    let resolveResult;
    sqlApi.run.mockResolvedValue({ id: "job", state: "running" });
    sqlApi.result.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveResult = resolve;
        }),
    );
    sqlApi.cancel.mockRejectedValue(
      new Error("temporary cancellation failure"),
    );
    const { result } = renderHook(() => useSQLExecution("project"));

    await act(async () => {
      await result.current.run({ sql: "SELECT count() FROM spans" });
    });
    await waitFor(() => expect(sqlApi.result).toHaveBeenCalledTimes(1));

    await act(async () => {
      await result.current.cancel();
    });
    expect(result.current.error).toBe("temporary cancellation failure");

    await act(async () => {
      resolveResult({
        id: "job",
        state: "succeeded",
        result: { rows: [[1]] },
      });
    });
    await waitFor(() => expect(result.current.job.state).toBe("succeeded"));
    expect(result.current.busy).toBe(false);
  });

  it("surfaces a submission failure without fabricating rows", async () => {
    sqlApi.run.mockRejectedValue(new Error("Project not available"));
    const { result } = renderHook(() => useSQLExecution("project"));
    await act(async () => result.current.run({ sql: "SELECT * FROM spans" }));
    expect(result.current.error).toBe("Project not available");
    expect(result.current.job).toBeNull();
  });
  it("submits a saved reference, not SQL copied from a dashboard", async () => {
    sqlApi.runSaved.mockResolvedValue({ id: "job", state: "succeeded" });
    const { result } = renderHook(() => useSQLExecution("project"));
    await act(async () =>
      result.current.run({ saved_query_id: "saved" }, true),
    );
    expect(sqlApi.runSaved).toHaveBeenCalledWith(
      {
        project_id: "project",
        saved_query_id: "saved",
      },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(sqlApi.run).not.toHaveBeenCalled();
  });
});

const slotBusy = () =>
  Object.assign(new Error("busy"), {
    statusCode: 429,
    code: "sql_slot_busy",
  });

const renderAdmissionHook = () =>
  renderHook(() => useSQLExecution("project", { retryAdmission: true }));

const postsFor = (id) =>
  sqlApi.runSaved.mock.calls.filter(([body]) => body.saved_query_id === id)
    .length;

it("stops a waiting dashboard submission when cancelled", async () => {
  sqlApi.runSaved.mockRejectedValue(slotBusy());
  const { result } = renderAdmissionHook();
  let pending;
  act(() => {
    pending = result.current.run({ saved_query_id: "waiting" }, true);
  });
  await waitFor(() => expect(result.current.waitingForAdmission).toBe(true));
  await act(async () => {
    await result.current.cancel();
    await pending;
  });
  expect(result.current.busy).toBeFalsy();
  expect(result.current.waitingForAdmission).toBe(false);
  expect(sqlApi.runSaved).toHaveBeenCalledTimes(1);
});

it("bounds admission retries instead of retrying permanently", async () => {
  vi.useFakeTimers();
  sqlApi.runSaved.mockRejectedValue(slotBusy());
  const { result } = renderHook(() =>
    useSQLExecution("project", {
      retryAdmission: true,
      admissionTimeoutMs: 10,
    }),
  );
  await act(async () => {
    const pending = result.current.run({ saved_query_id: "waiting" }, true);
    await vi.advanceTimersByTimeAsync(10);
    await pending;
  });
  expect(result.current.busy).toBeFalsy();
  expect(result.current.error).toBe("busy");
  expect(sqlApi.runSaved).toHaveBeenCalledTimes(1);
});

it("stops at the admission deadline when the retry timer fires early", async () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  // Date.now() lags the timer by 1 ms: the wait for the rest of the budget
  // ends while the wall clock still reads just before the deadline.
  let now = 1_000;
  const clock = vi.spyOn(Date, "now").mockImplementation(() => now);
  try {
    sqlApi.runSaved.mockRejectedValue(slotBusy());
    const { result } = renderHook(() =>
      useSQLExecution("project", {
        retryAdmission: true,
        admissionTimeoutMs: 10,
      }),
    );
    await act(async () => {
      const pending = result.current.run({ saved_query_id: "waiting" }, true);
      now += 9;
      await vi.advanceTimersByTimeAsync(10);
      expect(sqlApi.runSaved).toHaveBeenCalledTimes(1);
      await pending;
    });
    expect(result.current.error).toBe("busy");
  } finally {
    clock.mockRestore();
  }
});

describe("SQL dashboard submission turns", () => {
  it("queues a sibling behind an active job without spending its admission budget", async () => {
    vi.useFakeTimers();
    const start = Date.now();
    let slot = null;
    // Another tab takes the slot once just as the sibling's turn starts, so
    // the sibling must still have admission budget left at ~120 s.
    let refuseSiblingOnce = true;
    sqlApi.runSaved.mockImplementation(async ({ saved_query_id: id }) => {
      if (slot) throw slotBusy();
      if (id === "second" && refuseSiblingOnce) {
        refuseSiblingOnce = false;
        throw slotBusy();
      }
      slot = id;
      return { id, state: "running" };
    });
    sqlApi.result.mockImplementation(async (_, id) => {
      if (id === "first" && Date.now() - start < 120_000)
        return { id, state: "running" };
      if (slot === id) slot = null;
      return { id, state: "succeeded" };
    });
    const first = renderAdmissionHook();
    const second = renderAdmissionHook();
    let secondRun;
    await act(async () => {
      await first.result.current.run({ saved_query_id: "first" }, true);
      secondRun = second.result.current.run({ saved_query_id: "second" }, true);
    });
    expect(second.result.current.waitingForAdmission).toBe(true);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(122_000);
      await secondRun;
    });
    await act(async () => vi.advanceTimersByTimeAsync(1_000));
    expect(second.result.current.job).toMatchObject({
      id: "second",
      state: "succeeded",
    });
    expect(second.result.current.error).toBe("");
    expect(postsFor("second")).toBe(2);
  });

  it.each(["unmount", "project change"])(
    "releases a held turn on the holder's %s",
    async (change) => {
      sqlApi.runSaved.mockImplementation(async ({ saved_query_id: id }) => ({
        id,
        state: id === "holder" ? "running" : "succeeded",
      }));
      sqlApi.result.mockReturnValue(new Promise(() => {}));
      sqlApi.cancel.mockImplementation(async (_, id) => ({
        id,
        state: "cancelled",
      }));
      const holder = renderHook(
        ({ project }) =>
          useSQLExecution(project, {
            retryAdmission: true,
            cancelOnUnmount: true,
          }),
        { initialProps: { project: "project" } },
      );
      const sibling = renderAdmissionHook();
      let siblingRun;
      await act(async () => {
        await holder.result.current.run({ saved_query_id: "holder" }, true);
        siblingRun = sibling.result.current.run(
          { saved_query_id: "sibling" },
          true,
        );
      });
      expect(postsFor("sibling")).toBe(0);
      if (change === "unmount") holder.unmount();
      else holder.rerender({ project: "other" });
      await act(async () => siblingRun);
      expect(sqlApi.cancel).toHaveBeenCalledWith("project", "holder");
      expect(postsFor("sibling")).toBe(1);
      expect(sibling.result.current.job).toMatchObject({
        id: "sibling",
        state: "succeeded",
      });
    },
  );

  it("lets a waiting sibling post before a re-run, after the old job is cancelled", async () => {
    vi.useFakeTimers();
    let firstRuns = 0;
    sqlApi.runSaved.mockImplementation(async ({ saved_query_id: id }) => {
      if (id === "second") return { id: "second-1", state: "running" };
      firstRuns += 1;
      return {
        id: `first-${firstRuns}`,
        state: firstRuns === 1 ? "running" : "succeeded",
      };
    });
    sqlApi.result.mockImplementation(async (_, id) => ({
      id,
      state: id === "second-1" ? "succeeded" : "running",
    }));
    sqlApi.cancel.mockImplementation(async (_, id) => ({
      id,
      state: "cancelled",
    }));
    const first = renderAdmissionHook();
    const second = renderAdmissionHook();
    let secondRun;
    let rerun;
    await act(async () => {
      await first.result.current.run({ saved_query_id: "first" }, true);
      secondRun = second.result.current.run({ saved_query_id: "second" }, true);
    });
    expect(postsFor("second")).toBe(0);
    await act(async () => {
      rerun = first.result.current.run({ saved_query_id: "first" }, true);
      await secondRun;
    });
    expect(postsFor("first")).toBe(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
      await rerun;
    });
    const postOrder = (id) =>
      sqlApi.runSaved.mock.calls.flatMap(([body], index) =>
        body.saved_query_id === id
          ? [sqlApi.runSaved.mock.invocationCallOrder[index]]
          : [],
      );
    const [secondPost] = postOrder("second");
    const [, firstRepost] = postOrder("first");
    const secondSettled =
      sqlApi.result.mock.invocationCallOrder[
        sqlApi.result.mock.calls.findIndex(([, id]) => id === "second-1")
      ];
    expect(sqlApi.cancel.mock.invocationCallOrder[0]).toBeLessThan(secondPost);
    expect(secondSettled).toBeLessThan(firstRepost);
    expect(first.result.current.job).toMatchObject({
      id: "first-2",
      state: "succeeded",
    });
  });

  it("shows waiting only while queued, not during its own POST", async () => {
    const finish = {};
    sqlApi.runSaved.mockImplementation(
      ({ saved_query_id: id }) =>
        new Promise((resolve) => {
          finish[id] = resolve;
        }),
    );
    const first = renderAdmissionHook();
    const second = renderAdmissionHook();
    let firstRun;
    let secondRun;
    act(() => {
      firstRun = first.result.current.run({ saved_query_id: "first" }, true);
      secondRun = second.result.current.run({ saved_query_id: "second" }, true);
    });
    expect(postsFor("second")).toBe(0);
    expect(first.result.current.waitingForAdmission).toBe(false);
    expect(second.result.current.waitingForAdmission).toBe(true);
    await act(async () => {
      finish.first({ id: "first", state: "succeeded" });
      await firstRun;
    });
    // The second POST is still pending here.
    await waitFor(() => {
      expect(postsFor("second")).toBe(1);
      expect(second.result.current.waitingForAdmission).toBe(false);
    });
    expect(second.result.current.busy).toBe(true);
    await act(async () => {
      finish.second({ id: "second", state: "succeeded" });
      await secondRun;
    });
    expect(second.result.current.job.id).toBe("second");
  });

  it("never shows waiting for an uncontended submission", async () => {
    const seen = [];
    sqlApi.runSaved.mockResolvedValue({ id: "solo", state: "succeeded" });
    const { result } = renderHook(() => {
      const value = useSQLExecution("project", { retryAdmission: true });
      seen.push(value.waitingForAdmission);
      return value;
    });
    await act(async () =>
      result.current.run({ saved_query_id: "solo" }, true),
    );
    expect(result.current.job.id).toBe("solo");
    expect(seen).not.toContain(true);
  });

  it.each([undefined, "rate_limited"])(
    "shows a 429 with code %s at once instead of retrying",
    async (code) => {
      sqlApi.runSaved.mockRejectedValue(
        Object.assign(new Error("Daily query limit reached"), {
          statusCode: 429,
          code,
        }),
      );
      const { result } = renderAdmissionHook();
      await act(async () =>
        result.current.run({ saved_query_id: "quota" }, true),
      );
      expect(result.current.error).toBe("Daily query limit reached");
      expect(result.current.waitingForAdmission).toBe(false);
      expect(sqlApi.runSaved).toHaveBeenCalledTimes(1);
    },
  );

  it.each(["unmount", "cancel"])(
    "grants the next waiter when a queued run is stopped by %s",
    async (stop) => {
      let finishHolder;
      sqlApi.runSaved.mockImplementation(({ saved_query_id: id }) =>
        id === "holder"
          ? new Promise((resolve) => {
              finishHolder = resolve;
            })
          : Promise.resolve({ id, state: "succeeded" }),
      );
      const holder = renderAdmissionHook();
      const stopped = renderAdmissionHook();
      const next = renderAdmissionHook();
      let holderRun;
      let stoppedRun;
      let nextRun;
      act(() => {
        holderRun = holder.result.current.run(
          { saved_query_id: "holder" },
          true,
        );
        stoppedRun = stopped.result.current.run(
          { saved_query_id: "stopped" },
          true,
        );
        nextRun = next.result.current.run({ saved_query_id: "next" }, true);
      });
      expect(postsFor("next")).toBe(0);
      if (stop === "unmount") stopped.unmount();
      else await act(async () => stopped.result.current.cancel());
      await act(async () => {
        await stoppedRun;
        finishHolder({ id: "holder", state: "succeeded" });
        await holderRun;
        await nextRun;
      });
      expect(postsFor("stopped")).toBe(0);
      expect(postsFor("next")).toBe(1);
      expect(next.result.current.job).toMatchObject({
        id: "next",
        state: "succeeded",
      });
    },
  );

  it.each(["a 429 with no code", "a slot-busy 429 past its budget"])(
    "grants the next waiter when the holder's POST fails with %s",
    async (failure) => {
      const pastBudget = failure.startsWith("a slot-busy");
      if (pastBudget) vi.useFakeTimers();
      const holderError = pastBudget
        ? slotBusy()
        : Object.assign(new Error("Daily query limit reached"), {
            statusCode: 429,
          });
      sqlApi.runSaved.mockImplementation(async ({ saved_query_id: id }) => {
        if (id === "holder") throw holderError;
        return { id, state: "succeeded" };
      });
      const holder = renderHook(() =>
        useSQLExecution("project", {
          retryAdmission: true,
          admissionTimeoutMs: 10,
        }),
      );
      const sibling = renderAdmissionHook();
      let holderRun;
      let siblingRun;
      act(() => {
        holderRun = holder.result.current.run(
          { saved_query_id: "holder" },
          true,
        );
        siblingRun = sibling.result.current.run(
          { saved_query_id: "sibling" },
          true,
        );
      });
      expect(postsFor("sibling")).toBe(0);
      await act(async () => {
        if (pastBudget) await vi.advanceTimersByTimeAsync(10);
        await holderRun;
      });
      // The holder stays mounted, so only its own failure path frees the turn.
      expect(holder.result.current.error).toBe(holderError.message);
      expect(postsFor("holder")).toBe(1);
      expect(postsFor("sibling")).toBe(1);
      await act(async () => siblingRun);
      expect(sibling.result.current.job).toMatchObject({
        id: "sibling",
        state: "succeeded",
      });
    },
  );

  it("releases the turn when cancelling the previous job fails", async () => {
    sqlApi.runSaved.mockImplementation(async ({ saved_query_id: id }) => ({
      id,
      state: id === "first" ? "running" : "succeeded",
    }));
    sqlApi.result.mockReturnValue(new Promise(() => {}));
    sqlApi.cancel.mockRejectedValue(new Error("cancel failed"));
    const first = renderAdmissionHook();
    const second = renderAdmissionHook();
    let secondRun;
    await act(async () => {
      await first.result.current.run({ saved_query_id: "first" }, true);
      secondRun = second.result.current.run({ saved_query_id: "second" }, true);
    });
    expect(postsFor("second")).toBe(0);
    await act(async () => {
      await first.result.current.run({ saved_query_id: "first" }, true);
      await secondRun;
    });
    expect(first.result.current.error).toBe("cancel failed");
    expect(postsFor("first")).toBe(1);
    expect(second.result.current.job).toMatchObject({
      id: "second",
      state: "succeeded",
    });
  });

  it("releases the turn when polling gives up on an active job", async () => {
    vi.useFakeTimers();
    sqlApi.runSaved.mockImplementation(async ({ saved_query_id: id }) => ({
      id,
      state: id === "first" ? "running" : "succeeded",
    }));
    sqlApi.result.mockRejectedValue({
      statusCode: 503,
      message: "Result unavailable",
    });
    const first = renderAdmissionHook();
    const second = renderAdmissionHook();
    let secondRun;
    await act(async () => {
      await first.result.current.run({ saved_query_id: "first" }, true);
      secondRun = second.result.current.run({ saved_query_id: "second" }, true);
    });
    expect(postsFor("second")).toBe(0);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(125_000);
      await secondRun;
    });
    expect(first.result.current.job.state).toBe("unavailable");
    expect(second.result.current.job).toMatchObject({
      id: "second",
      state: "succeeded",
    });
  });

  it.each(["succeeds", "fails"])(
    "releases the turn after cancelling an active job when the cancel %s",
    async (outcome) => {
      sqlApi.runSaved.mockImplementation(async ({ saved_query_id: id }) => ({
        id,
        state: id === "first" ? "running" : "succeeded",
      }));
      sqlApi.result.mockReturnValue(new Promise(() => {}));
      sqlApi.cancel.mockImplementation(async (_, id) => {
        if (outcome === "fails") throw new Error("cancel failed");
        return { id, state: "cancelled" };
      });
      const first = renderAdmissionHook();
      const second = renderAdmissionHook();
      let secondRun;
      await act(async () => {
        await first.result.current.run({ saved_query_id: "first" }, true);
        secondRun = second.result.current.run(
          { saved_query_id: "second" },
          true,
        );
      });
      expect(postsFor("second")).toBe(0);
      await act(async () => {
        await first.result.current.cancel();
        await secondRun;
      });
      expect(sqlApi.cancel).toHaveBeenCalledWith("project", "first");
      expect(second.result.current.job).toMatchObject({
        id: "second",
        state: "succeeded",
      });
    },
  );
});
