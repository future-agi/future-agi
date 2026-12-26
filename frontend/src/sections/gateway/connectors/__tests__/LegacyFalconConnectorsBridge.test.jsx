import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  MemoryRouter,
  Route,
  Routes,
  Navigate,
  useLocation,
} from "react-router-dom";

const { mockGet, mockUseAuthContext, mockUseFeatureAllowed } = vi.hoisted(
  () => ({
    mockGet: vi.fn(),
    mockUseAuthContext: vi.fn(),
    mockUseFeatureAllowed: vi.fn(),
  }),
);

vi.mock("src/auth/hooks", () => ({
  useAuthContext: mockUseAuthContext,
}));

vi.mock("src/hooks/useCapabilities", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useFeatureAllowed: mockUseFeatureAllowed,
  };
});

vi.mock("src/utils/axios", () => ({
  default: {
    get: mockGet,
  },
  endpoints: {
    gateway: {
      connectorCatalog: "/agentcc/connectors/catalog/",
      orgConfig: { active: "/agentcc/org-config/active/" },
      mcpStatus: (id) => `/agentcc/gateways/${id}/mcp-status/`,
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
  default: () => (
    <div data-testid="gateway-integrations-section">Gateway Catalog</div>
  ),
}));

vi.mock(
  "src/sections/settings/falcon-ai-connectors/ConnectorSettingsPage",
  () => ({
    default: () => (
      <div data-testid="legacy-connector-settings-page">
        Legacy Connector Settings Manager
      </div>
    ),
  }),
);

import { CAPABILITY } from "src/hooks/useCapabilities";
import GatewayIntegrations from "src/pages/dashboard/gateway/GatewayIntegrations";
import RoleProtection from "src/routes/components/role-protection";
import { paths } from "src/routes/paths";

const LEGACY_CONNECTOR_ALLOWED_ROLES = [
  "Owner",
  "Admin",
  "Member",
  "workspace_admin",
  "workspace_member",
];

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
      return Promise.resolve({
        data: { result: { config: { mcp: { servers: {} } } } },
      });
    }
    return Promise.reject(new Error(`Unexpected GET ${url}`));
  });
}

const MCP_STATUS = "/agentcc/gateways/default/mcp-status/";
const MCP_OFF = {
  enabled: false,
  reason: "gateway_mcp_disabled",
  deployment_profile: "self-hosted",
};

function mockNoConnectors(mcpStatus) {
  mockGet.mockImplementation((url) => {
    if (url === MCP_STATUS) {
      return Promise.resolve({ data: { result: mcpStatus } });
    }
    if (url === "/falcon-ai/mcp-connectors/") {
      return Promise.resolve({ data: { results: [] } });
    }
    // The catalog and the MCP config are refused while MCP is off.
    return Promise.reject(new Error(`Unavailable ${url}`));
  });
}

const statusReads = () =>
  mockGet.mock.calls.filter(([url]) => url === MCP_STATUS);

