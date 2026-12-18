import axios, { endpoints } from "src/utils/axios";
import {
  readSessionOrgId,
  readSessionWorkspace,
  writeSessionWorkspace,
} from "src/contexts/WorkspaceContext";

// Unlike the one-step context switch, a menu selection can be dismissed or
// retried. Keep the request side-effect free so only an owned reply may land.
export async function requestWorkspaceChoice(id, oldId, landing, signal) {
  // Name the destination as the request's workspace, as switchWorkspace does,
  // so a retired current workspace cannot refuse the switch away from it.
  const response = await axios.post(
    endpoints.workspaces.switch,
    { old_workspace_id: oldId, new_workspace_id: id },
    { headers: { "X-Workspace-Id": id }, signal },
  );
  const workspace = response?.data?.workspace;
  return {
    id: workspace?.id || id,
    name: workspace?.name || null,
    displayName: workspace?.display_name || workspace?.name || null,
    role: response?.data?.user_role || null,
    landing,
  };
}

export function applyWorkspaceChoice({ landing, ...choice }, orgId, wsLevel) {
  writeSessionWorkspace({
    ...choice,
    wsLevel,
    orgId: orgId || readSessionWorkspace().orgId || readSessionOrgId(),
  });
  axios.defaults.headers.common["X-Workspace-Id"] = choice.id;
  window.location.assign(landing);
}
