import { useAuthContext } from "src/auth/hooks";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import {
  PERMISSIONS,
  ROLES,
  RolePermission,
} from "src/utils/rolePermissionMapping";

// Unlocking a version is stricter than locking it: owners and admins only.
const UNLOCK_ADMINS = [ROLES.OWNER, ROLES.ADMIN, ROLES.WORKSPACE_ADMIN];

// They keep this role in every workspace of the organization, as on the server.
const ORGANIZATION_WIDE_ROLES = [ROLES.OWNER, ROLES.ADMIN];

export default function useSimulationAccess() {
  // The auth context's role is the one in the person's default workspace. This
  // tab may be on another, whose role the workspace context has once it loads.
  const { role: defaultRole } = useAuthContext();
  const { currentWorkspaceRole } = useWorkspace();
  const { currentOrganizationRole } = useOrganization();
  const role = ORGANIZATION_WIDE_ROLES.includes(currentOrganizationRole)
    ? currentOrganizationRole
    : currentWorkspaceRole || defaultRole;
  const permissions = RolePermission.SIMULATION_AGENT;
  return {
    canCreate: Boolean(permissions[PERMISSIONS.CREATE][role]),
    canEdit: Boolean(permissions[PERMISSIONS.UPDATE][role]),
    canRun: Boolean(permissions[PERMISSIONS.RUN_SIMULATION_TEST][role]),
    canUnlockVersion: UNLOCK_ADMINS.includes(role),
  };
}
