import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderMcp, DEMO_MCP } from "../testing/renderMcp";
import { MCP_API } from "../api";
import ServerDrawer from "../servers/ServerDrawer";
import ToolCallsTab from "./ToolCallsTab";

// The API answers a Member with their own calls only
// (futureagi/agentcc/views/mcp_tool_calls.py), so an empty list says so.

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
vi.mock("../servers/ServedToolsPanel", () => ({ default: () => null }));
const state = vi.hoisted(() => ({ level: 3, get: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: state.level }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: state.get } };
});

const OWN_CALLS_ONLY =
  /Only an organization Owner or Admin sees other people's calls\./;

beforeEach(() => {
  state.level = 3;
  state.get.mockReset();
  state.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/mcp-status/")
      return {
        data: {
          result: {
            enabled: true,
            features: { tool_call_explorer: true, tool_call_download: true },
          },
        },
      };
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { result: { mcp: DEMO_MCP } } };
    if (
      [
        "/agentcc/api-keys/",
        "/agentcc/gateways/gw-1/mcp-tools/",
        "/agentcc/gateways/gw-1/mcp-resources/",
        "/agentcc/gateways/gw-1/mcp-prompts/",
      ].includes(url)
    )
      return { data: { result: [] } };
    // An empty page of AgentccToolCallListResponseSerializer.
    if (url === MCP_API.toolCalls)
      return { data: { next: null, previous: null, results: [] } };
    throw new Error(`unexpected GET ${url}`);
  });
});

describe("ToolCallsTab empty states by role", () => {
  it.each([
    ["Viewer", 1],
    ["Member", 3],
  ])("tells a %s the list holds only their own calls", async (_, level) => {
    state.level = level;
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    expect(await screen.findByText("No tool calls yet")).toBeInTheDocument();
    expect(screen.getByText(OWN_CALLS_ONLY)).toBeInTheDocument();
    expect(
      screen.queryByText(/Every call an agent or MCP client makes/),
    ).not.toBeInTheDocument();
  });

  it("tells a Member that filters searched only their own calls", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />, {
      route: "/?server=crm-tools",
    });
    expect(await screen.findByText("No tool calls match")).toBeInTheDocument();
    expect(
      screen.getByText(/None of your own calls match these filters\./),
    ).toBeInTheDocument();
    expect(screen.getByText(OWN_CALLS_ONLY)).toBeInTheDocument();
  });

  it.each([
    ["Admin", 8],
    ["Owner", 15],
  ])("tells an %s the empty list covers every call", async (_, level) => {
    state.level = level;
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    expect(await screen.findByText("No tool calls yet")).toBeInTheDocument();
    expect(
      screen.getByText(/Every call an agent or MCP client makes/),
    ).toBeInTheDocument();
    expect(screen.queryByText(OWN_CALLS_ONLY)).not.toBeInTheDocument();
  });
});

describe("ServerDrawer recent calls by role", () => {
  const drawer = () => (
    <ServerDrawer
      row={{
        id: "support-tools",
        url: "https://example.com/mcp",
        transport: "http",
        health: { tone: "healthy", label: "Healthy" },
        auth: { kind: "none" },
        config: {},
      }}
      gatewayId="gw-1"
      onClose={() => {}}
      onEdit={() => {}}
    />
  );

  it("tells a Member that no call on the server is recorded for them", async () => {
    renderMcp(drawer());
    expect(
      await screen.findByText(
        /No tool call on this server is recorded for you\./,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(OWN_CALLS_ONLY)).toBeInTheDocument();
  });

  it("tells an Admin nobody's call is recorded", async () => {
    state.level = 8;
    renderMcp(drawer());
    expect(
      await screen.findByText("No tool calls recorded for this server."),
    ).toBeInTheDocument();
    expect(screen.queryByText(OWN_CALLS_ONLY)).not.toBeInTheDocument();
  });
});
