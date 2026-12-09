import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { SANDBOX_SETTINGS_ROLES } from "src/routes/sections/omega";

/**
 * Whether the viewer may open sandbox settings, by the same roles and the
 * same reading as the Settings route's guard (RoleProtection): the
 * organization role or the workspace role is one of SANDBOX_SETTINGS_ROLES.
 */
export function useMayEditSandboxSettings() {
  const { user, role } = useSafeAuthContext();
  const orgRole = user?.organization_role;
  return Boolean(
    (orgRole && SANDBOX_SETTINGS_ROLES.includes(orgRole)) ||
      (role && SANDBOX_SETTINGS_ROLES.includes(role)),
  );
}

/**
 * Whether the reader can edit sandbox settings: what the data says when it
 * says it (a boolean), else the viewer's role, as when an older EE answers
 * 503 with no data at all.
 */
export function useCanEditSandboxSettings(canEdit) {
  const byRole = useMayEditSandboxSettings();
  return typeof canEdit === "boolean" ? canEdit : byRole;
}
