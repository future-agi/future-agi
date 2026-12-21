import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import NoWorkspaceAccessBanner from "../NoWorkspaceAccessBanner";
import { NO_WORKSPACE_ACCESS_EVENT } from "src/utils/axios";

const state = vi.hoisted(() => ({
  logout: vi.fn(),
  workspace: { id: null },
  currentWorkspaceId: null,
  currentOrganizationId: "org-1",
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ logout: state.logout }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    workspace: state.workspace,
    currentWorkspaceId: state.currentWorkspaceId,
  }),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: state.currentOrganizationId,
  }),
}));

describe("NoWorkspaceAccessBanner", () => {
  beforeEach(() => {
    state.logout.mockClear();
    state.workspace = { id: null };
    state.currentWorkspaceId = null;
    state.currentOrganizationId = "org-1";
  });

  it("opens on no-workspace-access event with backend message and clears when a workspace is assigned", () => {
    const { rerender } = render(<NoWorkspaceAccessBanner />);

    expect(
      screen.queryByText("Workspace access required"),
    ).not.toBeInTheDocument();

    act(() => {
      window.dispatchEvent(
        new CustomEvent(NO_WORKSPACE_ACCESS_EVENT, {
          detail: {
            code: "no_workspace_access",
            detail: "Ask an admin to add you to a workspace.",
          },
        }),
      );
    });

    expect(screen.getByText("Workspace access required")).toBeInTheDocument();
    expect(
      screen.getByText("Ask an admin to add you to a workspace."),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Log out" }));
    expect(state.logout).toHaveBeenCalledTimes(1);

    state.workspace = { id: "ws-assigned-1" };
    state.currentWorkspaceId = "ws-assigned-1";
    rerender(<NoWorkspaceAccessBanner />);

    expect(
      screen.queryByText("Workspace access required"),
    ).not.toBeInTheDocument();
  });
});
