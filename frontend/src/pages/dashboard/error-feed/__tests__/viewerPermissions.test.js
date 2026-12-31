import { describe, expect, it } from "vitest";
import { canTriageErrorFeed } from "src/utils/errorFeedPermissions";

describe("canTriageErrorFeed", () => {
  it("denies org Viewer role", () => {
    expect(
      canTriageErrorFeed({
        organization: { currentOrganizationRole: "Viewer", orgLevel: 1 },
        workspace: { currentWorkspaceRole: null, wsLevel: null },
      }),
    ).toBe(false);
  });

  it("denies workspace_viewer role even when org role is Member", () => {
    expect(
      canTriageErrorFeed({
        organization: { currentOrganizationRole: "Member", orgLevel: 3 },
        workspace: { currentWorkspaceRole: "workspace_viewer", wsLevel: 1 },
      }),
    ).toBe(false);
  });

  it("denies an org Member who is workspace_viewer even though user-info reports the effective wsLevel 3", () => {
    // user-info ws_level is max(org level, workspace level), so a Member (3)
    // with a viewer membership (1) arrives as wsLevel 3.
    expect(
      canTriageErrorFeed({
        organization: { currentOrganizationRole: "Member", orgLevel: 3 },
        workspace: { currentWorkspaceRole: "workspace_viewer", wsLevel: 3 },
      }),
    ).toBe(false);

    expect(
      canTriageErrorFeed({
        organization: { currentOrganizationRole: null, orgLevel: null },
        workspace: { currentWorkspaceRole: null, wsLevel: null },
        auth: {
          wsLevel: 3,
          user: {
            organization_role: "Member",
            default_workspace_role: "workspace_viewer",
            ws_level: 3,
          },
        },
      }),
    ).toBe(false);
  });

  it("denies an Operator, and a Member who is only an Operator in the workspace", () => {
    expect(
      canTriageErrorFeed({
        organization: { currentOrganizationRole: "Operator", orgLevel: 2 },
        workspace: { currentWorkspaceRole: null, wsLevel: null },
      }),
    ).toBe(false);

    // user-info ws_level is max(org level, workspace level): 3 here, although
    // the workspace role lets this person write nothing.
    for (const role of ["workspace_operator", "Workspace Operator"]) {
      expect(
        canTriageErrorFeed({
          organization: { currentOrganizationRole: "Member", orgLevel: 3 },
          workspace: { currentWorkspaceRole: role, wsLevel: 3 },
        }),
      ).toBe(false);
    }
  });

  it("denies when wsLevel is 1 without role string", () => {
    expect(
      canTriageErrorFeed({
        organization: { currentOrganizationRole: "Member", orgLevel: 3 },
        workspace: { currentWorkspaceRole: null, wsLevel: 1 },
      }),
    ).toBe(false);
  });

  it("allows org Owner and Admin even if workspace role says workspace_viewer", () => {
    for (const role of ["Owner", "Admin"]) {
      expect(
        canTriageErrorFeed({
          organization: { currentOrganizationRole: role, orgLevel: 8 },
          workspace: { currentWorkspaceRole: "workspace_viewer", wsLevel: 1 },
        }),
      ).toBe(true);
    }
  });

  it("allows workspace_member and workspace_admin", () => {
    expect(
      canTriageErrorFeed({
        organization: { currentOrganizationRole: "Member", orgLevel: 3 },
        workspace: { currentWorkspaceRole: "workspace_member", wsLevel: 3 },
      }),
    ).toBe(true);

    expect(
      canTriageErrorFeed({
        organization: { currentOrganizationRole: "Member", orgLevel: 3 },
        workspace: { currentWorkspaceRole: "workspace_admin", wsLevel: 8 },
      }),
    ).toBe(true);
  });

  it("uses auth user role fallback before workspace context hydrates", () => {
    expect(
      canTriageErrorFeed({
        organization: { currentOrganizationRole: null, orgLevel: null },
        workspace: { currentWorkspaceRole: null, wsLevel: null },
        auth: {
          user: {
            organization_role: "Member",
            default_workspace_role: "workspace_viewer",
          },
        },
      }),
    ).toBe(false);

    expect(
      canTriageErrorFeed({
        organization: { currentOrganizationRole: null, orgLevel: null },
        workspace: { currentWorkspaceRole: null, wsLevel: null },
        auth: {
          user: {
            organization_role: "Member",
            default_workspace_role: "workspace_member",
          },
        },
      }),
    ).toBe(true);
  });

  it("defaults to true when no role metadata is present (unmocked unit renders)", () => {
    expect(canTriageErrorFeed()).toBe(true);
  });
});
