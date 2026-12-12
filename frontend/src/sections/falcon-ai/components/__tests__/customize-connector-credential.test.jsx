import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, fireEvent } from "src/utils/test-utils";

import CustomizePanel from "../CustomizePanel";

const mocks = vi.hoisted(() => ({
  listSkills: vi.fn(),
  fetchConnectors: vi.fn(),
  getConnector: vi.fn(),
  getSkill: vi.fn(),
  createConnector: vi.fn(),
  updateConnector: vi.fn(),
  deleteConnector: vi.fn(),
  updateConnectorTools: vi.fn(),
  discoverConnectorTools: vi.fn(),
  authenticateConnector: vi.fn(),
  falconAIQueryKeys: {
    connector: (id) => ["falcon-ai", "connector", id],
  },
}));

vi.mock("../../hooks/useFalconAPI", () => mocks);

const SAVED = {
  id: "conn-new",
  name: "Acme",
  server_url: "https://mcp.acme.test/mcp",
  transport: "streamable_http",
  auth_type: "bearer",
  is_active: true,
  is_verified: true,
  discovered_tools: [],
  enabled_tool_names: [],
};

const renderPanel = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <CustomizePanel />
    </QueryClientProvider>,
  );

const addConnector = async ({ token, clientId } = {}) => {
  renderPanel();
  fireEvent.click(await screen.findByText("Connectors"));
  fireEvent.click(await screen.findByTitle("Add connector"));
  fireEvent.change(await screen.findByPlaceholderText("Name"), {
    target: { value: "Acme" },
  });
  fireEvent.change(screen.getByPlaceholderText("Remote MCP server URL"), {
    target: { value: "https://mcp.acme.test/mcp" },
  });
  if (token !== undefined || clientId !== undefined) {
    fireEvent.click(screen.getByText("Advanced settings"));
  }
  if (clientId !== undefined) {
    fireEvent.change(
      screen.getByPlaceholderText("OAuth Client ID (optional)"),
      { target: { value: clientId } },
    );
  }
  if (token !== undefined) {
    fireEvent.change(
      screen.getByPlaceholderText("API Key / Bearer Token (optional)"),
      { target: { value: token } },
    );
  }
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  await waitFor(() => expect(mocks.createConnector).toHaveBeenCalledTimes(1));
  return mocks.createConnector.mock.calls[0][0];
};

describe("Customize panel — a connector's credential", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.listSkills.mockResolvedValue({ results: [] });
    mocks.fetchConnectors.mockResolvedValue({ results: [] });
    mocks.getConnector.mockResolvedValue(SAVED);
    mocks.createConnector.mockResolvedValue({ result: SAVED });
    mocks.authenticateConnector.mockResolvedValue({});
  });

  it("saves an entered token as the connector's bearer credential", async () => {
    const payload = await addConnector({ token: "test-token-123" });

    expect(payload).toEqual({
      name: "Acme",
      server_url: "https://mcp.acme.test/mcp",
      auth_type: "bearer",
      auth_header_name: "Authorization",
      auth_header_value: "test-token-123",
    });
  });

  it("does not double a pasted Bearer prefix", async () => {
    const payload = await addConnector({ token: "  Bearer test-token-123 " });

    expect(payload.auth_header_value).toBe("test-token-123");
  });

  it("sends no credential fields when no token is entered", async () => {
    const payload = await addConnector({ clientId: "client-abc" });

    expect(payload).toEqual({
      name: "Acme",
      server_url: "https://mcp.acme.test/mcp",
    });
  });
});
