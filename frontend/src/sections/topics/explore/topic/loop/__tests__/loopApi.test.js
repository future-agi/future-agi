import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }));

// The real endpoint map, so each request goes to the path the contract
// serves.
vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return { ...actual, default: { post: http.post, get: http.get } };
});
vi.mock("../../../api/topicSessionsApi", () => ({
  fetchTopicSessions: vi.fn(),
}));

import { apiPath } from "src/api/contracts/api-surface";
import { fetchTopicSessions } from "../../../api/topicSessionsApi";
import {
  cancelEvalRun,
  createTopicDataset,
  deleteEvalTask,
  fetchCases,
  fetchDatasetColumns,
  loopPoll,
  replaceEvalTask,
  useTopicLoop,
} from "../loopApi";

const ID = "11111111-1111-4111-8111-111111111111";
const PAUSE = `/tracer/eval-task/pause_eval_task/?eval_task_id=${ID}`;
const DELETE = "/tracer/eval-task/mark_eval_tasks_deleted/";
const urls = () => http.post.mock.calls.map(([url]) => url);

beforeEach(() => {
  http.post.mockReset();
  http.get.mockReset();
  http.post.mockResolvedValue({ data: { status: true } });
  vi.mocked(fetchTopicSessions).mockReset();
});

describe("the columns of a dataset", () => {
  it("are read without its rows", async () => {
    http.get.mockResolvedValue({
      data: {
        result: { column_config: [{ name: "input" }, { name: "Tone" }] },
      },
    });
    expect(await fetchDatasetColumns(ID)).toEqual(["input", "Tone"]);
    expect(http.get).toHaveBeenCalledWith(
      `/model-hub/develops/${ID}/get-dataset-table/`,
      { params: { column_config_only: true } },
    );
  });

  it("are never taken for none where the answer has none", async () => {
    http.get.mockResolvedValue({ data: { result: {} } });
    await expect(fetchDatasetColumns(ID)).rejects.toThrow("No columns");
  });
});

describe("what the loop made", () => {
  it("is read at a path the contract serves", () => {
    expect(apiPath("/tracer/topics/{topic_id}/loop/", { topic_id: ID })).toBe(
      `/tracer/topics/${ID}/loop/`,
    );
  });

  it("is read again while rows or drafts come in, never after a failure", () => {
    const filling = (minutes) =>
      loopPoll({
        data: {
          dataset: {
            filling: true,
            created_at: new Date(Date.now() - minutes * 60_000).toISOString(),
          },
        },
      });
    // Rows come in within seconds; late ones are looked for less often.
    expect([filling(0), filling(1), filling(3)]).toEqual([2500, 2500, 20000]);
    expect(loopPoll({ data: { tests: [{ drafting: 3 }] } })).toBe(20000);
    expect(
      loopPoll({ data: { tests: [{ epoch: { state: "running" } }] } }),
    ).toBe(60000);
    expect(
      loopPoll({ data: { tests: [{ epoch: { state: "no_fix" } }] } }),
    ).toBe(false);
    expect(loopPoll({ data: { dataset: { filling: false }, tests: [] } })).toBe(
      false,
    );
    expect(
      loopPoll({ error: new Error("x"), data: { dataset: { filling: true } } }),
    ).toBe(false);
  });

  it("is read again whenever somebody comes back to the page", async () => {
    // The steps lead to pages where it is changed: sessions become tests in
    // an environment, an eval is paused in Tasks.
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const open = () =>
      renderHook(() => useTopicLoop({ projectId: "p1", topicId: ID }), {
        wrapper: ({ children }) =>
          React.createElement(QueryClientProvider, { client }, children),
      });
    http.get.mockResolvedValueOnce({ data: { result: { tests: [] } } });
    const before = open();
    await waitFor(() => expect(before.result.current.data?.tests).toEqual([]));
    before.unmount();

    const sent = [{ drafting: 3 }];
    http.get.mockResolvedValueOnce({ data: { result: { tests: sent } } });
    const after = open();
    // What was there shows until the new answer is in.
    expect(after.result.current.data.tests).toEqual([]);
    await waitFor(() => expect(after.result.current.data.tests).toEqual(sent));
    after.unmount();
  });
});

describe("the topic's cases", () => {
  const window = { start: "a", end: "b", cohort: "c1" };
  const read = (outcome) =>
    vi
      .mocked(fetchTopicSessions)
      .mock.calls.find(([, , params]) => params.outcome === outcome)?.[2];

  it("are those that went wrong, worst first, and some that went right", async () => {
    vi.mocked(fetchTopicSessions).mockImplementation((_, __, { outcome }) =>
      Promise.resolve({ ids: [`${outcome}-1`] }),
    );
    const cases = await fetchCases({
      projectId: "p1",
      topicId: "t1",
      lens: "want",
      window,
    });
    expect(cases.wrong).toEqual(["unresolved-1", "escalated-1", "partial-1"]);
    expect(cases.right).toEqual(["resolved-1"]);
    // The page's filter goes along.
    expect(read("unresolved")).toMatchObject({ cohort: "c1", kind: "ids" });
  });

  it("are all of a topic of what goes wrong, however they ended", async () => {
    vi.mocked(fetchTopicSessions).mockResolvedValue({ ids: ["a", "b"] });
    const cases = await fetchCases({
      projectId: "p1",
      topicId: "t1",
      lens: "short",
      window,
    });
    expect(cases).toMatchObject({ wrong: ["a", "b"], right: [] });
    expect(fetchTopicSessions).toHaveBeenCalledTimes(1);
  });

  it("go on past those an environment has, for the next ones", async () => {
    vi.mocked(fetchTopicSessions).mockResolvedValue({ ids: [] });
    await fetchCases({
      projectId: "p1",
      topicId: "t1",
      lens: "want",
      window,
      beyond: 250,
    });
    expect(read("unresolved").limit).toBe(450);
    expect(read("resolved").limit).toBe(50);
  });
});

