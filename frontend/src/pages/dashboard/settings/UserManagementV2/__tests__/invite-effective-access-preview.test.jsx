import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";

// The invite form shows the workspace role and a preview of the access it
// gives whenever the organization role is below Admin. These render that
// branch for an inviter who starts the invite at Viewer and for an Owner,
// who starts with no organization role chosen.
const auth = vi.hoisted(() => ({
  value: { user: { organization_role: "Member" }, orgLevel: null },
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => auth.value,
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isSuccess: true }),
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({
    data: [{ id: "ws-synthetic-1", name: "Synthetic Workspace" }],
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import AllActionForm from "../AllActionForm";

const PREVIEW = "invite-effective-access-preview";

const renderInvite = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AllActionForm
        openActionForm={{ action: "invite-workspace-user" }}
        onClose={vi.fn()}
        workspaceId="ws-synthetic-1"
      />
    </QueryClientProvider>,
  );

describe("invite effective access preview", () => {
  beforeEach(() => {
    auth.value = { user: { organization_role: "Member" }, orgLevel: null };
  });

  it("previews read-only access for an invite starting at Viewer", async () => {
    renderInvite();

    const preview = await screen.findByTestId(PREVIEW);
    expect(preview).toHaveTextContent("view only");
  });

  it("previews member access for an Owner's invite", async () => {
    auth.value = { user: { organization_role: "Owner" }, orgLevel: null };
    renderInvite();

    const preview = await screen.findByTestId(PREVIEW);
    expect(preview).toHaveTextContent("view and edit resources");
  });
});
