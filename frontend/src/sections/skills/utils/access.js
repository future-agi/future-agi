import { useSkillV11Scope } from 'src/api/skills/testing';
import { useOrganization } from 'src/contexts/OrganizationContext';
import { useWorkspace } from 'src/contexts/WorkspaceContext';

// Role levels from tfc/constants/levels.py (organization and workspace share one scale).
export const SKILLS_LEVEL = { viewer: 1, operator: 2, member: 3, admin: 8 };

// Workspace membership roles as user-info (DB values) and the workspace switch
// (raw membership role, possibly a legacy display label) report them. A legacy
// membership may still hold the org-style "Viewer", which the server also
// refuses writes for.
const WORKSPACE_ROLE_LEVEL = {
  workspace_viewer: SKILLS_LEVEL.viewer,
  'Workspace Viewer': SKILLS_LEVEL.viewer,
  Viewer: SKILLS_LEVEL.viewer,
  workspace_operator: SKILLS_LEVEL.operator,
  'Workspace Operator': SKILLS_LEVEL.operator,
  workspace_member: SKILLS_LEVEL.member,
  'Workspace Member': SKILLS_LEVEL.member,
  workspace_admin: SKILLS_LEVEL.admin,
  'Workspace Admin': SKILLS_LEVEL.admin,
};

/**
 * Pure rule behind useSkillsAccess, exported for tests.
 * The role only counts when the selected organization and workspace are the
 * ones the Skills scope is using (the same rule the allowance page used), and
 * at least one level has loaded. Until then nothing is decided: canWrite and
 * isViewer are both false, so neither write actions nor viewer notices flash.
 *
 * Level follows the server's workspace write gate (User.can_write_to_workspace):
 * an organization Admin or Owner gets the higher of both levels; below Admin the
 * selected workspace's own membership role decides, so an organization Member
 * who is a Viewer in this workspace is a viewer here. wsLevel cannot tell that
 * case apart (user-info already reports it as the higher of both), so the
 * workspace role is read instead; without a known role the higher level is used.
 * Limit: the server gate reads the membership level before its role string, while
 * user-info reports the role string. Memberships changed through role-only routes can
 * leave the two disagreeing, and then this page can differ from the server.
 */
export function skillsAccess({ scope, organization, workspace }) {
  const sameScope = Boolean(organization?.isReady && workspace?.isReady
    && scope?.organizationId && scope?.workspaceId
    && organization.currentOrganizationId === scope.organizationId
    && workspace.currentWorkspaceId === scope.workspaceId);
  const known = organization?.orgLevel != null || workspace?.wsLevel != null;
  const ready = sameScope && known;
  const orgLevel = ready ? Number(organization.orgLevel) || 0 : 0;
  const roleLevel = ready && orgLevel < SKILLS_LEVEL.admin
    ? WORKSPACE_ROLE_LEVEL[workspace.currentWorkspaceRole] : undefined;
  const level = ready ? (roleLevel ?? Math.max(orgLevel, Number(workspace.wsLevel) || 0)) : 0;
  return {
    sameScope,
    ready,
    level,
    isViewer: ready && level < SKILLS_LEVEL.member,
    canWrite: ready && level >= SKILLS_LEVEL.member,
    canAdmin: ready && level >= SKILLS_LEVEL.admin,
  };
}

/**
 * Presentation-only role signal for Skills screens: hide create destinations
 * and explain disabled record actions for viewers. The server remains the
 * authority on every request; this never grants anything.
 *
 * It also returns scopeKey, which changes whenever the organization, workspace
 * or user behind the Skills scope changes, so a view keyed on it starts over
 * in the new scope, and scopeReady, true once that scope names a signed-in
 * user (useSkillV11Scope's `enabled`, which Agent contexts waits for too).
 */
export function useSkillsAccess() {
  const access = useSkillV11Scope();
  const organization = useOrganization();
  const workspace = useWorkspace();
  const rights = skillsAccess({ scope: access.scope, organization, workspace });
  return {
    ...rights,
    scope: access.scope,
    scopeKey: access.identity,
    scopeReady: Boolean(access.enabled),
  };
}
