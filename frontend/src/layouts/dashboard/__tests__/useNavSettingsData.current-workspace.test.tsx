import { cleanup, render, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useNavSettingsData } from "../config-navigation";

const state = vi.hoisted(() => ({
  currentWorkspaceId: "ws-1",
  workspaces: [
    { id: "ws-1", display_name: "Default Workspace", name: "default" },
    { id: "ws-2", display_name: "QA Staging", name: "qa-staging" },
  ],
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { organization_role: "Owner", ws_enabled: true },
  }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: state.currentWorkspaceId,
    currentWorkspaceRole: "workspace_admin",
  }),
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: true }),
}));


vi.mock("src/sections/omega/shell/useEarlyAccess", () => ({
  hasRequestable: () => false,
  useEarlyAccess: () => ({ data: undefined }),
}));

vi.mock("src/api/hostUpdates/host-update-status", () => ({
  useHostUpdateAccess: () => ({ allowed: false }),
}));

vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({ data: state.workspaces }),
  useWorkspaceFromList: vi.fn(),
}));

vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

beforeEach(() => {
  state.currentWorkspaceId = "ws-1";
});

afterEach(cleanup);

describe("useNavSettingsData — active workspace indicator", () => {
  it("marks only the active workspace with a Current badge in Your Workspaces", () => {
    const { result, rerender } = renderHook(() => useNavSettingsData());
    const workspacesSection = result.current.find(
      (section) => section.subheader === "Your Workspaces",
    );
    expect(workspacesSection?.items).toHaveLength(2);

    const [first, second] = workspacesSection.items;
    expect(first.title).toBe("Default Workspace");
    expect(first.info).toBeDefined();
    const firstBadge = render(first.info);
    expect(screen.getByText("Current")).toBeVisible();
    expect(second.info).toBeUndefined();

    firstBadge.unmount();
    state.currentWorkspaceId = "ws-2";
    rerender();
    const updated = result.current.find(
      (section) => section.subheader === "Your Workspaces",
    );
    expect(updated.items[0].info).toBeUndefined();
    expect(updated.items[1].info).toBeDefined();
    render(updated.items[1].info);
    expect(screen.getByText("Current")).toBeVisible();
  });

  it("omits the badge when no active workspace id is available", () => {
    state.currentWorkspaceId = null;
    const { result } = renderHook(() => useNavSettingsData());
    const workspacesSection = result.current.find(
      (section) => section.subheader === "Your Workspaces",
    );
    expect(
      workspacesSection.items.every((item) => item.info === undefined),
    ).toBe(true);
  });
});
