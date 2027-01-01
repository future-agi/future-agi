import { useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { fetchTopicSessions } from "../../api/topicSessionsApi";
import {
  FAILING_BUCKETS,
  FAILING_CAP,
  PASSING_CAP,
  SHORT,
  pickCases,
} from "./loopModel";

// Close the loop's reads and writes on a live topic. A step is done when
// what it created exists, and the server finds that again by the topic's id
// (GET /tracer/topics/<id>/loop/): its live eval, its dataset and the tests
// its sessions became. Nothing is kept in the page, and nothing is ever
// looked up by the topic's name.

const KEY = "topics-live-loop";

export const loopKey = (projectId, topicId) => [
  KEY,
  "made",
  projectId,
  topicId,
];

// A dataset's rows come in within seconds; drafts take minutes, an Epoch more.
const FILLING_MS = 2500;
const DRAFTING_MS = 20_000;
const EPOCH_MS = 60_000;
// Rows that are not in by then are late, and looked for less often.
const FILLED_BY = 2 * 60_000;

/** How often what was made is read again while it still changes. */
export function loopPoll(state) {
  if (state?.error) return false;
  const made = state?.data;
  if (made?.dataset?.filling)
    return Date.now() - Date.parse(made.dataset.created_at) > FILLED_BY
      ? DRAFTING_MS
      : FILLING_MS;
  const tests = made?.tests ?? [];
  if (tests.some((one) => one.drafting > 0)) return DRAFTING_MS;
  return tests.some((one) => one.epoch?.state === "running") ? EPOCH_MS : false;
}

/**
 * What the loop made for the topic: `{eval, dataset, tests}`, each null (or
 * empty) when there is none.
 */
export function useTopicLoop({ projectId, topicId, enabled = true }) {
  return useQuery({
    queryKey: loopKey(projectId, topicId),
    enabled: Boolean(projectId && topicId) && enabled,
    queryFn: async ({ signal }) => {
      const { data } = await axios.get(
        apiPath("/tracer/topics/{topic_id}/loop/", { topic_id: topicId }),
        { params: { project_id: projectId }, signal },
      );
      if (!data?.result) throw new Error("No answer");
      return data.result;
    },
    staleTime: 15_000,
    // Its steps lead to pages where what they made is changed, and back: the
    // page looks again however soon somebody returns.
    refetchOnMount: "always",
    retry: 1,
    refetchInterval: (query) => loopPoll(query.state),
    meta: { errorHandled: true },
  });
}

/** Reads what was made again, after a step made or removed something. */
export function useRefreshLoop(projectId, topicId) {
  const queryClient = useQueryClient();
  return () =>
    queryClient.invalidateQueries({ queryKey: loopKey(projectId, topicId) });
}

/**
 * How many of the project's sessions Topics read in the past week, for what a
 * day of them is where the page shows less than one.
 */
export function useProjectWeek({ projectId, lens, enabled }) {
  return useQuery({
    queryKey: [KEY, "week", projectId, lens],
    enabled: Boolean(projectId) && enabled,
    queryFn: async ({ signal }) => {
      const { data } = await axios.get(apiPath("/tracer/topics/rate/"), {
        params: { project_id: projectId, lens },
        signal,
      });
      return data?.result?.source === "live" ? data.result.n : null;
    },
    staleTime: 10 * 60_000,
    retry: 1,
    meta: { errorHandled: true },
  });
}

// The most ids the topic's sessions read gives at once.
const IDS_MAX = 5000;

/**
 * The topic's cases in the window, for a dataset or for tests: up to 200
 * that went wrong (unresolved first, then escalated, then partly) and 50
 * that went right. Every session of a falls-short topic went wrong. `beyond`
 * reads so many more that went wrong: those an environment has already, for
 * the next ones come after them.
 */
export async function fetchCases({
  projectId,
  topicId,
  lens,
  window,
  beyond = 0,
  signal,
}) {
  const read = (outcome, limit) =>
    fetchTopicSessions(
      projectId,
      topicId,
      { ...window, kind: "ids", outcome, limit },
      signal,
    ).then((result) => result?.ids ?? []);
  const most = Math.min(IDS_MAX, FAILING_CAP + beyond);
  if (lens === SHORT) return pickCases({ failing: await read(null, most) });
  const [passing, ...failing] = await Promise.all([
    read("resolved", PASSING_CAP),
    ...FAILING_BUCKETS.map((outcome) => read(outcome, most)),
  ]);
  return pickCases({ failing: failing.flat(), passing });
}

/** The topic's cases, read while Build tests is open. */
export function useTopicCases({
  projectId,
  topic,
  lens,
  window,
  beyond = 0,
  enabled,
}) {
  return useQuery({
    queryKey: [
      KEY,
      "cases",
      projectId,
      topic.id,
      lens,
      window.start,
      window.end,
      window.cohort ?? null,
      beyond,
    ],
    enabled,
    queryFn: ({ signal }) =>
      fetchCases({
        projectId,
        topicId: topic.id,
        lens,
        window,
        beyond,
        signal,
      }),
    staleTime: 60_000,
    retry: 1,
    meta: { errorHandled: true },
  });
}

/**
 * Saves the cases as the topic's dataset: `{id, name, existing}`. A topic
 * has one: when somebody else just built it, that one is answered.
 */
export async function createTopicDataset({
  projectId,
  topicId,
  filters = "",
  name,
  ids,
  unit,
  columns,
}) {
  const response = await axios.post(endpoints.project.addNewDataset, {
    project: projectId,
    new_dataset_name: name,
    mapping_config: columns,
    topic: { topic_id: topicId, filters },
    ...(unit === "sessions" ? { session_ids: ids } : { trace_ids: ids }),
  });
  const made = response?.data?.result;
  if (!made?.dataset_id) throw new Error("No dataset");
  return {
    id: made.dataset_id,
    name: made.dataset_name || name,
    existing: made.status === "existing",
  };
}

/** The names of the columns a dataset has now. Throws where they can't be
 * read, for nothing may be deleted on a guess. */
export async function fetchDatasetColumns(id) {
  const { data } = await axios.get(endpoints.develop.getDatasetDetail(id), {
    params: { column_config_only: true },
  });
  const columns = data?.result?.column_config;
  if (!Array.isArray(columns)) throw new Error("No columns");
  return columns.map((column) => column.name);
}

/** Undo for Build dataset: the dataset is deleted. */
export const deleteDataset = (id) =>
  axios.delete(endpoints.develop.deleteDataset(), {
    data: { dataset_ids: [id] },
  });

/**
 * Undo for Create eval, after the task: the run it was made with ("Answers
 * now") stops while it still answers, so it frees the organization's run
 * slot. True once it answers no more, also where it had finished by itself;
 * false for a run that can't be stopped, which is left as it is.
 */
const FINISHED = /run has finished/i;
export async function cancelEvalRun(projectId, runId) {
  if (!runId) return false;
  try {
    await axios.post(endpoints.project.instantEvalControl(), {
      project_id: projectId,
      eval_task_id: runId,
      action: "cancel",
    });
    return true;
  } catch (failure) {
    const { result, message } = failure?.response?.data ?? failure ?? {};
    return [result, message].some((said) => FINISHED.test(String(said ?? "")));
  }
}

/**
 * Another eval takes the place of the topic's: the live task is paused, and
 * keeps the answers it gave. One that has not started can't be paused: it is
 * deleted if it never gave any. One that was resumed waits for its start too,
 * and is left as it is, to be paused once it runs.
 */
export async function replaceEvalTask(task) {
  if (task.status === "paused") return;
  try {
    await axios.post(endpoints.project.pauseEvalTask(task.id), {});
  } catch (failure) {
    if (task.status !== "pending" || task.answers !== 0) throw failure;
    await deleteEvalTask(task);
  }
}

/**
 * Undo for Create eval: the live task stops answering and is deleted. A
 * running task is paused first, as the server asks; a pending one has not
 * started, so the server deletes it as it is (and refuses to pause it). One
 * that started since the page read it is paused, then deleted.
 */
export async function deleteEvalTask(task) {
  const pause = () => axios.post(endpoints.project.pauseEvalTask(task.id), {});
  const remove = () =>
    axios.post(endpoints.project.markEvalsDeleted(), {
      eval_task_ids: [task.id],
    });
  if (task.status === "running") await pause();
  try {
    await remove();
  } catch (failure) {
    if (task.status === "running") throw failure;
    await pause();
    await remove();
  }
}
