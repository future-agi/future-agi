import { renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mockAuth = { user: { organization_role: "Owner" } };
const mockWorkspace = {
  workspace: { id: "ws-1", name: "Core", user_ws_level: 8 },
};
const mockAuditConfig = { configured: false };

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mockAuth,
}));

vi.mock("src/api/workspaces/list", () => ({
  useWorkspaceFromList: () => mockWorkspace,
}));

vi.mock("src/api/develop/dataset-access", () => ({
  isAuditLogConfigured: () => mockAuditConfig.configured,
}));

import { useWorkspaceSettingsNav } from "../config-navigation";

describe("useWorkspaceSettingsNav — Audit Log gating", () => {
  beforeEach(() => {
    mockAuth.user = { organization_role: "Owner" };
    mockWorkspace.workspace = { id: "ws-1", name: "Core", user_ws_level: 8 };
    mockAuditConfig.configured = false;
  });

  it("hides the workspace Audit Log item when the audit log route is not configured", () => {
    const { result } = renderHook(() => useWorkspaceSettingsNav("ws-1"));
    const titles = result.current.data[0].items.map((item) => item.title);
    expect(titles).not.toContain("Audit Log");
  });

  it("shows the workspace Audit Log item for workspace admins when the audit log route is configured", () => {
    mockAuditConfig.configured = true;
    const { result } = renderHook(() => useWorkspaceSettingsNav("ws-1"));
    const titles = result.current.data[0].items.map((item) => item.title);
    expect(titles).toContain("Audit Log");
  });
});
