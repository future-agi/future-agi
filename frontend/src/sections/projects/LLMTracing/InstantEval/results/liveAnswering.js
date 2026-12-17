import axios, { endpoints } from "src/utils/axios";
import { isUUID } from "src/utils/utils";
import {
  createSessionTask,
  findSessionTask,
} from "src/sections/topics/explore/topic/sessionTasks";
import {
  createContinuousTask,
  findContinuousTask,
  namedItems,
} from "../useInstantEval";

/**
 * The hub's Keep answering (ask.js:761-767): the run's questions become a
 * live eval that answers every new trace, span or session matching the
 * run's filters. A matching task already saved is used again, and turned
 * back on if it was paused. The task's id, or undefined when the create
 * could not be confirmed.
 */
export async function keepAnswering({
  projectId,
  unit,
  items,
  scopeFilters,
  userId,
}) {
  const sessions = unit === "sessions";
  // A session watch lists its questions by their evaluators' names.
  const asked = sessions
    ? (await namedItems(projectId, items)).map((item) => ({
        ...item,
        unit: "sessions",
      }))
    : items;
  const existing = sessions
    ? await findSessionTask({
        projectId,
        items: asked,
        scopeFilters,
        userId,
      })
    : await findContinuousTask({
        projectId,
        items,
        scopeFilters,
        unit,
        userId,
      });
  let taskId = existing?.id;
  let paused = existing?.status === "paused";
  if (!existing && sessions) {
    const created = await createSessionTask({
      projectId,
      items: asked,
      scopeFilters,
      userId,
    });
    taskId = created?.id;
    paused = created?.matchedStatus === "paused";
  } else if (!existing) {
    taskId = await createContinuousTask({
      projectId,
      items,
      scopeFilters,
      unit,
    });
  }
  if (typeof taskId !== "string" || !isUUID(taskId)) return undefined;
  if (paused) await axios.post(endpoints.project.resumeEvalTask(taskId), {});
  return taskId;
}

/** "Stop answering new sessions": the live task is paused, its answers kept. */
export const stopAnswering = (taskId) =>
  axios.post(endpoints.project.pauseEvalTask(taskId), {});
