import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";

const LEVEL_VIEWER = 1;
const LEVEL_MEMBER = 3;
const LEVEL_ADMIN = 8;

const WORKSPACE_ROLE_LEVEL = {
  workspace_viewer: LEVEL_VIEWER,
  "Workspace Viewer": LEVEL_VIEWER,
  Viewer: LEVEL_VIEWER,
  workspace_member: LEVEL_MEMBER,
  "Workspace Member": LEVEL_MEMBER,
  workspace_admin: LEVEL_ADMIN,
  "Workspace Admin": LEVEL_ADMIN,
};

/**
 * Presentation-only check matching User.can_write_to_workspace:
 * returns true only when role data has loaded and the caller's effective
 * workspace level is below Member (i.e. Viewer). Returns false before role
 * data is loaded so existing non-provider tests and initial renders stay stable.
 */
export function isObserveViewer({ organization, workspace }) {
  const known =
    organization?.orgLevel != null ||
    workspace?.wsLevel != null ||
    Boolean(workspace?.currentWorkspaceRole);
  if (!known) return false;

  const orgLevel = Number(organization?.orgLevel) || 0;
  if (orgLevel >= LEVEL_ADMIN) return false;

  const roleLevel = WORKSPACE_ROLE_LEVEL[workspace?.currentWorkspaceRole];
  const level = roleLevel ?? Math.max(orgLevel, Number(workspace?.wsLevel) || 0);
  return level < LEVEL_MEMBER;
}

export function useIsObserveViewer() {
  const organization = useOrganization();
  const workspace = useWorkspace();
  return isObserveViewer({ organization, workspace });
}
