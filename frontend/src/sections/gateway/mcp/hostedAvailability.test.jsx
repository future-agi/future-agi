import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import { GatewayContext } from "../context/GatewayContext";
import MCPStatusBanner, { mcpVerdict } from "./MCPStatusBanner";
import MCPOffState from "./MCPOffState";
import { SavedOverview } from "./OffInventory";
import {
  HOSTED_UNAVAILABLE_MESSAGE,
  HOSTED_UNAVAILABLE_TITLE,
  HOSTED_UNKNOWN_MESSAGE,
  isHostedClosed,
  isHostedDeployment,
} from "./hooks/hostedAvailability";
import IntegrationsSection from "../connectors/IntegrationsSection";
import OverviewTab from "./overview/OverviewTab";

const gwState = vi.hoisted(() => ({
  status: { enabled: false, reason: "gateway_mcp_disabled", deployment_profile: "hosted" },
  isError: false,
  isLoading: false,
  savedServers: {},
}));

vi.mock("ag-grid-react", async () => ({
  AgGridReact: (await import("./testing/agGridMock")).MockAgGrid,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "user-1" } }),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-1", orgLevel: 8 }),
}));

vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
  gatewayAdminRefusal: () => null,
}));

vi.mock("./hooks/useMCPConfig", async (original) => ({
  ...(await original()),
  useMCPStatus: () => ({
    data: gwState.status,
    isError: gwState.isError,
    isLoading: gwState.isLoading,
    isPending: gwState.isLoading,
    isFetchedAfterMount: true,
    fetchStatus: "idle",
    refetch: vi.fn(),
  }),
  useMCPTools: () => ({ data: [], isLoading: false, isError: false }),
}));

vi.mock("../providers/hooks/useGatewayConfig", async (importOriginal) => ({
  ...(await importOriginal()),
  useGatewayConfig: () => ({
    data: { mcp: { enabled: true, servers: gwState.savedServers } },
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }),
}));

const testTheme = createTheme({ palette: palette("light"), typography });
const clients = [];

function renderWithGateway(ui, { hosted = true, deploymentModeConfirmed = true } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  clients.push(client);
  return renderWithTheme(
    ui,
    client,
    { gatewayId: "gw-1", gateway: { id: "gw-1", baseUrl: "https://gw.example.com" }, hosted, deploymentModeConfirmed },
  );
}

