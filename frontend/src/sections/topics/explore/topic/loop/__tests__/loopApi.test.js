import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ post: vi.fn() }));

// The real endpoint map, so each request goes to the path the contract
// serves.
vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return { ...actual, default: { post: http.post } };
});

import { deleteEvalTask } from "../loopApi";

const ID = "11111111-1111-4111-8111-111111111111";
const PAUSE = `/tracer/eval-task/pause_eval_task/?eval_task_id=${ID}`;
const DELETE = "/tracer/eval-task/mark_eval_tasks_deleted/";
const urls = () => http.post.mock.calls.map(([url]) => url);

beforeEach(() => {
  http.post.mockReset();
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
});
