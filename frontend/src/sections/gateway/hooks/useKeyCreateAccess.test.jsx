import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { useKeyCreateAccess } from "./useKeyCreateAccess";

const state = vi.hoisted(() => ({ organization: {}, workspace: {} }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => state.organization,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => state.workspace,
}));

const ALLOWED = { canCreate: true, denied: false, isLoading: false };
const DENIED = { canCreate: false, denied: true, isLoading: false };
const PENDING = { canCreate: false, denied: false, isLoading: true };
const UNAVAILABLE = { canCreate: false, denied: false, isLoading: false };

const readAccess = () => {
  const { result } = renderHook(() => useKeyCreateAccess());
  return result.current;
};

// Organization levels: Viewer 1, Operator 2, Member 3, Admin 8, Owner 15.
describe("useKeyCreateAccess", () => {
  beforeEach(() => {
    state.organization = {
      orgLevel: 3,
      currentOrganizationId: "org-a",
      isReady: true,
    };
    state.workspace = {
      currentWorkspaceRole: "workspace_member",
      isReady: true,
    };
  });

  it.each(["Owner", "Admin", "Member", "workspace_admin", "workspace_member"])(
    "allows an organization Member with the workspace role %s",
    (role) => {
      state.workspace.currentWorkspaceRole = role;
      expect(readAccess()).toEqual(ALLOWED);
    },
  );

  it.each([
    "workspace_viewer",
    "workspace_operator",
    "Viewer",
    "Operator",
    "Workspace Admin",
    "WORKSPACE_MEMBER",
    "member",
    "billing_admin",
    "Unknown",
  ])("denies an organization Member with the workspace role %s", (role) => {
    state.workspace.currentWorkspaceRole = role;
    expect(readAccess()).toEqual(DENIED);
  });

  it.each([
    [1, "workspace_admin", DENIED],
    [2, "workspace_member", DENIED],
    ["2", "workspace_member", DENIED],
    ["3", "workspace_member", ALLOWED],
    ["3", "workspace_viewer", DENIED],
    [8, "workspace_viewer", ALLOWED],
    [8, null, ALLOWED],
    [15, "Owner", ALLOWED],
  ])("reads the organization level %s with %s", (orgLevel, role, expected) => {
    state.organization.orgLevel = orgLevel;
    state.workspace.currentWorkspaceRole = role;
    expect(readAccess()).toEqual(expected);
  });

  it("waits for the organization", () => {
    state.organization.isReady = false;
    expect(readAccess()).toEqual(PENDING);
  });

  it.each([null, undefined, "", "not-a-level"])(
    "waits for the level of an organization that is ready with %s",
    (orgLevel) => {
      state.organization.orgLevel = orgLevel;
      expect(readAccess()).toEqual(PENDING);
    },
  );

  it("is unavailable without an organization", () => {
    state.organization.currentOrganizationId = null;
    state.organization.orgLevel = null;
    expect(readAccess()).toEqual(UNAVAILABLE);
  });

  it.each([null, undefined, ""])(
    "is unavailable to a Member with the confirmed workspace role %s",
    (role) => {
      state.workspace.currentWorkspaceRole = role;
      expect(readAccess()).toEqual(UNAVAILABLE);
    },
  );

  it.each([
    [1, "workspace_viewer", DENIED],
    [3, null, PENDING],
    [3, "workspace_viewer", PENDING],
    [3, "workspace_member", PENDING],
    [3, "Viewer", PENDING],
    [8, null, ALLOWED],
    [15, "workspace_viewer", ALLOWED],
  ])(
    "while the workspace loads, reads level %s with %s",
    (orgLevel, role, expected) => {
      state.organization.orgLevel = orgLevel;
      state.workspace = { currentWorkspaceRole: role, isReady: false };
      expect(readAccess()).toEqual(expected);
    },
  );
});