describe("Build dataset", () => {
  it("names the topic, so its page finds the dataset by it", async () => {
    http.post.mockResolvedValue({
      data: { result: { dataset_id: "d1", dataset_name: "Refunds (2)" } },
    });
    const made = await createTopicDataset({
      projectId: "p1",
      topicId: "t1",
      filters: "Status is ERROR",
      name: "Refunds",
      ids: ["s1"],
      unit: "sessions",
      columns: [],
    });
    expect(made).toEqual({ id: "d1", name: "Refunds (2)", existing: false });
    expect(http.post.mock.calls[0][1]).toMatchObject({
      project: "p1",
      topic: { topic_id: "t1", filters: "Status is ERROR" },
      session_ids: ["s1"],
    });
  });

  it("says when somebody else just built it", async () => {
    http.post.mockResolvedValue({
      data: { result: { dataset_id: "d1", status: "existing" } },
    });
    const made = await createTopicDataset({ name: "Refunds", ids: ["t"] });
    expect(made).toMatchObject({ id: "d1", existing: true });
  });
});

describe("An eval that another takes the place of", () => {
  it("is paused, and keeps its answers", async () => {
    await replaceEvalTask({ id: ID, status: "running" });
    expect(urls()).toEqual([PAUSE]);
    await replaceEvalTask({ id: ID, status: "paused" });
    expect(urls()).toEqual([PAUSE]);
  });

  it("goes only while it has not started, and has no answer to keep", async () => {
    http.post
      .mockRejectedValueOnce(new Error("Only running tasks can be paused."))
      .mockResolvedValue({ data: { status: true } });
    await replaceEvalTask({ id: ID, status: "pending", answers: 0 });
    expect(urls()).toEqual([PAUSE, DELETE]);

    http.post.mockReset().mockRejectedValue(new Error("offline"));
    await expect(
      replaceEvalTask({ id: ID, status: "running" }),
    ).rejects.toThrow("offline");
    expect(urls()).toEqual([PAUSE]);
  });

  it("stays with its answers while it waits to start again", async () => {
    // Resumed: pending until a worker takes it.
    http.post.mockRejectedValueOnce(
      new Error("Only running tasks can be paused."),
    );
    await expect(
      replaceEvalTask({ id: ID, status: "pending", answers: 485 }),
    ).rejects.toThrow("Only running tasks can be paused.");
    expect(urls()).toEqual([PAUSE]);
  });
});

describe("Undo for Create eval", () => {
  it("pauses a running task, then deletes it", async () => {
    await deleteEvalTask({ id: ID, status: "running" });
    expect(urls()).toEqual([PAUSE, DELETE]);
  });

  it("deletes a pending task as it is: the server refuses to pause it", async () => {
    await deleteEvalTask({ id: ID, status: "pending" });
    expect(urls()).toEqual([DELETE]);
    expect(http.post).toHaveBeenLastCalledWith(DELETE, { eval_task_ids: [ID] });
  });

  it("pauses one that started since it was read, then deletes it", async () => {
    http.post
      .mockRejectedValueOnce(new Error("Cannot delete running eval tasks."))
      .mockResolvedValue({ data: { status: true } });
    await deleteEvalTask({ id: ID, status: "pending" });
    expect(urls()).toEqual([DELETE, PAUSE, DELETE]);
  });

  it("stops the run it was made with, and no other", async () => {
    expect(await cancelEvalRun("p1", "run-1")).toBe(true);
    expect(http.post).toHaveBeenCalledTimes(1);
    expect(http.post).toHaveBeenCalledWith("/tracer/instant-eval/control/", {
      project_id: "p1",
      eval_task_id: "run-1",
      action: "cancel",
    });
  });

  it("leaves a run that has ended, or can't be stopped, as it is", async () => {
    expect(await cancelEvalRun("p1", null)).toBe(false);
    expect(http.post).not.toHaveBeenCalled();
    http.post.mockRejectedValue(new Error("offline"));
    expect(await cancelEvalRun("p1", "run-1")).toBe(false);
  });

  it("takes a run that finished by itself for one that is stopped", async () => {
    http.post.mockRejectedValue({
      statusCode: 400,
      status: false,
      result: "The run has finished.",
    });
    expect(await cancelEvalRun("p1", "run-1")).toBe(true);
  });
});
