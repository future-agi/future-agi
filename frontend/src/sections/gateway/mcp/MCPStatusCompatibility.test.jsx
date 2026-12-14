import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import AddMCPServerDialog from "./AddMCPServerDialog";
import MCPGuardrailsTab from "./MCPGuardrailsTab";
import MCPOverviewTab from "./MCPOverviewTab";
import MCPServersTab from "./MCPServersTab";
import MCPToolsTab from "./MCPToolsTab";

const { mockRemoveMutate, mockUpdateMutate } = vi.hoisted(() => ({
  mockRemoveMutate: vi.fn(),
  mockUpdateMutate: vi.fn(),
}));

vi.mock("./hooks/useMCPConfig", () => ({
  useRemoveMCPServer: () => ({ mutate: mockRemoveMutate, isPending: false }),
  useUpdateMCPServer: () => ({ mutate: mockUpdateMutate, isPending: false }),
  useUpdateMCPGuardrails: () => ({
    mutate: mockUpdateMutate,
    isPending: false,
  }),
}));

const configuredStatus = {
  enabled: true,
  sessions: 0,
  tools: 0,
  resources: 0,
  prompts: 0,
  servers: [{ id: "browser_smoke_mcp", status: "configured" }],
};

describe("Gateway MCP status compatibility", () => {
  beforeEach(() => {
    mockRemoveMutate.mockReset();
    mockUpdateMutate.mockReset();
  });

  it("renders configured fallback status rows with id/status fields", () => {
    render(<MCPOverviewTab mcpStatus={configuredStatus} />);

    expect(
      screen.getByText("Configured servers").parentElement,
    ).toHaveTextContent("1");
    expect(screen.queryByText("Connected servers")).not.toBeInTheDocument();
    expect(screen.getByText("Server Health")).toBeInTheDocument();
    expect(screen.getByText("browser_smoke_mcp")).toBeInTheDocument();
    expect(screen.getByText("Configured")).toBeInTheDocument();
  });

  it("matches server cards to id/status fallback health rows", async () => {
    const onEditServer = vi.fn();
    const user = userEvent.setup();

    render(
      <MCPServersTab
        gatewayId="default"
        config={{
          mcp: {
            servers: {
              browser_smoke_mcp_backup: { transport: "http" },
              browser_smoke_mcp: {
                url: "https://example.com/futureagi-mcp",
                transport: "http",
                tools_cache_ttl: "5m",
              },
            },
          },
        }}
        mcpStatus={configuredStatus}
        onEditServer={onEditServer}
      />,
    );

    expect(screen.getByText("browser_smoke_mcp")).toBeInTheDocument();
    expect(screen.getByText("Configured")).toBeInTheDocument();
    expect(screen.queryByText("0 tools")).not.toBeInTheDocument();

    const panel = within(
      screen.getByRole("region", { name: "MCP server browser_smoke_mcp" }),
    );
    await user.click(panel.getByRole("button", { name: "Edit" }));
    expect(onEditServer).toHaveBeenCalledWith(
      "browser_smoke_mcp",
      expect.objectContaining({ transport: "http" }),
    );

    await user.click(panel.getByRole("button", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Remove MCP Server",
    });
    await user.click(within(dialog).getByRole("button", { name: "Remove" }));
    expect(mockRemoveMutate).toHaveBeenCalledWith(
      { gatewayId: "default", serverId: "browser_smoke_mcp" },
      expect.any(Object),
    );
  });

  it("uses id/status fallback server ids as guardrail allowed-server options", () => {
    render(
      <MCPGuardrailsTab
        gatewayId="default"
        config={{
          mcp: {
            guardrails: {
              enabled: true,
              allowed_servers: ["browser_smoke_mcp"],
            },
          },
        }}
        mcpStatus={configuredStatus}
      />,
    );

    expect(screen.getByText("Allowed Servers")).toBeInTheDocument();
    expect(screen.getByText("browser_smoke_mcp")).toBeInTheDocument();
  });

  it("shows an explicit all-servers label for the empty tool filter", () => {
    render(<MCPToolsTab mcpTools={[]} isLoading={false} />);

    expect(screen.getByText("All Servers")).toBeInTheDocument();
    expect(
      screen.getByText(
        "No tools available. Saving a server does not connect it for tool discovery.",
      ),
    ).toBeInTheDocument();
  });

  it("prefills edit dialogs created from serverId props", () => {
    render(
      <AddMCPServerDialog
        open
        onClose={vi.fn()}
        gatewayId="default"
        editServer={{
          serverId: "browser_smoke_mcp",
          config: {
            url: "https://example.com/futureagi-mcp",
            transport: "http",
          },
        }}
      />,
    );

    expect(screen.getByDisplayValue("browser_smoke_mcp")).toBeDisabled();
  });
});
