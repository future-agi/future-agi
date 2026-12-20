import { createContext, useContext } from "react";

// What a page inside the Insights hub can read about it. Outside the hub the
// default says so (`inHub: false`), so a component shared with the Observe
// pages can tell where it is mounted. `hasReports` says whether the project
// has a Reports tab (every project in the hub has one; outside it, none).
export const InsightsHubContext = createContext({
  inHub: false,
  projectId: null,
  hasReports: false,
  setProject: () => {},
  // What one of the project's units is called in the hub: "session", "run"
  // (an agent) or "call" (voice), and whether that word is settled (false
  // while the project list that names it is still read).
  unitWord: "session",
  unitKnown: true,
});

// The width every hub date pill takes at least, live ("Past 30D") or inert
// ("Date range", the widest at 116 px), so the project picker beside it
// keeps one place from page to page.
export const HUB_DATE_PILL_WIDTH = 116;

/** `{ inHub, projectId, hasReports, setProject, unitWord }` */
export function useInsightsHub() {
  return useContext(InsightsHubContext);
}

// The last project opened in the hub, per workspace, so the nav item reopens
// it. A per-viewer convenience: it may be missing or unreadable, and the hub
// then opens its "pick a project" page.
const LAST_PROJECT_KEY = "insights-hub-last-project";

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
