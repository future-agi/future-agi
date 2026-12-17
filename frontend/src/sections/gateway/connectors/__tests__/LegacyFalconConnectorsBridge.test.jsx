import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, Navigate, useLocation } from "react-router-dom";

const { mockGet, mockUseAuthContext } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockUseAuthContext: vi.fn(),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: mockUseAuthContext,
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: mockGet,
  },
  endpoints: {
    gateway: {
      connectorCatalog: "/agentcc/connectors/catalog/",
      orgConfig: { active: "/agentcc/org-config/active/" },
    },
    falconAI: {
      connectors: "/falcon-ai/mcp-connectors/",
      connector: (id) => `/falcon-ai/mcp-connectors/${id}/`,
      connectorTest: (id) => `/falcon-ai/mcp-connectors/${id}/test/`,
      connectorDiscover: (id) => `/falcon-ai/mcp-connectors/${id}/discover/`,
      connectorAuth: (id) => `/falcon-ai/mcp-connectors/${id}/authenticate/`,
    },
  },
}));

vi.mock("src/sections/gateway/connectors/IntegrationsSection", () => ({
  default: () => <div data-testid="gateway-integrations-section">Gateway Catalog</div>,
}));

vi.mock("src/sections/settings/falcon-ai-connectors/ConnectorSettingsPage", () => ({
  default: () => (
    <div data-testid="legacy-connector-settings-page">
      Legacy Connector Settings Manager
    </div>
  ),
}));

import GatewayIntegrations from "src/pages/dashboard/gateway/GatewayIntegrations";
const LEGACY_CONNECTOR_ALLOWED_ROLES = [
  "Owner",
  "Admin",
  "Member",
  "workspace_admin",
  "workspace_member",
];
import RoleProtection from "src/routes/components/role-protection";
import { paths } from "src/routes/paths";

function LegacyRedirect() {
  const { search, hash, state } = useLocation();
  return (
    <Navigate
      to={{ pathname: paths.dashboard.gateway.connectors, search, hash }}
      state={state}
      replace
    />
  );
}

