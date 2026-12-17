import { beforeEach, expect, it, vi } from "vitest";
import {
  createSessionTask,
  findSessionTask,
  liveTaskName,
} from "../sessionTasks";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: http,
  readQuery: vi.fn(),
  endpoints: {
    project: {
      getEvalTaskList: () => "/tasks",
      createEvalTask: () => "/task",
    },
  },
}));

const projectId = "project";
const question = "Did this session involve refunds?";
const item = { name: question, question, configId: "cfg", unit: "sessions" };
const items = [item];
const windowFilter = {
  column_id: "created_at",
  filter_config: {
    filter_op: "between",
    filter_value: ["2026-12-01", "2026-12-07"],
  },
};
const mine = {
  column_id: "my_annotations",
  filter_config: {
    filter_type: "text",
    filter_op: "equals",
    filter_value: "needs review",
  },
};
const bound = {
  ...mine,
  filter_config: { ...mine.filter_config, user_id: "alice" },
};
const task = {
  id: "running",
  name: liveTaskName(question),
  status: "running",
  run_type: "continuous",
  row_type: "sessions",
  sampling_rate: 100,
  evals_applied: [question],
  filters_applied: { project_id: projectId, filters: [bound] },
};
const answer = (result) => ({ data: { status: true, result } });
const input = {
  projectId,
  items,
  userId: "alice",
  scopeFilters: [windowFilter, bound],
};

beforeEach(() => {
  http.get.mockReset();
  http.post.mockReset();
});

it("creates one watch over new sessions without carrying over the report dates or user binding", async () => {
  http.post.mockResolvedValue(
    answer({ id: "existing", matched_status: "paused" }),
  );
  await expect(createSessionTask(input)).resolves.toEqual({
    id: "existing",
    matchedStatus: "paused",
  });
  expect(http.post).toHaveBeenCalledWith("/task", {
    name: liveTaskName(question),
    project: projectId,
    evals: ["cfg"],
    filters: { filters: [mine] },
    run_type: "continuous",
    row_type: "sessions",
    sampling_rate: 100,
    reuse_existing: true,
  });
});

it("does not turn trace evaluators into session watches", async () => {
  await expect(
    createSessionTask({ ...input, items: [{ ...item, unit: "traces" }] }),
  ).rejects.toMatchObject({ name: "LiveTaskUnchecked" });
  expect(http.post).not.toHaveBeenCalled();
});

it("refuses to look up or save a report bound to someone else's annotations", async () => {
  for (const action of [findSessionTask, createSessionTask]) {
    await expect(action({ ...input, userId: "bob" })).rejects.toMatchObject({
      name: "LiveTaskUnchecked",
    });
  }
  expect(http.get).not.toHaveBeenCalled();
  expect(http.post).not.toHaveBeenCalled();
});

it("checks sampling, row type, project, evaluator and scope before accepting a matching task", async () => {
  const table = [
    { ...task, row_type: "traces" },
    { ...task, evals_applied: ["another question"] },
    { ...task, sampling_rate: 10 },
    { ...task, sampling_policy: { kind: "cohort" } },
    {
      ...task,
      filters_applied: { ...task.filters_applied, project_id: "other" },
    },
    {
      ...task,
      filters_applied: { ...task.filters_applied, session_ids: ["id"] },
    },
    { ...task, filters_applied: { filters: [mine] } },
    { ...task, status: "deleted" },
  ];
  http.get.mockResolvedValue(answer({ table }));
  await expect(findSessionTask(input)).resolves.toBeNull();
});

it("prefers an active matching task to a paused one on an earlier page", async () => {
  const paused = { ...task, id: "paused", status: "paused" };
  http.get
    .mockResolvedValueOnce(answer({ table: Array(50).fill(paused) }))
    .mockResolvedValueOnce(answer({ table: [task] }));
  await expect(findSessionTask(input)).resolves.toEqual(task);
  expect(http.get).toHaveBeenCalledTimes(2);
});

it("finds a topic's eval by the start of its question, whatever follows it", async () => {
  const prefix = "Did the agent get this right for “Refunds”?";
  const edited = {
    ...task,
    name: liveTaskName(`${prefix} It passes when: Say pending.`),
    filters_applied: {},
  };
  const other = {
    ...edited,
    id: "other",
    name: liveTaskName("Did the agent get this right for “Returns”?"),
  };
  http.get.mockResolvedValue(answer({ table: [other, edited] }));
  await expect(
    findSessionTask({ projectId, prefix, scopeFilters: [], userId: "alice" }),
  ).resolves.toEqual(edited);
  expect(http.get.mock.calls[0][1].params.name).toBe(liveTaskName(prefix));
});

it("does not assume an unreadable response means there is no task", async () => {
  http.get.mockResolvedValue(answer({}));
  await expect(findSessionTask(input)).rejects.toMatchObject({
    name: "LiveTaskUnchecked",
  });
});
