import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import {
  PERMISSIONS,
  ROLES,
  RolePermission,
} from "src/utils/rolePermissionMapping";

// Organization owners and admins act with their organization role in every
// workspace, as the server does. Everyone else acts with their workspace role.
const ORGANIZATION_WIDE_ROLES = [ROLES.OWNER, ROLES.ADMIN];

function effectiveRole(organization, workspace) {
  if (!organization.isReady || !organization.currentOrganizationId) return null;
  if (!workspace.isReady || !workspace.currentWorkspaceId) return null;
  const organizationRole = organization.currentOrganizationRole;
  return ORGANIZATION_WIDE_ROLES.includes(organizationRole)
    ? organizationRole
    : workspace.currentWorkspaceRole;
}

// What this person may change on Observe projects in the current workspace.
// Until the organization and workspace are known, nothing is allowed.
export default function useObserveProjectPermissions() {
  const role = effectiveRole(useOrganization(), useWorkspace());
  const permissions = RolePermission.OBSERVABILITY;
  return {
    canEdit: permissions[PERMISSIONS.CREATE_EDIT_PROJECT][role] === true,
    canDelete: permissions[PERMISSIONS.DELETE_PROJECT][role] === true,
  };
}
