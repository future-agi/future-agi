import { renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useNavSettingsData } from "../config-navigation";

const state = vi.hoisted(() => ({
  organizationRole: "Owner",
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { organization_role: state.organizationRole, ws_enabled: false },
  }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: null,
    currentWorkspaceRole: null,
  }),
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false }),
}));

vi.mock("src/sections/omega/shell/useEarlyAccess", () => ({
  hasRequestable: () => false,
  useEarlyAccess: () => ({ data: undefined }),
}));

vi.mock("src/api/hostUpdates/host-update-status", () => ({
  useHostUpdateAccess: () => ({ allowed: false }),
}));

vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({ data: [] }),
  useWorkspaceFromList: vi.fn(),
}));

vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

describe("useNavSettingsData — Deployment health nav entry", () => {
  it("shows Deployment health under Organization for org Owner/Admin", () => {
    state.organizationRole = "Owner";
    const { result } = renderHook(() => useNavSettingsData());
    const orgSection = result.current.find(
      (section) => section.subheader === "Organization",
    );
    const item = orgSection?.items.find(
      (entry) => entry.title === "Deployment health",
    );
    expect(item).toBeDefined();
    expect(item.path).toBe("/dashboard/settings/deployment-health");
  });

  it("hides Deployment health for non-admin Members", () => {
    state.organizationRole = "Member";
    const { result } = renderHook(() => useNavSettingsData());
    const allItems = result.current.flatMap((section) => section.items || []);
    expect(allItems.some((entry) => entry.title === "Deployment health")).toBe(
      false,
    );
  });
});