import { render } from "@testing-library/react";
function renderWithTheme(ui, client, gwValue) {
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider theme={testTheme}>
          <MemoryRouter initialEntries={["/dashboard/gateway/connectors"]}>
            <GatewayContext.Provider value={gwValue}>
              {ui}
            </GatewayContext.Provider>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

afterEach(() => {
  cleanup();
  clients.splice(0).forEach((c) => c.clear());
  gwState.status = { enabled: false, reason: "gateway_mcp_disabled", deployment_profile: "hosted" };
  gwState.isError = false;
  gwState.isLoading = false;
  gwState.savedServers = {};
});

describe("hosted vs self-hosted availability helpers and surfaces", () => {
  it("distinguishes hosted closed, hosted unknown, self-hosted off, and open", () => {
    expect(
      isHostedDeployment({ status: { deployment_profile: "hosted" } }),
    ).toBe(true);
    expect(
      isHostedDeployment({ status: { deployment_profile: "self-hosted" }, gatewayHosted: true }),
    ).toBe(false);
    expect(
      isHostedClosed({
        status: { enabled: false, reason: "gateway_mcp_disabled", deployment_profile: "hosted" },
      }),
    ).toBe(true);
    expect(
      isHostedClosed({
        status: undefined,
        isError: true,
        gatewayHosted: true,
        deploymentModeConfirmed: true,
      }),
    ).toBe(true);
    expect(
      isHostedClosed({
        status: { enabled: false, reason: "gateway_mcp_disabled", deployment_profile: "self-hosted" },
        gatewayHosted: false,
      }),
    ).toBe(false);
    expect(
      isHostedClosed({
        status: { enabled: false },
        gatewayHosted: true,
        deploymentModeConfirmed: true,
      }),
    ).toBe(false);
  });

  it("shows Future AGI Cloud unavailable copy without self-hosted instructions in banner and off-state", () => {
    const verdict = mcpVerdict({
      status: { enabled: false, reason: "gateway_mcp_disabled", deployment_profile: "hosted" },
      mcpConfig: { enabled: false, servers: {} },
    });
    expect(verdict.kind).toBe("hosted_off");
    expect(verdict.title).toBe(HOSTED_UNAVAILABLE_TITLE);

    renderWithGateway(
      <MCPStatusBanner
        status={{ enabled: false, reason: "gateway_mcp_disabled", deployment_profile: "hosted" }}
        mcpConfig={{ enabled: false, servers: {} }}
        onTurnOn={vi.fn()}
      />,
    );
    expect(screen.getByText(HOSTED_UNAVAILABLE_TITLE)).toBeInTheDocument();
    expect(screen.getByText(HOSTED_UNAVAILABLE_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByText(/AGENTCC_MCP_STATE_KEYS/)).toBeNull();
    expect(screen.queryByRole("link", { name: /setup guide/i })).toBeNull();
    expect(screen.queryByRole("button", { name: "Turn on MCP" })).toBeNull();
    cleanup();

    renderWithGateway(<MCPOffState />);
    expect(screen.getByText(HOSTED_UNAVAILABLE_TITLE)).toBeInTheDocument();
    expect(screen.queryByText(/AGENTCC_MCP_STATE_KEYS/)).toBeNull();
    expect(screen.queryByRole("link", { name: /setup guide/i })).toBeNull();
  });

  it("keeps self-hosted setup guide and Add server when self-hosted gateway has MCP off", () => {
    gwState.status = { enabled: false, reason: "gateway_mcp_disabled", deployment_profile: "self-hosted" };
    renderWithGateway(
      <>
        <MCPOffState hosted={false} />
        <SavedOverview gatewayId="gw-1" />
      </>,
      { hosted: false, deploymentModeConfirmed: true },
    );
    expect(screen.getByRole("link", { name: /setup guide/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add server" })).toBeInTheDocument();
  });

  it("hides Add server and Browse connectors on OverviewTab & SavedOverview when hosted is closed or unknown", () => {
    renderWithGateway(<OverviewTab gatewayId="gw-1" />);
    expect(screen.getByText(HOSTED_UNAVAILABLE_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add server" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Browse connectors" })).toBeNull();
    cleanup();

    renderWithGateway(<SavedOverview gatewayId="gw-1" />);
    expect(screen.getByText(HOSTED_UNAVAILABLE_TITLE)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add server" })).toBeNull();
    cleanup();

    gwState.status = undefined;
    gwState.isError = true;
    renderWithGateway(<OverviewTab gatewayId="gw-1" />);
    expect(screen.getByText(HOSTED_UNAVAILABLE_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add server" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Browse connectors" })).toBeNull();
  });

  it("renders hosted-unavailable state and hides Connect/setup guide on Connectors page when closed or unknown", () => {
    renderWithGateway(<IntegrationsSection />);
    expect(screen.getByText(HOSTED_UNAVAILABLE_TITLE)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /setup guide/i })).toBeNull();
    expect(screen.queryByTestId("open-universal-mcp-btn")).toBeNull();
    cleanup();

    gwState.status = { enabled: false, reason: "gateway_unreachable", deployment_profile: "hosted" };
    renderWithGateway(<IntegrationsSection />);
    expect(screen.getByText(HOSTED_UNAVAILABLE_TITLE)).toBeInTheDocument();
    expect(screen.getByText(HOSTED_UNKNOWN_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByTestId("open-universal-mcp-btn")).toBeNull();
    expect(screen.queryByRole("link", { name: /Custom MCP server/i })).toBeNull();
  });

  // Every old MCP address leads to this page, so what is saved must stay
  // reachable on it where the gateway runs without MCP.
  it.each([
    ["hosted", "gateway_mcp_disabled", false],
    ["hosted", "gateway_unreachable", false],
    ["self-hosted", "gateway_mcp_disabled", true],
  ])("keeps saved servers editable and removable on the closed page (%s, %s)", (profile, reason, canAdd) => {
    gwState.savedServers = {
      docs: { url: "https://mcp.example.com/mcp", transport: "http" },
    };
    gwState.status = {
      enabled: false,
      reason,
      deployment_profile: profile,
      servers: [{ id: "docs", status: "configured" }],
    };
    renderWithGateway(<IntegrationsSection />, { hosted: profile === "hosted" });

    expect(screen.getByTestId("connectors-off-state")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Saved servers" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Edit docs" })).toBeEnabled();
    expect(Boolean(screen.queryByRole("button", { name: "Add server" }))).toBe(canAdd);
    fireEvent.click(screen.getByRole("button", { name: "Remove docs" }));
    expect(screen.getByText(/removes "docs" from the saved configuration/)).toBeInTheDocument();
  });

  it("shows no saved servers on the closed page when there are none", () => {
    renderWithGateway(<IntegrationsSection />);
    expect(screen.queryByText("Saved servers")).toBeNull();
  });

  it("stays closed on confirmed Cloud when Django had no hosted env and gateway probe reports gateway_unreachable", () => {
    const legacyUnreachable = {
      enabled: true,
      servers: [],
      reason: "gateway_unreachable",
    };
    expect(
      isHostedClosed({
        status: legacyUnreachable,
        gatewayHosted: true,
        deploymentModeConfirmed: true,
      }),
    ).toBe(true);
    expect(
      isHostedClosed({
        status: legacyUnreachable,
        gatewayHosted: false,
        deploymentModeConfirmed: true,
      }),
    ).toBe(false);

    gwState.status = legacyUnreachable;
    renderWithGateway(<OverviewTab gatewayId="gw-1" />);
    expect(screen.getByText(HOSTED_UNAVAILABLE_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add server" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Browse connectors" })).toBeNull();
    cleanup();

    renderWithGateway(<IntegrationsSection />);
    expect(screen.getByText(HOSTED_UNAVAILABLE_TITLE)).toBeInTheDocument();
    expect(screen.getByText(HOSTED_UNKNOWN_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByTestId("open-universal-mcp-btn")).toBeNull();
  });
});
