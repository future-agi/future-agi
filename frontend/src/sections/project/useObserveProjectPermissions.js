import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

export default function useObserveProjectPermissions() {
  const org = useOrganization();
  const workspace = useWorkspace();
  const role =
    org.isReady &&
    org.currentOrganizationId &&
    workspace.isReady &&
    workspace.currentWorkspaceId &&
    workspace.currentWorkspaceRole;
  const permissions = RolePermission.OBSERVABILITY;
  return {
    canEdit: permissions[PERMISSIONS.CREATE_EDIT_PROJECT][role] === true,
    canDelete: permissions[PERMISSIONS.DELETE_PROJECT][role] === true,
  };
}
