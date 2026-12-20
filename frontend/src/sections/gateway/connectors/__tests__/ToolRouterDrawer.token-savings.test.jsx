import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import axios from "src/utils/axios";
import { renderMcp } from "../../mcp/testing/renderMcp";
import ToolRouterDrawer from "../components/ToolRouterDrawer";

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
  endpoints: {
    gateway: {
      mcpTools: (id) => `/agentcc/gateways/${id}/mcp-tools/`,
    },
  },
}));

vi.mock("../../mcp/hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => ({
    catalog: true,
    credentialVault: true,
    virtualServers: true,
    shown: { catalog: true, credentialVault: true, virtualServers: true },
    off: { catalog: false, credentialVault: false, virtualServers: false },
  }),
}));

const REMOTE_APPS = [
  {
    id: "aws-knowledge-mcp",
    name: "AWS Knowledge MCP Server",
    servers: [
      {
        server_id: "aws-knowledge-mcp",
        catalog_ref: "aws-knowledge-mcp/vendor@1.0.0",
        connected: true,
      },
    ],
    providers: [{ id: "vendor", tier: "listed", tools: [] }],
  },
  {
    id: "context7",
    name: "Context7",
    servers: [
      {
        server_id: "context7",
        catalog_ref: "context7/vendor@1.0.0",
        connected: true,
      },
    ],
    providers: [{ id: "vendor", tier: "listed", tools: [] }],
  },
];

beforeEach(() => {
  axios.get.mockReset();
  axios.post.mockReset();
});

describe("ToolRouterDrawer Virtual MCP token savings honesty", () => {
  it("shows Unknown until discovery with no 0 schemas or ~100% when inventory is empty or unknown", async () => {
    axios.get.mockResolvedValue({ data: { result: [] } });
    renderMcp(
      <ToolRouterDrawer
        open
        onClose={vi.fn()}
        gatewayId="gw-unknown"
        baseUrl="https://gw.example.com/v1"
        apps={REMOTE_APPS}
      />,
    );

    fireEvent.click(
      screen.getByRole("tab", { name: /Virtual MCP bundle builder/i }),
    );
    const directToggle = screen.getByRole("button", {
      name: /Direct tools \(discovered at runtime\)/i,
    });
    fireEvent.click(directToggle);

    const metrics = screen.getByTestId("virtual-mcp-metrics");
    expect(within(metrics).getByText("Unknown until discovery")).toBeVisible();
    expect(within(metrics).getByText("Discovered at runtime")).toBeVisible();
    expect(within(metrics).getByText("Dynamic")).toBeVisible();
    expect(metrics.textContent).not.toContain("~100%");
    expect(metrics.textContent).not.toContain("0 schemas");
    expect(screen.queryByText(/0 schemas/i)).toBeNull();

    // Unselecting every connector must also avoid 0 schemas and ~100%.
    fireEvent.click(screen.getByText(/AWS Knowledge MCP Server/i));
    // The approval preview also names the server id ("context7"): click the chip.
    fireEvent.click(screen.getByText("Context7 (context7)"));
    expect(
      screen.getByRole("button", {
        name: /Direct tools \(select connectors\)/i,
      }),
    ).toBeVisible();
    expect(within(metrics).getByText("Unknown until discovery")).toBeVisible();
    expect(metrics.textContent).not.toContain("~100%");
    expect(metrics.textContent).not.toContain("0 schemas");
  });

  it("shows Direct tools (7 schemas) and Exposed 7 / 7 for a 5+2 live inventory", async () => {
    const liveTools = [
      ...Array.from({ length: 5 }, (_, i) => ({
        server_id: "aws-knowledge-mcp",
        name: `aws_tool_${i + 1}`,
      })),
      ...Array.from({ length: 2 }, (_, i) => ({
        server_id: "context7",
        name: `ctx_tool_${i + 1}`,
      })),
    ];
    axios.get.mockResolvedValue({ data: { result: liveTools } });

    renderMcp(
      <ToolRouterDrawer
        open
        onClose={vi.fn()}
        gatewayId="gw-known"
        baseUrl="https://gw.example.com/v1"
        apps={REMOTE_APPS}
      />,
    );

    fireEvent.click(
      screen.getByRole("tab", { name: /Virtual MCP bundle builder/i }),
    );
    const directToggle = await screen.findByRole("button", {
      name: /Direct tools \(7 schemas\)/i,
    });
    expect(directToggle).toBeVisible();
    fireEvent.click(directToggle);

    const metrics = screen.getByTestId("virtual-mcp-metrics");
    expect(within(metrics).getByText("7 / 7")).toBeVisible();
    expect(within(metrics).getByText("1,036 tok")).toBeVisible();
    expect(metrics.textContent).toMatch(/~\d+\.\d+%/);
    expect(metrics.textContent).not.toContain("Unknown until discovery");
  });
});
