/* eslint-disable react/prop-types */
import React, { Suspense } from "react";
import { MemoryRouter, Outlet, useLocation, useRoutes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

const authState = vi.hoisted(() => ({
  user: {
    id: "u-owner",
    organization_role: "Owner",
    default_workspace_role: "workspace_admin",
    role: "Owner",
  },
  role: "workspace_admin",
}));

const workspaceState = vi.hoisted(() => ({
  currentWorkspaceId: "ws-1",
  currentWorkspaceName: "default",
  currentWorkspaceDisplayName: "Default Workspace",
  currentWorkspaceRole: "workspace_admin",
  wsLevel: 8,
}));

const configApiMocks = vi.hoisted(() => ({
  fetchWorkspaceConfigState: vi.fn(),
  fetchConfigPlans: vi.fn(),
  fetchConfigPlanDetail: vi.fn(),
  applyConfigPlan: vi.fn(),
  createPromotePlan: vi.fn(),
  createRollbackPlan: vi.fn(),
}));

vi.mock("src/auth/guard", () => ({
  AuthGuard: ({ children }) => <>{children}</>,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => authState,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspaceState,
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({
    data: [
      { id: "ws-1", name: "default", display_name: "Default Workspace" },
      { id: "ws-2", name: "production", display_name: "Production" },
    ],
  }),
}));
vi.mock("src/api/developer/clientLibraries", () => ({
  useClientLibraries: () => ({
    data: {
      notice: null,
      window_days: 30,
      clients: [],
      registry: [
        {
          id: "python-sdk",
          name: "Future AGI Python SDK",
          package: "futureagi",
          latest_version: "1.0.0",
          status: "current",
        },
      ],
    },
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }),
}));
vi.mock(
  "src/sections/settings/developer/settings-as-code/api",
  () => configApiMocks,
);
vi.mock("src/layouts/dashboard", () => ({
  default: ({ children }) => (
    <div data-testid="dashboard-layout">{children}</div>
  ),
}));
vi.mock("src/pages/dashboard/settings/SettingsLayout", () => ({
  default: () => (
    <div data-testid="settings-layout">
      <Outlet />
    </div>
  ),
}));
vi.mock("src/sections/gateway/components/GatewayGuard", () => ({
  default: () => <div data-testid="gateway-guard-blocked">GatewayGuard</div>,
}));
vi.mock("src/sections/gateway/context/GatewayContext", () => ({
  GatewayProvider: ({ children }) => <>{children}</>,
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  getPageViewEvent: () => null,
  trackEvent: vi.fn(),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/pages/dashboard/settings/AIProviders", () => ({
  default: () => (
    <div data-testid="settings-ai-providers-page">AI Providers Page</div>
  ),
}));
vi.mock("src/pages/dashboard/settings/Integrations", () => ({
  default: () => (
    <div data-testid="settings-integrations-page">Integrations Page</div>
  ),
}));

// NOTE: src/pages/dashboard/settings/Developer, DeveloperPage, ClientLibrariesSection,
// SettingsAsCodeSection, and RoleProtection are intentionally NOT mocked so this test
// exercises the real route -> RoleProtection -> Developer -> DeveloperPage ->
// ClientLibrariesSection + SettingsAsCodeSection chain.
import { dashboardRoutes } from "../dashboard";

const testTheme = createTheme({
  palette: {
    // @ts-ignore custom DS palette tokens used in components
    status: {
      success: { bg: "#e8f5e9", fg: "#1b5e20", solid: "#2e7d32" },
      warning: { bg: "#fff8e1", fg: "#b45309", solid: "#d97706" },
      danger: { bg: "#ffebee", fg: "#b91c1c", solid: "#dc2626" },
      info: { bg: "#e3f2fd", fg: "#1d4ed8", solid: "#2563eb" },
      neutral: { bg: "#f3f4f6", fg: "#4b5563", solid: "#6b7280" },
    },
  },
});

function RouteHarness({ routes }) {
  const element = useRoutes(routes);
  const loc = useLocation();
  return (
    <>
      <div data-testid="current-pathname">{loc.pathname}</div>
      <Suspense fallback={<div>loading</div>}>{element}</Suspense>
    </>
  );
}

function renderAt(path) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const routes = dashboardRoutes(authState.user, authState.role, {
    isCloud: false,
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <HelmetProvider>
        <ThemeProvider theme={testTheme}>
          <MemoryRouter initialEntries={[path]}>
            <RouteHarness routes={routes} />
          </MemoryRouter>
        </ThemeProvider>
      </HelmetProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  authState.user = {
    id: "u-owner",
    organization_role: "Owner",
    default_workspace_role: "workspace_admin",
    role: "Owner",
  };
  authState.role = "workspace_admin";
  configApiMocks.fetchWorkspaceConfigState.mockResolvedValue({
    workspace_id: "ws-1",
    workspace_name: "default",
    items: [],
    summary: { total: 0, by_kind: {} },
  });
  configApiMocks.fetchConfigPlans.mockResolvedValue([]);
});

describe("OME-1665: Settings routes render directly without GatewayGuard and mount real Developer settings-as-code", () => {
  it.each([
    ["/dashboard/settings/ai-providers", "settings-ai-providers-page"],
    ["/dashboard/settings/integrations", "settings-integrations-page"],
  ])(
    "renders %s directly under RoleProtection without redirecting into GatewayGuard",
    async (path, expectedTestId) => {
      renderAt(path);

      expect(await screen.findByTestId(expectedTestId)).toBeInTheDocument();
      expect(screen.getByTestId("current-pathname")).toHaveTextContent(path);
      expect(
        screen.queryByTestId("gateway-guard-blocked"),
      ).not.toBeInTheDocument();
    },
  );

  it("renders the real Developer -> DeveloperPage -> ClientLibrariesSection + SettingsAsCodeSection chain at /dashboard/settings/developer", async () => {
    renderAt("/dashboard/settings/developer");

    // The real Developer page is a lazy route; loading it can take well over
    // the default 1 s when the suite runs in parallel.
    expect(
      await screen.findByRole(
        "heading",
        { name: "Developer" },
        { timeout: 10000 },
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId("current-pathname")).toHaveTextContent(
      "/dashboard/settings/developer",
    );
    expect(
      screen.queryByTestId("gateway-guard-blocked"),
    ).not.toBeInTheDocument();

    // Real ClientLibrariesSection renders
    expect(await screen.findByText(/Client libraries/i)).toBeInTheDocument();
    // Real SettingsAsCodeSection renders (heading + Promote/CLI workflow)
    expect(await screen.findByText(/Settings as code/i)).toBeInTheDocument();
    expect(
      await screen.findByRole("button", { name: /Promote from/i }),
    ).toBeInTheDocument();
  });

  it("enforces real RoleProtection on settings routes (denies unauthorized role)", async () => {
    authState.user = {
      id: "u-viewer",
      organization_role: "Viewer",
      default_workspace_role: "workspace_viewer",
      role: "Viewer",
    };
    authState.role = "workspace_viewer";

    renderAt("/dashboard/settings/ai-providers");

    expect(
      screen.queryByTestId("settings-ai-providers-page"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("gateway-guard-blocked"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("current-pathname")).toHaveTextContent(
      "/dashboard/settings/ai-providers",
    );
  });
});
