import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useWorkspace } from "src/contexts/WorkspaceContext";

/** Roles that may open Settings → Sandboxes (EE re-checks owner/admin on save). */
export const SANDBOX_SETTINGS_ROLES = ["Owner", "Admin", "workspace_admin"];

const ADMIN_ROLE_KEYS = new Set([
  ...SANDBOX_SETTINGS_ROLES.map((item) => item.toLowerCase()),
  "owner",
  "admin",
  "workspace_owner",
  "workspace_admin",
]);

export function isSandboxAdminRole(role) {
  return (
    typeof role === "string" && ADMIN_ROLE_KEYS.has(role.trim().toLowerCase())
  );
}

/**
 * Whether the viewer may open sandbox settings, by the same roles and the
 * same reading as the Settings route's guard (RoleProtection): the
 * organization role, auth role, or current workspace role is an Owner/Admin role.
 */
export function useMayEditSandboxSettings() {
  const { user, role } = useSafeAuthContext() || {};
  const workspace = useWorkspace() || {};
  const orgRole = user?.organization_role;
  const workspaceRole = workspace.currentWorkspaceRole;
  return Boolean(
    isSandboxAdminRole(orgRole) ||
      isSandboxAdminRole(role) ||
      isSandboxAdminRole(workspaceRole),
  );
}

/**
 * Whether the reader can edit sandbox settings: what the data says when it
 * says it (a boolean), else the viewer's role, as when an older EE answers
 * 503 with no data at all or EE's deployment-off response sets canEdit:false
 * unconditionally.
 */
export function useCanEditSandboxSettings(canEdit) {
  const byRole = useMayEditSandboxSettings();
  return typeof canEdit === "boolean" ? canEdit : byRole;
}
