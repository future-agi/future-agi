import { createContext, useContext } from "react";

export const TopicsContext = createContext({
  projectId: null,
  inTopics: false,
});
export function useTopicsContext() {
  return useContext(TopicsContext);
}

// Remember a project independently of Insights.
const LAST_PROJECT_KEY = "topics-last-project";

const keyFor = (workspaceId) => `${LAST_PROJECT_KEY}:${workspaceId}`;

export function readRememberedProject(workspaceId) {
  if (!workspaceId) return null;
  try {
    return globalThis.localStorage?.getItem(keyFor(workspaceId)) || null;
  } catch {
    return null;
  }
}

export function rememberProject(workspaceId, projectId) {
  if (!workspaceId || !projectId) return;
  try {
    globalThis.localStorage?.setItem(keyFor(workspaceId), projectId);
  } catch {
    // Storage is blocked or full: the hub just won't reopen this project.
  }
}

/** Forgets the project, if it is the remembered one (deleted or no access). */
export function forgetProject(workspaceId, projectId) {
  if (!workspaceId) return;
  try {
    if (globalThis.localStorage?.getItem(keyFor(workspaceId)) === projectId) {
      globalThis.localStorage.removeItem(keyFor(workspaceId));
    }
  } catch {
    // Nothing to clean up when storage cannot be read.
  }
}
