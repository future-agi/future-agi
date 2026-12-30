import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import {
  GATEWAY_ADMIN_LEVEL,
  WORKSPACE_WRITE_LEVEL,
} from "../constants/gatewayAdmin";

// The roles that write to a workspace, by the exact names the server compares
// (tfc/constants/roles.py RolePermissions.WRITE_ACCESS_ROLES). Any other name,
// a legacy "Viewer" or "Operator" included, is refused there and here.
const WORKSPACE_WRITE_ROLES = [
  "Owner",
  "Admin",
  "Member",
  "workspace_admin",
  "workspace_member",
];

const ALLOWED = { canCreate: true, denied: false, isLoading: false };
const DENIED = { canCreate: false, denied: true, isLoading: false };
const PENDING = { canCreate: false, denied: false, isLoading: true };
const UNAVAILABLE = { canCreate: false, denied: false, isLoading: false };

// A new gateway key needs the Member level or above in the organization and
// write access to the current workspace (agentcc/permissions.py
// CanManageGatewayAPIKeys). An organization Owner or Admin writes to every
// workspace; for a Member the workspace role decides. It is read from the role
// name, because wsLevel is the higher of the organization and workspace levels
// and so never shows a Member's lower workspace role.
//
// - canCreate: the confirmed roles allow it.
// - denied: a known role is too low, so the control shows the reason.
// - isLoading: a role that decides is not confirmed yet. The organization can
//   be ready from the tab's storage before its level is known, and a stored
//   workspace role is only a hint until the workspace is ready.
//
// All three are false without an organization, and for a Member without a
// workspace: the server makes a new key in a workspace.
export function useKeyCreateAccess() {
  const { orgLevel, currentOrganizationId, isReady } = useOrganization();
  const { currentWorkspaceRole, isReady: workspaceReady } = useWorkspace();
  const level = orgLevel != null && orgLevel !== "" ? Number(orgLevel) : NaN;

  if (!isReady) return PENDING;
  if (!currentOrganizationId) return UNAVAILABLE;
  if (!Number.isFinite(level)) return PENDING;
  if (level < WORKSPACE_WRITE_LEVEL) return DENIED;
  if (level >= GATEWAY_ADMIN_LEVEL) return ALLOWED;
  if (!workspaceReady) return PENDING;
  if (!currentWorkspaceRole) return UNAVAILABLE;
  return WORKSPACE_WRITE_ROLES.includes(currentWorkspaceRole)
    ? ALLOWED
    : DENIED;
}
