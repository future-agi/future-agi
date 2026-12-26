/* eslint-disable react/prop-types */
// An Operator's settings pages, through the real route table and role guards.
// The server gives an Operator what it gives a Viewer: their own Profile, with
// the only page that sets up a second factor, Developer and usage, and none of
// the pages that need Member, Admin or Owner.
import React, { Suspense } from "react";
import { MemoryRouter, Outlet, useRoutes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

// user-info for an organization Operator with the default workspace role
// (futureagi/accounts/views/user.py get_user_info).
const operator = vi.hoisted(() => ({
  id: "3f0c1f0e-0000-4000-8000-000000000001",
  organization_role: "Operator",
  ws_enabled: true,
  default_workspace_id: "3f0c1f0e-0000-4000-8000-0000000000a1",
  default_workspace_role: "workspace_operator",
  org_level: 2,
  ws_level: 2,
  effective_level: 2,
}));
const auth = vi.hoisted(() => ({ user: null, role: null }));
// A row of the workspace list (futureagi/accounts/views/workspace_management.py).
const workspace = vi.hoisted(() => ({
  id: "3f0c1f0e-0000-4000-8000-0000000000a1",
  name: "default",
  display_name: "Default Workspace",
  user_ws_level: 2,
  user_ws_role: "Workspace Operator",
}));

vi.mock("src/auth/guard", () => ({
  AuthGuard: ({ children }) => <>{children}</>,
}));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => auth }));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: workspace.id,
    currentWorkspaceRole: "workspace_operator",
    wsLevel: 2,
  }),
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({ data: [workspace] }),
  useWorkspaceFromList: () => ({
    workspace,
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }),
}));
vi.mock("src/layouts/dashboard", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("src/pages/dashboard/settings/SettingsLayout", () => ({
  default: () => <Outlet />,
}));
vi.mock("src/sections/gateway/components/GatewayGuard", () => ({
  default: () => null,
}));
vi.mock("src/sections/gateway/context/GatewayContext", () => ({
  GatewayProvider: ({ children }) => <>{children}</>,
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  getPageViewEvent: () => null,
  trackEvent: vi.fn(),
}));
vi.mock("src/pages/dashboard/settings/ProfileSettings", () => ({
  default: () => <p>Profile page</p>,
}));
vi.mock("src/pages/dashboard/settings/Developer", () => ({
  default: () => <p>Developer page</p>,
}));
vi.mock("src/pages/dashboard/settings/UsageSummary/UsageSummary", () => ({
  default: () => <p>Usage page</p>,
}));
vi.mock(
  "src/pages/dashboard/settings/WorkspaceSettings/WorkspaceGeneral",
  () => ({ default: () => <p>Workspace page</p> }),
);

import { dashboardRoutes } from "../dashboard";

function RouteHarness({ routes }) {
  return <Suspense fallback={null}>{useRoutes(routes)}</Suspense>;
}

function renderAt(path) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const routes = dashboardRoutes(auth.user, "workspace_operator", {
    isCloud: true,
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <HelmetProvider>
        <ThemeProvider theme={createTheme()}>
          <MemoryRouter initialEntries={[path]}>
            <RouteHarness routes={routes} />
          </MemoryRouter>
        </ThemeProvider>
      </HelmetProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  auth.user = { ...operator };
  // The auth provider's role: the workspace role, else the organization role.
  auth.role = operator.default_workspace_role;
});

describe("settings routes for an Operator", () => {
  it.each([
    ["/dashboard/settings/profile-settings", "Profile page"],
    ["/dashboard/settings/developer", "Developer page"],
    ["/dashboard/settings/usage-summary", "Usage page"],
    [`/dashboard/settings/workspace/${workspace.id}/general`, "Workspace page"],
  ])("opens %s", async (path, page) => {
    renderAt(path);
    expect(await screen.findByText(page)).toBeInTheDocument();
    expect(screen.queryByTestId("settings-no-access")).toBeNull();
  });

  it("opens Profile for an Operator with no workspace", async () => {
    auth.user = {
      ...operator,
      default_workspace_id: null,
      default_workspace_role: null,
      ws_level: null,
      effective_level: 2,
    };
    auth.role = "Operator";
    renderAt("/dashboard/settings/profile-settings");
    expect(await screen.findByText("Profile page")).toBeInTheDocument();
  });

  it.each([
    "/dashboard/settings/user-management",
    "/dashboard/settings/ai-providers",
    "/dashboard/settings/integrations",
    "/dashboard/settings/org-settings",
    "/dashboard/settings/mcp-server",
  ])("still refuses %s and names the role", async (path) => {
    renderAt(path);
    expect(await screen.findByTestId("settings-no-access")).toHaveTextContent(
      "You are Operator in this organization and Operator in this workspace.",
    );
  });

  it("names Operator on a workspace page the role may not open", async () => {
    renderAt(`/dashboard/settings/workspace/${workspace.id}/members`);
    expect(await screen.findByTestId("settings-no-access")).toHaveTextContent(
      "This page needs the workspace role Admin. You are Operator in this workspace.",
    );
  });
});
