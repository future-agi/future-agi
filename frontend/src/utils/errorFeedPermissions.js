import { useAuthContext } from "src/auth/hooks";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { ROLES } from "src/utils/rolePermissionMapping";

const MEMBER_LEVEL = 3;
const ADMIN_LEVEL = 8;

const normalizeRole = (role) =>
  String(role || "")
    .trim()
    .toLowerCase();

const ORG_GLOBAL_WRITE_ROLES = new Set([
  ROLES.OWNER.toLowerCase(),
  ROLES.ADMIN.toLowerCase(),
]);

const VIEWER_ROLES = new Set([
  ROLES.VIEWER.toLowerCase(),
  ROLES.WORKSPACE_VIEWER.toLowerCase(),
  "workspace viewer",
  "member_view_only",
]);

const WRITER_ROLES = new Set([
  ROLES.OWNER.toLowerCase(),
  ROLES.ADMIN.toLowerCase(),
  ROLES.MEMBER.toLowerCase(),
  ROLES.WORKSPACE_ADMIN.toLowerCase(),
  ROLES.WORKSPACE_MEMBER.toLowerCase(),
  "workspace admin",
  "workspace member",
]);

/**
 * Determine whether the current user can perform workspace-scoped triage
 * writes in Error Feed, mirroring backend `User.can_write_to_workspace`.
 *
 * Org Owners and Admins have global write access across workspaces. Otherwise,
 * active workspace role/level takes precedence over org/default role so a
 * Member assigned `workspace_viewer` on the active workspace is treated as
 * read-only. Returns `true` when no role metadata is present (e.g. unmocked
 * unit test renders).
 */
export function canTriageErrorFeed({ organization, workspace, auth } = {}) {
  const orgRole = normalizeRole(
    organization?.currentOrganizationRole ?? auth?.user?.organization_role,
  );
  const orgLevel =
    organization?.orgLevel ?? auth?.orgLevel ?? auth?.user?.org_level ?? null;

  if (
    ORG_GLOBAL_WRITE_ROLES.has(orgRole) ||
    (typeof orgLevel === "number" && orgLevel >= ADMIN_LEVEL)
  ) {
    return true;
  }

  const wsRole = normalizeRole(workspace?.currentWorkspaceRole);
  const wsLevel = workspace?.wsLevel ?? null;

  if (typeof wsLevel === "number") {
    return wsLevel >= MEMBER_LEVEL;
  }
  if (wsRole) {
    if (VIEWER_ROLES.has(wsRole)) return false;
    if (WRITER_ROLES.has(wsRole)) return true;
  }

  const fallbackWsLevel = auth?.wsLevel ?? auth?.user?.ws_level ?? null;
  if (typeof fallbackWsLevel === "number") {
    return fallbackWsLevel >= MEMBER_LEVEL;
  }

  const fallbackRole = normalizeRole(
    auth?.user?.default_workspace_role ?? auth?.role,
  );
  if (fallbackRole) {
    if (VIEWER_ROLES.has(fallbackRole)) return false;
    if (WRITER_ROLES.has(fallbackRole)) return true;
  }

  if (typeof orgLevel === "number") {
    return orgLevel >= MEMBER_LEVEL;
  }
  if (orgRole) {
    if (VIEWER_ROLES.has(orgRole)) return false;
    if (WRITER_ROLES.has(orgRole)) return true;
  }

  return true;
}

/**
 * Presentation-only check for hiding Error Feed triage controls from viewers.
 */
export function useCanTriageErrorFeed() {
  const auth = useAuthContext();
  const organization = useOrganization();
  const workspace = useWorkspace();

  return canTriageErrorFeed({ organization, workspace, auth });
}
