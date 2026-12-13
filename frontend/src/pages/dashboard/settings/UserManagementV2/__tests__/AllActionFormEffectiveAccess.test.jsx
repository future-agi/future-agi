import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import AllActionForm from "../AllActionForm";
import { LEVELS } from "../constant";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    role: "Owner",
    user: { id: "u-1", org_level: LEVELS.OWNER },
  }),
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false }),
}));

vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({
    data: [{ id: "ws-1", name: "Default Workspace" }],
  }),
}));

vi.mock("../UserManagementStore", () => ({
  useUserManagementStore: () => ({
    usersList: [],
    openActionForm: { action: "invite-user" },
    setOpenActionForm: vi.fn(),
  }),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), patch: vi.fn(), delete: vi.fn(), get: vi.fn() },
  endpoints: {
    rbac: {},
    userManagement: {},
  },
}));

describe("OME-2066 AllActionForm invite effective-access preview", () => {
  it("renders without ReferenceError and shows effective-access preview for non-admin org role", () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <AllActionForm
          openActionForm={{ action: "invite-user" }}
          setOpenActionForm={vi.fn()}
          userData={null}
          workspaceId={null}
        />
      </QueryClientProvider>,
    );

    expect(
      screen.getByTestId("invite-effective-access-preview"),
    ).toBeInTheDocument();
    expect(screen.getByText(/Effective access preview/i)).toBeInTheDocument();
  });
});
