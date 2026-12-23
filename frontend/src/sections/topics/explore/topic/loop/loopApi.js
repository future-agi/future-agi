import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { fetchTopicSessions } from "../../api/topicSessionsApi";
import { findSessionTask } from "../sessionTasks";
import {
  FAILING_BUCKETS,
  FAILING_CAP,
  PASSING_CAP,
  datasetPrefix,
  evalPrefix,
  pickCases,
} from "./loopModel";

// Close the loop's reads and writes on a live topic. A step is done when
// what it created exists, so each read here finds it again: the eval's live
// task by its question, the dataset by its name. Nothing is kept in the
// page.

const KEY = "topics-live-loop";

export const loopKeys = Object.freeze({
  eval: (projectId, name) => [KEY, "eval", projectId, name],
  dataset: (projectId, name) => [KEY, "dataset", projectId, name],
});

/**
 * The live eval this topic's Create eval saved (a continuous task on every
 * new session, asking the topic's question), or null.
 */
export function useTopicEvalTask({ projectId, name, enabled = true }) {
  const { user } = useSafeAuthContext();
  return useQuery({
    queryKey: [...loopKeys.eval(projectId, name), user?.id],
    enabled: Boolean(projectId && name) && enabled,
    queryFn: ({ signal }) =>
      findSessionTask({
        projectId,
        prefix: evalPrefix(name),
        scopeFilters: [],
        userId: user?.id,
        signal,
      }),
    staleTime: 30_000,
    retry: 1,
    meta: { errorHandled: true },
  });
}

/** The newest dataset this topic's Build dataset named, or null. */
export async function findTopicDataset({ name, signal }) {
  const prefix = datasetPrefix(name);
  const { data } = await axios.get(endpoints.develop.getDatasets(), {
    params: { search_text: prefix, page: 0, page_size: 25 },
    signal,
  });
  const rows = data?.result?.datasets;
  if (!Array.isArray(rows)) throw new Error("No dataset list");
  const mine = rows.filter(
    (row) =>
      row?.id &&
      typeof row.name === "string" &&
      row.name.toLowerCase().startsWith(prefix.toLowerCase()),
  );
  mine.sort((a, b) =>
    String(b.created_at ?? "").localeCompare(String(a.created_at ?? "")),
  );
  return mine[0] ?? null;
}

export function useTopicDataset({ projectId, name, enabled = true }) {
  return useQuery({
    queryKey: loopKeys.dataset(projectId, name),
    enabled: Boolean(projectId && name) && enabled,
    queryFn: ({ signal }) => findTopicDataset({ name, signal }),
    staleTime: 30_000,
    retry: 1,
    meta: { errorHandled: true },
  });
}

/**
 * The cases Build dataset copies from the topic in the window: up to 200
 * that went wrong (unresolved first, then escalated, then partly) and 50
 * that went right.
 */
export async function fetchCases({ projectId, topicId, window, signal }) {
  const read = (outcome, limit) =>
    fetchTopicSessions(
      projectId,
      topicId,
      { ...window, kind: "ids", outcome, limit },
      signal,
    ).then((result) => result?.ids ?? []);
  const [passing, ...failing] = await Promise.all([
    read("resolved", PASSING_CAP),
    ...FAILING_BUCKETS.map((outcome) => read(outcome, FAILING_CAP)),
  ]);
  return pickCases({ failing: failing.flat(), passing });
}

/** Saves the cases as a new dataset; its id. */
export async function createTopicDataset({
  projectId,
  name,
  ids,
  unit,
  columns,
}) {
  const response = await axios.post(endpoints.project.addNewDataset, {
    project: projectId,
    new_dataset_name: name,
    mapping_config: columns,
    ...(unit === "sessions" ? { session_ids: ids } : { trace_ids: ids }),
  });
  const id =
    response?.data?.result?.dataset_id ?? response?.data?.result?.datasetId;
  if (!id) throw new Error("No dataset");
  return id;
}

/** Undo for Build dataset: the dataset is deleted. */
export const deleteDataset = (id) =>
  axios.delete(endpoints.develop.deleteDataset(), {
    data: { dataset_ids: [id] },
  });

// A run still answering: not done, cancelled or failed.
const ENDED_RUNS = new Set(["done", "cancelled", "failed"]);
const LIVE_PREFIX = "Instant eval (live) · ";

/**
 * Undo for Create eval, after the task: the run Create eval started on the
 * topic's sessions now ("Answers now") is cancelled while it still answers,
 * so it frees the organization's run slot. It is found by the live task's
 * question. A run that can't be read or cancelled is left as it is.
 */
export async function cancelEvalRuns(projectId, task) {
  const name = String(task?.name ?? "");
  if (!name.startsWith(LIVE_PREFIX)) return 0;
  const question = name.slice(LIVE_PREFIX.length);
  try {
    const { data } = await axios.get(endpoints.project.instantEvalRuns(), {
      // The list searches run names (its prefix and the question) by at
      // most 200 characters.
      params: {
        project_id: projectId,
        search: question.slice(0, 200),
        page_size: 20,
      },
    });
    const runs = (data?.result?.runs ?? []).filter(
      (run) =>
        run?.task_id &&
        !ENDED_RUNS.has(run.status) &&
        (run.questions ?? []).some((asked) =>
          String(asked ?? "").startsWith(question),
        ),
    );
    await Promise.all(
      runs.map((run) =>
        axios.post(endpoints.project.instantEvalControl(), {
          project_id: projectId,
          eval_task_id: run.task_id,
          action: "cancel",
        }),
      ),
    );
    return runs.length;
  } catch {
    return 0;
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
