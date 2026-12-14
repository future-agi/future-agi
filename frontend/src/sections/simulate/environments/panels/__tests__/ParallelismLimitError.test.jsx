import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, fireEvent } from "@testing-library/react";

import { render } from "src/utils/test-utils";
import { paths } from "src/routes/paths";
import ParallelismLimitError from "../ParallelismLimitError";

const state = vi.hoisted(() => ({
  isCloud: true,
  user: { organization_role: "Owner" },
  workspaceRole: null,
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: state.isCloud }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: state.user }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: state.workspaceRole }),
}));

describe("ParallelismLimitError", () => {
  beforeEach(() => {
    state.isCloud = true;
    state.user = { organization_role: "Owner" };
    state.workspaceRole = null;
  });

  it("opens the billing page in a new tab without leaving the current page", () => {
    render(<ParallelismLimitError />);
    const link = screen.getByRole("link", { name: "Upgrade your plan" });
    expect(link).toHaveAttribute("target", "_blank");
    expect(link.getAttribute("rel")).toContain("noopener");
    expect(link).toHaveAttribute("href", paths.dashboard.settings.billing);
    const before = window.location.pathname;
    fireEvent.click(link);
    expect(window.location.pathname).toBe(before);
  });

  it("shows the link for an organization admin", () => {
    state.user = { organization_role: "Admin" };
    render(<ParallelismLimitError />);
    expect(
      screen.getByRole("link", { name: "Upgrade your plan" }),
    ).toBeTruthy();
  });

  it("shows the link for a workspace admin", () => {
    state.user = { organization_role: "Member" };
    state.workspaceRole = "workspace_admin";
    render(<ParallelismLimitError />);
    expect(
      screen.getByRole("link", { name: "Upgrade your plan" }),
    ).toBeTruthy();
  });

  it("hides the link for a member without billing access", () => {
    state.user = { organization_role: "Member" };
    state.workspaceRole = "workspace_member";
    render(<ParallelismLimitError />);
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByText(/on your current plan/)).toBeInTheDocument();
  });

  it("hides the link outside cloud mode", () => {
    state.isCloud = false;
    render(<ParallelismLimitError />);
    expect(screen.queryByRole("link")).toBeNull();
  });
});
