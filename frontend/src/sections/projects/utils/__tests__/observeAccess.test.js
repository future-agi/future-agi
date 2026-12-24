import { describe, expect, it } from "vitest";

import { isObserveViewer } from "../observeAccess";

describe("isObserveViewer", () => {
  it("returns false when organization and workspace roles have not loaded", () => {
    expect(isObserveViewer({ organization: {}, workspace: {} })).toBe(false);
    expect(
      isObserveViewer({
        organization: { orgLevel: null },
        workspace: { wsLevel: null, currentWorkspaceRole: null },
      }),
    ).toBe(false);
  });

  it("returns true for workspace viewers across role label variants", () => {
    for (const role of ["workspace_viewer", "Workspace Viewer", "Viewer"]) {
      expect(
        isObserveViewer({
          organization: { orgLevel: 3 },
          workspace: { wsLevel: 3, currentWorkspaceRole: role },
        }),
      ).toBe(true);
    }
  });

  it("returns true when only numeric viewer levels are present", () => {
    expect(
      isObserveViewer({
        organization: { orgLevel: 1 },
        workspace: { wsLevel: 1, currentWorkspaceRole: null },
      }),
    ).toBe(true);
  });

  it("returns false for workspace members and workspace admins", () => {
    expect(
      isObserveViewer({
        organization: { orgLevel: 3 },
        workspace: { wsLevel: 3, currentWorkspaceRole: "workspace_member" },
      }),
    ).toBe(false);
    expect(
      isObserveViewer({
        organization: { orgLevel: 3 },
        workspace: { wsLevel: 8, currentWorkspaceRole: "workspace_admin" },
      }),
    ).toBe(false);
  });

  it("returns false for organization admins and owners even in a viewer workspace", () => {
    expect(
      isObserveViewer({
        organization: { orgLevel: 8 },
        workspace: { wsLevel: 1, currentWorkspaceRole: "workspace_viewer" },
      }),
    ).toBe(false);
    expect(
      isObserveViewer({
        organization: { orgLevel: 10 },
        workspace: { wsLevel: 1, currentWorkspaceRole: "workspace_viewer" },
      }),
    ).toBe(false);
  });
});