describe("LegacyFalconConnectorsBridge on Gateway Connectors destination", () => {
  beforeEach(() => {
    mockGet.mockReset();
    mockUseAuthContext.mockReset();
    mockUseFeatureAllowed.mockReset();
    mockUseAuthContext.mockReturnValue({
      user: { organization_role: "Admin" },
      role: "workspace_admin",
    });
    mockUseFeatureAllowed.mockReturnValue({
      allowed: true,
      isLoading: false,
      isError: false,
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
              {
                id: "slack",
                name: "Slack",
                is_verified: true,
                is_active: true,
              },
            ],
          },
        });
      }
      if (url === "/agentcc/org-config/active/") {
        return Promise.resolve({
          data: { result: { config: { mcp: { servers: {} } } } },
        });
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

  it("lets an admin add the first Chat connector while the gateway runs with MCP off", async () => {
    mockNoConnectors(MCP_OFF);

    renderWithRouter("/dashboard/settings/connectors");

    await userEvent.click(
      await screen.findByRole("button", { name: "Add a Chat connector" }),
    );
    expect(
      await screen.findByTestId("legacy-connector-settings-page"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("legacy-falcon-connectors-bridge"),
    ).not.toHaveTextContent("legacy Falcon");
  });

  it.each([
    ["MCP is on", { enabled: true }],
    [
      "the gateway could not be read",
      {
        enabled: false,
        reason: "gateway_unreachable",
        gateway_mcp_enabled: false,
        deployment_profile: "hosted",
      },
    ],
  ])("offers no first connector here when %s", async (_state, mcpStatus) => {
    mockNoConnectors(mcpStatus);

    renderWithRouter("/dashboard/gateway/connectors");

    await waitFor(() => expect(statusReads()).toHaveLength(1));
    expect(
      screen.queryByTestId("legacy-falcon-connectors-bridge"),
    ).not.toBeInTheDocument();
  });

  // The refusal of every /falcon-ai/ address without a licence for Chat
  // (ee/usage/middleware/ee.py), as src/utils/axios rejects with it.
  it("offers no first connector when the server refuses Chat's own list", async () => {
    mockGet.mockImplementation((url) => {
      if (url === MCP_STATUS) {
        return Promise.resolve({ data: { result: MCP_OFF } });
      }
      if (url === "/falcon-ai/mcp-connectors/") {
        return Promise.reject({
          status: false,
          type: "entitlement_error",
          code: "ENTITLEMENT_DENIED",
          detail: "This feature requires an EE license key",
          message: "This feature requires an EE license key",
          result: "This feature requires an EE license key",
          details: { feature: ["falcon_ai"] },
          upgrade_required: true,
          statusCode: 402,
        });
      }
      if (url === "/agentcc/connectors/catalog/") {
        return Promise.resolve({ data: { count: 0, results: [] } });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderWithRouter("/dashboard/gateway/connectors");

    await waitFor(() => {
      expect(mockGet).toHaveBeenCalledWith("/agentcc/org-config/active/");
    });
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(
      screen.queryByRole("button", { name: "Add a Chat connector" }),
    ).not.toBeInTheDocument();
    expect(statusReads()).toHaveLength(0);
  });

  it("does not offer a first connector to a member, who may not add one", async () => {
    mockUseAuthContext.mockReturnValue({
      user: { organization_role: "Member" },
      role: "workspace_admin",
    });
    mockNoConnectors(MCP_OFF);

    renderWithRouter("/dashboard/gateway/connectors");

    await waitFor(() => {
      expect(mockGet).toHaveBeenCalledWith("/falcon-ai/mcp-connectors/");
    });
    expect(
      screen.queryByTestId("legacy-falcon-connectors-bridge"),
    ).not.toBeInTheDocument();
    expect(statusReads()).toHaveLength(0);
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

  it("renders null and makes zero fetchConnectors calls for an unlicensed Owner without falcon_ai capability", async () => {
    mockUseAuthContext.mockReturnValue({
      user: { organization_role: "Owner" },
      role: undefined,
    });
    mockUseFeatureAllowed.mockReturnValue({
      allowed: false,
      isLoading: false,
      isError: false,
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
    expect(mockUseFeatureAllowed).toHaveBeenCalledWith(CAPABILITY.FALCON_AI, {
      enabled: true,
    });
  });

  it("renders null and makes zero fetchConnectors calls while falcon_ai capability is loading", async () => {
    mockUseAuthContext.mockReturnValue({
      user: { organization_role: "Owner" },
      role: undefined,
    });
    mockLegacyConnectorsPresent();

    for (const allowed of [false, true]) {
      mockGet.mockClear();
      mockUseFeatureAllowed.mockReturnValue({
        allowed,
        isLoading: true,
        isError: false,
      });

      const { unmount } = renderWithRouter("/dashboard/gateway/connectors");

      expect(
        await screen.findByTestId("gateway-integrations-section"),
      ).toBeInTheDocument();
      expect(
        screen.queryByTestId("legacy-falcon-connectors-bridge"),
      ).not.toBeInTheDocument();
      expect(mockGet).not.toHaveBeenCalled();

      unmount();
    }
  });

  it("renders null and makes zero fetchConnectors calls when falcon_ai capability check errors", async () => {
    mockUseAuthContext.mockReturnValue({
      user: { organization_role: "Owner" },
      role: undefined,
    });
    mockLegacyConnectorsPresent();

    for (const allowed of [false, true]) {
      mockGet.mockClear();
      mockUseFeatureAllowed.mockReturnValue({
        allowed,
        isLoading: false,
        isError: true,
      });

      const { unmount } = renderWithRouter("/dashboard/gateway/connectors");

      expect(
        await screen.findByTestId("gateway-integrations-section"),
      ).toBeInTheDocument();
      expect(
        screen.queryByTestId("legacy-falcon-connectors-bridge"),
      ).not.toBeInTheDocument();
      expect(mockGet).not.toHaveBeenCalled();

      unmount();
    }
  });

  it("renders and expands the legacy bridge for all authorized roles when falcon_ai is licensed", async () => {
    const authorizedAuthStates = [
      { user: { organization_role: "Owner" }, role: undefined },
      { user: { organization_role: "Admin" }, role: undefined },
      { user: { organization_role: "Member" }, role: undefined },
      { user: { organization_role: "Viewer" }, role: "workspace_admin" },
      { user: { organization_role: "Viewer" }, role: "workspace_member" },
    ];

    for (const authState of authorizedAuthStates) {
      mockGet.mockClear();
      mockUseAuthContext.mockReturnValue(authState);
      mockUseFeatureAllowed.mockReturnValue({
        allowed: true,
        isLoading: false,
        isError: false,
      });
      mockLegacyConnectorsPresent();

      const { unmount } = renderWithRouter("/dashboard/gateway/connectors");

      expect(
        await screen.findByTestId("gateway-integrations-section"),
      ).toBeInTheDocument();
      expect(
        await screen.findByTestId("legacy-falcon-connectors-bridge"),
      ).toBeInTheDocument();

      await userEvent.click(
        screen.getByRole("button", { name: /Manage legacy connectors/i }),
      );
      expect(
        await screen.findByTestId("legacy-connector-settings-page"),
      ).toBeInTheDocument();

      unmount();
    }
  });
});
