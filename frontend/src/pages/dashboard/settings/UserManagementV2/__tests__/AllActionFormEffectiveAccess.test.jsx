import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";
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

describe("AllActionForm invite effective-access preview", () => {
  it("renders without ReferenceError and shows effective-access preview and elevation warning when workspace role exceeds org role", async () => {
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
    expect(
      screen.queryByTestId("invite-role-elevation-warning"),
    ).not.toBeInTheDocument();

    const wsInput = screen.getByLabelText(/Workspace role/i);
    fireEvent.click(wsInput);
    const wsAdminOption = await screen.findByText("Workspace Admin");
    fireEvent.click(wsAdminOption);

    expect(
      await screen.findByTestId("invite-role-elevation-warning"),
    ).toHaveTextContent(/grants Workspace Admin permissions/i);
  });
});
