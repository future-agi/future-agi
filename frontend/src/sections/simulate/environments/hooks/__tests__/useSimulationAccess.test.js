import { describe, it, expect, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { ROLES } from "src/utils/rolePermissionMapping";

vi.unmock("src/sections/simulate/environments/hooks/useSimulationAccess");

const auth = vi.hoisted(() => ({
  role: null,
  workspaceRole: null,
  organizationRole: null,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: auth.role }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationRole: auth.organizationRole }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: auth.workspaceRole }),
}));

const { default: useSimulationAccess } = await import("../useSimulationAccess");

const accessFor = (role, workspaceRole = null, organizationRole = null) => {
  Object.assign(auth, { role, workspaceRole, organizationRole });
  return renderHook(() => useSimulationAccess()).result.current;
};

describe("useSimulationAccess", () => {
  it.each([ROLES.VIEWER, ROLES.WORKSPACE_VIEWER])(
    "gives a %s no edit or run",
    (role) => {
      expect(accessFor(role)).toEqual({
        canCreate: false,
        canEdit: false,
        canRun: false,
        canUnlockVersion: false,
      });
    },
  );

  it.each([
    ROLES.OWNER,
    ROLES.ADMIN,
    ROLES.MEMBER,
    ROLES.WORKSPACE_ADMIN,
    ROLES.WORKSPACE_MEMBER,
  ])("lets a %s edit and run", (role) => {
    expect(accessFor(role)).toMatchObject({
      canCreate: true,
      canEdit: true,
      canRun: true,
    });
  });

  it.each([ROLES.OWNER, ROLES.ADMIN, ROLES.WORKSPACE_ADMIN])(
    "lets a %s unlock a locked version",
    (role) => {
      expect(accessFor(role).canUnlockVersion).toBe(true);
    },
  );

  it.each([ROLES.MEMBER, ROLES.WORKSPACE_MEMBER])(
    "keeps a %s from unlocking a locked version",
    (role) => {
      expect(accessFor(role).canUnlockVersion).toBe(false);
    },
  );

  it("goes by the role in the workspace this tab is on, not the default one", () => {
    expect(
      accessFor(ROLES.WORKSPACE_ADMIN, ROLES.WORKSPACE_VIEWER),
    ).toMatchObject({ canEdit: false, canRun: false, canUnlockVersion: false });
    expect(
      accessFor(ROLES.WORKSPACE_VIEWER, ROLES.WORKSPACE_ADMIN),
    ).toMatchObject({ canEdit: true, canRun: true, canUnlockVersion: true });
  });

  it.each([ROLES.OWNER, ROLES.ADMIN])(
    "lets the organization's %s do everything in a workspace that lists them as a viewer",
    (organizationRole) => {
      expect(
        accessFor(
          ROLES.WORKSPACE_VIEWER,
          ROLES.WORKSPACE_VIEWER,
          organizationRole,
        ),
      ).toEqual({
        canCreate: true,
        canEdit: true,
        canRun: true,
        canUnlockVersion: true,
      });
    },
  );

  it.each([ROLES.MEMBER, ROLES.VIEWER])(
    "goes by the workspace role for the organization's %s",
    (organizationRole) => {
      expect(
        accessFor(organizationRole, ROLES.WORKSPACE_VIEWER, organizationRole),
      ).toMatchObject({ canEdit: false, canRun: false });
      expect(
        accessFor(organizationRole, ROLES.WORKSPACE_ADMIN, organizationRole),
      ).toMatchObject({ canEdit: true, canUnlockVersion: true });
    },
  );

  it("gives an unknown role nothing", () => {
    expect(accessFor(undefined)).toEqual({
      canCreate: false,
      canEdit: false,
      canRun: false,
      canUnlockVersion: false,
    });
  });
});
