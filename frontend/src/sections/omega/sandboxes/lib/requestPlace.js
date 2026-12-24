import axios from "src/utils/axios";

/**
 * Which company and workspace a request of this tab is for right now. Both are
 * read anew for each request, and they change as soon as somebody switches, a
 * moment before the page loads again.
 */
export function requestPlace() {
  const chosen = axios.defaults?.headers?.common ?? {};
  return `${chosen["X-Organization-Id"] ?? ""}/${chosen["X-Workspace-Id"] ?? ""}`;
}

export const PLACE_CHANGED =
  "You switched to another workspace before this was sent, so nothing was changed.";

/**
 * For the client's `onSend`: a request that was started here is not sent once
 * the tab is in another workspace.
 */
export function onlyHere() {
  const place = requestPlace();
  return () => {
    if (requestPlace() !== place) throw new Error(PLACE_CHANGED);
  };
}
