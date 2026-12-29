import { isUUID } from "src/utils/utils";
import {
  LiveTaskUnchecked,
  OTHERS_ANNOTATIONS,
  createContinuousTask,
  findContinuousTask,
  resumeLiveTask,
  stopLiveTask,
} from "../useInstantEval";

/**
 * The hub's Keep answering (ask.js:761-767): the run's questions become a
 * live eval that answers every new trace, span or session matching the
 * run's filters. A matching task already saved is used again, one already
 * answering first, and turned back on if it was paused. `userId` is whose
 * "My annotations" the filters mean (the run's starter): the server binds a
 * new task's to whoever saves it, so only they save one. The task's id, or
 * undefined when the create could not be confirmed.
 */
export async function keepAnswering({
  projectId,
  unit,
  items,
  scopeFilters,
  userId,
  signedInId,
}) {
  const existing = await findContinuousTask({
    projectId,
    items,
    scopeFilters,
    unit,
    userId,
    preferActive: true,
  });
  let taskId = existing?.id;
  let paused = existing?.status === "paused";
  if (!existing) {
    const othersAnnotations =
      String(userId ?? "") !== String(signedInId ?? "") &&
      (scopeFilters || []).some((item) => item?.column_id === "my_annotations");
    if (othersAnnotations) throw new LiveTaskUnchecked(OTHERS_ANNOTATIONS);
    // A session task the server already has is handed back, not saved
    // twice; a paused one is turned back on below.
    const created = await createContinuousTask({
      projectId,
      items,
      scopeFilters,
      unit,
      userId,
    });
    taskId = created?.id;
    paused = created?.matchedStatus === "paused";
  }
  if (typeof taskId !== "string" || !isUUID(taskId)) return undefined;
  if (paused) await resumeLiveTask(taskId);
  return taskId;
}

/** "Stop answering new sessions": the live task is paused, its answers kept. */
export const stopAnswering = (taskId) => stopLiveTask(taskId);
