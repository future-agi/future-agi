import React from "react";
import PropTypes from "prop-types";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, renderHook, waitFor } from "@testing-library/react";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import {
  HIDDEN_GATEWAY_CONTROLS,
  HIDDEN_MCP_TABS,
  isGatewayControlHidden,
  isMcpTabHidden,
} from "../page-status";
import { MCP_TABS, shownMCPTabs } from "../../mcp/tabs";
import { approvalsRefetchInterval } from "../../mcp/approvals/useApprovals";
import { useUpdateConnectionScope } from "../../connectors/hooks/useConnectorCatalog";
import { useMCPServedTools } from "../../mcp/hooks/useMCPServedTools";
import ServedToolsPanel from "../../mcp/servers/ServedToolsPanel";
import RequestVolumeStrip from "../../logs/RequestVolumeStrip";
import { isVolumeRouteMissing, useRequestVolume } from "../../logs/hooks/useRequestLogs";
import { useManagedCatalog } from "../../models/hooks/useManagedModels";
import { resolveMcpAnalyticsUrl } from "../../mcp/calls/mcpAnalyticsData";

const { getMock, patchMock, postMock, deleteMock } = vi.hoisted(() => ({
  getMock: vi.fn(),
  patchMock: vi.fn(),
  postMock: vi.fn(),
  deleteMock: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: getMock,
    patch: patchMock,
    post: postMock,
    delete: deleteMock,
  },
  endpoints: {
    gateway: {
      mcpApprovals: "/agentcc/mcp/approvals/",
      mcpApproval: (id) => `/agentcc/mcp/approvals/${id}/`,
      mcpApprovalDecision: (id) => `/agentcc/mcp/approvals/${id}/decision/`,
      mcpServedTools: (id) => `/agentcc/gateways/${id}/mcp-served-tools/`,
      connectorConnection: (id) => `/agentcc/connectors/apps/${id}/connection/`,
      requestLogVolume: "/agentcc/request-logs/volume/",
      requestLogs: "/agentcc/request-logs/",
      managedModels: "/agentcc/managed-models/",
      managedModelsCatalog: "/agentcc/managed-models/catalog/",
      apiKeys: "/agentcc/api-keys/",
      config: (id) => `/agentcc/gateways/${id}/config/`,
      mcpStatus: (id) => `/agentcc/gateways/${id}/mcp-status/`,
    },
  },
}));

const theme = createTheme({ palette: palette("light"), typography });

function makeWrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  function TestWrapper({ children }) {
    return (
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>{children}</MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    );
  }
  TestWrapper.propTypes = {
    children: PropTypes.node,
  };
  return TestWrapper;
}

beforeEach(() => {
  getMock.mockReset();
  patchMock.mockReset();
  postMock.mockReset();
  deleteMock.mockReset();
});

describe("unbacked Gateway UI route gating", () => {
  it("keeps served approvals tab visible and hides unbacked controls in page-status", () => {
    expect(Object.keys(HIDDEN_MCP_TABS)).toEqual([]);
    expect(isMcpTabHidden("approvals")).toBe(false);
    expect(MCP_TABS.some((tab) => tab.slug === "approvals")).toBe(true);
    expect(shownMCPTabs().some((tab) => tab.slug === "approvals")).toBe(true);

    expect(Object.keys(HIDDEN_GATEWAY_CONTROLS).sort()).toEqual([
      "connectorConnection",
      "mcpServedTools",
      "requestLogVolume",
    ]);
    expect(isGatewayControlHidden("connectorConnection")).toBe(true);
    expect(isGatewayControlHidden("mcpServedTools")).toBe(true);
    expect(isGatewayControlHidden("requestLogVolume")).toBe(true);
    expect(isGatewayControlHidden("managedCredits")).toBe(false);
  });

  it("stops approvals polling when backend answers 404 or 501", () => {
    expect(approvalsRefetchInterval({ state: { error: { statusCode: 404 } } })).toBe(false);
    expect(approvalsRefetchInterval({ state: { error: { response: { status: 501 } } } })).toBe(false);
    expect(approvalsRefetchInterval({ state: { data: [] } })).toBe(5000);
  });

  it("blocks PATCH /connectorConnection when connectorConnection control is hidden", async () => {
    const wrapper = makeWrapper();
    const { result } = renderHook(() => useUpdateConnectionScope(), { wrapper });

    await expect(
      result.current.mutateAsync({ appId: "slack", connectionScope: "workspace" }),
    ).rejects.toThrow(/not available/i);
    expect(patchMock).not.toHaveBeenCalled();
  });

  it("does not request mcp-served-tools and renders honest unavailable state in ServedToolsPanel", () => {
    const wrapper = makeWrapper();
    const { result } = renderHook(() => useMCPServedTools("gw-1"), { wrapper });
    expect(result.current.fetchStatus).toBe("idle");

    render(<ServedToolsPanel gatewayId="gw-1" serverId="srv-1" />, { wrapper });
    expect(screen.getByText("Live served tools unavailable")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(getMock).not.toHaveBeenCalledWith(
      "/agentcc/gateways/gw-1/mcp-served-tools/",
      expect.anything(),
    );
  });

  it("does not request request-logs/volume in RequestVolumeStrip when hidden, while preserving direct hook tz forwarding", async () => {
    const wrapper = makeWrapper();
    const { container } = render(<RequestVolumeStrip filters={{}} />, { wrapper });
    expect(container.firstChild).toBeNull();
    expect(getMock).not.toHaveBeenCalled();

    expect(isVolumeRouteMissing({ statusCode: 404 })).toBe(true);
    expect(isVolumeRouteMissing({ response: { status: 501 } })).toBe(true);
    expect(isVolumeRouteMissing({ statusCode: 500 })).toBe(false);

    getMock.mockResolvedValueOnce({
      data: { status: true, result: { series: [], time_zone: "UTC" } },
    });
    renderHook(
      () =>
        useRequestVolume(
          {},
          { start: "2026-10-20T00:00:00Z", end: "2026-10-21T00:00:00Z", granularity: "day" },
        ),
      { wrapper },
    );
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(1));
    expect(getMock.mock.calls[0][0]).toBe("/agentcc/request-logs/volume/");
    expect(getMock.mock.calls[0][1].params.tz).toBeTruthy();
  });

  it("degrades managedModelsCatalog cleanly on 404 without throwing", async () => {
    getMock.mockRejectedValueOnce({ statusCode: 404, message: "Not Found" });
    const wrapper = makeWrapper();
    const { result } = renderHook(() => useManagedCatalog(), { wrapper });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual({ providers: [], models: [] });
    expect(getMock).toHaveBeenCalledTimes(1);
  });

  it("resolves fallback MCP analytics URLs via contracted apiPath()", () => {
    expect(resolveMcpAnalyticsUrl("gw-1")).toBe("/agentcc/gateways/gw-1/mcp-analytics/");
    expect(resolveMcpAnalyticsUrl("")).toBe("/agentcc/mcp/analytics/");
  });
});
