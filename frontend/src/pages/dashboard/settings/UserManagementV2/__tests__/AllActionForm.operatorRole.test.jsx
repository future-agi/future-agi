/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import AllActionForm from "../AllActionForm";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { organization_role: "Admin" },
    orgLevel: 8,
  }),
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isSuccess: true }),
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

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), patch: vi.fn(), delete: vi.fn(), get: vi.fn() },
  endpoints: {
    rbac: {},
    userManagement: {},
  },
}));

afterEach(cleanup);

describe("AllActionForm Operator role option", () => {
  it("exposes Operator in the org role dropdown and Workspace Operator in the workspace role dropdown", async () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <AllActionForm
          openActionForm={{ action: "invite-user" }}
          onClose={vi.fn()}
          userData={null}
          workspaceId="ws-1"
        />
      </QueryClientProvider>,
    );

    const orgInput = screen.getByLabelText(/Organization role/i);
    fireEvent.click(orgInput);
    const operatorOption = await screen.findByText("Operator");
    expect(operatorOption).toBeInTheDocument();
    fireEvent.click(operatorOption);

    const wsInput = screen.getByLabelText(/Workspace role/i);
    fireEvent.click(wsInput);
    expect(await screen.findByText("Workspace Operator")).toBeInTheDocument();
  });
});
