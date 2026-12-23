import { useAuthContext } from "src/auth/hooks";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import {
  PERMISSIONS,
  ROLES,
  RolePermission,
} from "src/utils/rolePermissionMapping";

// Unlocking a version is stricter than locking it: owners and admins only.
const UNLOCK_ADMINS = [ROLES.OWNER, ROLES.ADMIN, ROLES.WORKSPACE_ADMIN];

export default function useSimulationAccess() {
  // The auth context's role is the one in the person's default workspace. This
  // tab may be on another, whose role the workspace context has once it loads.
  const { role: defaultRole } = useAuthContext();
  const { currentWorkspaceRole } = useWorkspace();
  const role = currentWorkspaceRole || defaultRole;
  const permissions = RolePermission.SIMULATION_AGENT;
  return {
    canCreate: Boolean(permissions[PERMISSIONS.CREATE][role]),
    canEdit: Boolean(permissions[PERMISSIONS.UPDATE][role]),
    canRun: Boolean(permissions[PERMISSIONS.RUN_SIMULATION_TEST][role]),
    canUnlockVersion: UNLOCK_ADMINS.includes(role),
  };
}