function renderWithRouter(initialEntry) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route
            path="/dashboard/settings/connectors"
            element={
              <RoleProtection allowedRoles={LEGACY_CONNECTOR_ALLOWED_ROLES}>
                <LegacyRedirect />
              </RoleProtection>
            }
          />
          <Route
            path="/dashboard/settings/falcon-ai-connectors"
            element={
              <RoleProtection allowedRoles={LEGACY_CONNECTOR_ALLOWED_ROLES}>
                <LegacyRedirect />
              </RoleProtection>
            }
          />
          <Route
            path={paths.dashboard.gateway.connectors}
            element={<GatewayIntegrations />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function mockLegacyConnectorsPresent() {
  mockGet.mockImplementation((url) => {
    if (url === "/agentcc/connectors/catalog/") {
      return Promise.resolve({
        data: {
          results: [{ id: "slack", name: "Slack", connected: true }],
        },
      });
    }
    if (url === "/falcon-ai/mcp-connectors/") {
      return Promise.resolve({
        data: {
          results: [
            { id: "slack", name: "Slack", is_verified: true, is_active: true },
            {
              id: "legacy-jira-1",
              name: "Legacy Jira MCP",
              is_verified: true,
              is_active: true,
            },
          ],
        },
      });
    }
    if (url === "/agentcc/org-config/active/") {
      return Promise.resolve({ data: { result: { config: { mcp: { servers: {} } } } } });
    }
    return Promise.reject(new Error(`Unexpected GET ${url}`));
  });
}

describe("LegacyFalconConnectorsBridge on Gateway Connectors destination", () => {
  beforeEach(() => {
    mockGet.mockReset();
    mockUseAuthContext.mockReset();
    mockUseAuthContext.mockReturnValue({
      user: { organization_role: "Admin" },
      role: "workspace_admin",
    });
  });

  it("surfaces legacy-only /falcon-ai/mcp-connectors/ records for an authorized role after redirecting to /dashboard/gateway/connectors and opens the legacy manager", async () => {
    mockLegacyConnectorsPresent();

    renderWithRouter("/dashboard/settings/connectors");

    expect(
      await screen.findByTestId("gateway-integrations-section"),
    ).toBeInTheDocument();
    const bridge = await screen.findByTestId("legacy-falcon-connectors-bridge");
    expect(bridge).toBeInTheDocument();
    expect(bridge).toHaveTextContent("1 legacy Falcon connector found");
    expect(bridge).toHaveTextContent("Legacy Jira MCP");
    expect(bridge).not.toHaveTextContent("Slack");

    await userEvent.click(
      screen.getByRole("button", { name: /Manage legacy connectors/i }),
    );
    expect(
      await screen.findByTestId("legacy-connector-settings-page"),
    ).toBeInTheDocument();
  });

  it("renders no legacy notice for an authorized role when no legacy-only connectors exist", async () => {
    mockUseAuthContext.mockReturnValue({
      user: { organization_role: "Viewer" },
      role: "workspace_member",
    });

    mockGet.mockImplementation((url) => {
      if (url === "/agentcc/connectors/catalog/") {
        return Promise.resolve({
          data: {
            results: [{ id: "slack", name: "Slack", connected: true }],
          },
        });
      }
      if (url === "/falcon-ai/mcp-connectors/") {
        return Promise.resolve({
          data: {
            results: [
              { id: "slack", name: "Slack", is_verified: true, is_active: true },
            ],
          },
        });
      }
      if (url === "/agentcc/org-config/active/") {
        return Promise.resolve({ data: { result: { config: { mcp: { servers: {} } } } } });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    renderWithRouter("/dashboard/gateway/connectors");

    expect(
      await screen.findByTestId("gateway-integrations-section"),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(mockGet).toHaveBeenCalledWith("/falcon-ai/mcp-connectors/");
    });
    expect(
      screen.queryByTestId("legacy-falcon-connectors-bridge"),
    ).not.toBeInTheDocument();
  });

  it("hides LegacyFalconConnectorsBridge and does not invoke fetchConnectors for an org Viewer visiting /dashboard/gateway/connectors", async () => {
    mockUseAuthContext.mockReturnValue({
      user: { organization_role: "Viewer" },
      role: undefined,
    });
    mockLegacyConnectorsPresent();

    renderWithRouter("/dashboard/gateway/connectors");

    expect(
      await screen.findByTestId("gateway-integrations-section"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("legacy-falcon-connectors-bridge"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("legacy-connector-settings-page"),
    ).not.toBeInTheDocument();
    expect(mockGet).not.toHaveBeenCalled();
  });

  it("blocks a workspace_viewer on legacy redirect routes and hides the legacy bridge on /dashboard/gateway/connectors without calling fetchConnectors", async () => {
    mockUseAuthContext.mockReturnValue({
      user: { organization_role: "Viewer" },
      role: "workspace_viewer",
    });
    mockLegacyConnectorsPresent();

    const { unmount } = renderWithRouter("/dashboard/settings/connectors");

    expect(
      screen.queryByTestId("gateway-integrations-section"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("legacy-falcon-connectors-bridge"),
    ).not.toBeInTheDocument();
    expect(mockGet).not.toHaveBeenCalled();

    unmount();

    const { unmount: unmountAlias } = renderWithRouter(
      "/dashboard/settings/falcon-ai-connectors",
    );
    expect(
      screen.queryByTestId("gateway-integrations-section"),
    ).not.toBeInTheDocument();
    expect(mockGet).not.toHaveBeenCalled();
    unmountAlias();

    renderWithRouter("/dashboard/gateway/connectors");
    expect(
      await screen.findByTestId("gateway-integrations-section"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("legacy-falcon-connectors-bridge"),
    ).not.toBeInTheDocument();
    expect(mockGet).not.toHaveBeenCalled();
  });
});
