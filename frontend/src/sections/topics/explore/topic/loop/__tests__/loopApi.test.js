import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }));

// The real endpoint map, so each request goes to the path the contract
// serves.
vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return { ...actual, default: { post: http.post, get: http.get } };
});

import { cancelEvalRuns, deleteEvalTask } from "../loopApi";

const ID = "11111111-1111-4111-8111-111111111111";
const PAUSE = `/tracer/eval-task/pause_eval_task/?eval_task_id=${ID}`;
const DELETE = "/tracer/eval-task/mark_eval_tasks_deleted/";
const urls = () => http.post.mock.calls.map(([url]) => url);

beforeEach(() => {
  http.post.mockReset();
  http.get.mockReset();
  http.post.mockResolvedValue({ data: { status: true } });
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

  it("cancels the run it started that still answers, found by its question", async () => {
    const question = "Did the agent get this right for “Refund status”?";
    http.get.mockResolvedValue({
      data: {
        result: {
          runs: [
            { task_id: "run-1", status: "running", questions: [question] },
            { task_id: "run-2", status: "done", questions: [question] },
            { task_id: "run-3", status: "running", questions: ["Other?"] },
          ],
        },
      },
    });
    const task = { id: ID, name: `Instant eval (live) · ${question}` };
    expect(await cancelEvalRuns("p1", task)).toBe(1);
    expect(http.get).toHaveBeenCalledWith("/tracer/instant-eval/runs/", {
      params: { project_id: "p1", search: question, page_size: 20 },
    });
    expect(http.post).toHaveBeenCalledTimes(1);
    expect(http.post).toHaveBeenCalledWith("/tracer/instant-eval/control/", {
      project_id: "p1",
      eval_task_id: "run-1",
      action: "cancel",
    });
  });

  it("leaves the runs alone when they can't be read", async () => {
    http.get.mockRejectedValue(new Error("offline"));
    const task = { id: ID, name: "Instant eval (live) · Q?" };
    expect(await cancelEvalRuns("p1", task)).toBe(0);
    expect(await cancelEvalRuns("p1", { id: ID, name: "Other" })).toBe(0);
    expect(http.post).not.toHaveBeenCalled();
  });
});
