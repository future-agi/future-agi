import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ post: vi.fn() }));

// The real endpoint map, so each request goes to the path the contract
// serves.
vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return { ...actual, default: { post: http.post } };
});

import { resumeLiveTask, stopLiveTask } from "../useInstantEval";

const TASK = "11111111-1111-4111-8111-111111111111";
const PAUSE = `/tracer/eval-task/pause_eval_task/?eval_task_id=${TASK}`;
const DELETE = "/tracer/eval-task/mark_eval_tasks_deleted/";
const refused = (message) =>
  Object.assign(new Error("Request failed with status code 400"), {
    response: { status: 400, data: { status: false, message } },
  });

beforeEach(() => {
  http.post.mockReset();
});

describe("Stop answering", () => {
  it("pauses a running task, keeping it", async () => {
    http.post.mockResolvedValue({ data: { status: true } });
    await stopLiveTask(TASK);
    expect(http.post.mock.calls.map(([url]) => url)).toEqual([PAUSE]);
  });

  // A resumed task is pending again while it still holds its answers.
  const PENDING =
    "Cannot pause eval task with status 'pending'. Only running tasks can be paused.";
  it.each([
    ["the raw request error", refused(PENDING)],
    [
      "the app's error envelope",
      { status: false, message: PENDING, statusCode: 400 },
    ],
  ])(
    "never deletes a pending task, keeping its answers (%s)",
    async (_shape, failure) => {
      http.post.mockImplementation(async (url) => {
        if (url === PAUSE) throw failure;
        return { data: { status: true } };
      });
      await expect(stopLiveTask(TASK)).rejects.toBe(failure);
      expect(http.post.mock.calls.map(([url]) => url)).toEqual([PAUSE]);
      expect(http.post).not.toHaveBeenCalledWith(DELETE, expect.anything());
    },
  );

  it("deletes nothing when the pause fails for another reason", async () => {
    http.post.mockRejectedValue(refused("Eval task not found"));
    await expect(stopLiveTask(TASK)).rejects.toThrow();
    expect(http.post).toHaveBeenCalledTimes(1);
  });
});

describe("Answering again", () => {
  const RESUME = `/tracer/eval-task/unpause_eval_task/?eval_task_id=${TASK}`;

  it("goes back over the stop, unless it starts from now", async () => {
    http.post.mockResolvedValue({ data: { status: true } });
    await resumeLiveTask(TASK);
    await resumeLiveTask(TASK, { fromNow: true });
    expect(http.post.mock.calls).toEqual([
      [RESUME, {}],
      [RESUME, {}, { params: { from_now: true } }],
    ]);
  });
});
