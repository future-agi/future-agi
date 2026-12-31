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

const addConnector = async ({ token } = {}) => {
  renderPanel();
  fireEvent.click(await screen.findByText("Connectors"));
  fireEvent.click(await screen.findByTitle("Add connector"));
  fireEvent.change(await screen.findByPlaceholderText("Name"), {
    target: { value: "Acme" },
  });
  fireEvent.change(screen.getByPlaceholderText("Remote MCP server URL"), {
    target: { value: "https://mcp.acme.test/mcp" },
  });
  if (token !== undefined) {
    fireEvent.click(screen.getByText("Advanced settings"));
    fireEvent.change(
      screen.getByPlaceholderText("API Key / Bearer Token (optional)"),
      { target: { value: token } },
    );
  }
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  await waitFor(() => expect(mocks.createConnector).toHaveBeenCalledTimes(1));
  return mocks.createConnector.mock.calls[0][0];
};

describe("Customize panel: a connector's credential", () => {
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
    const payload = await addConnector();

    expect(payload).toEqual({
      name: "Acme",
      server_url: "https://mcp.acme.test/mcp",
    });
  });
});

const ID_FIELD = "OAuth Client ID (optional)";
const SECRET_FIELD = "OAuth Client Secret (optional)";
const OAUTH_SAVED = {
  ...SAVED,
  auth_type: "oauth",
  oauth_client_id: "client-123",
  has_oauth_client_secret: true,
};

const fill = (placeholder, value) =>
  fireEvent.change(screen.getByPlaceholderText(placeholder), {
    target: { value },
  });

const openAddForm = async () => {
  renderPanel();
  fireEvent.click(await screen.findByText("Connectors"));
  fireEvent.click(await screen.findByTitle("Add connector"));
  await screen.findByPlaceholderText("Name");
  fill("Name", "Acme");
  fill("Remote MCP server URL", "https://mcp.acme.test/mcp");
  fireEvent.click(screen.getByText("Advanced settings"));
};

// Opens the saved connector's form, applies `change` and returns what is sent.
const editConnector = async (change = () => {}) => {
  renderPanel();
  fireEvent.click(await screen.findByText("Connectors"));
  fireEvent.click(await screen.findByText("Acme"));
  fireEvent.click(await screen.findByRole("button", { name: /^edit$/i }));
  await screen.findByPlaceholderText(ID_FIELD);
  change();
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(mocks.updateConnector).toHaveBeenCalledTimes(1));
  return mocks.updateConnector.mock.calls[0][1];
};

describe("Customize panel: a connector's own OAuth client", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.listSkills.mockResolvedValue({ results: [] });
    mocks.fetchConnectors.mockResolvedValue({ results: [OAUTH_SAVED] });
    mocks.getConnector.mockResolvedValue(OAUTH_SAVED);
    mocks.createConnector.mockResolvedValue({ result: OAUTH_SAVED });
    mocks.updateConnector.mockResolvedValue({ result: OAUTH_SAVED });
    mocks.authenticateConnector.mockResolvedValue({});
  });

  it("saves the client ID and secret with a new connector", async () => {
    await openAddForm();
    fill(ID_FIELD, " client-123 ");
    fill(SECRET_FIELD, "test-client-secret");
    fireEvent.click(screen.getByRole("button", { name: "Add" }));

    await waitFor(() => expect(mocks.createConnector).toHaveBeenCalledTimes(1));
    expect(mocks.createConnector).toHaveBeenCalledWith({
      name: "Acme",
      server_url: "https://mcp.acme.test/mcp",
      oauth_client_id: "client-123",
      oauth_client_secret: "test-client-secret",
    });
  });

  it("asks for the client ID of a secret before it saves", async () => {
    await openAddForm();
    fill(SECRET_FIELD, "test-client-secret");
    fireEvent.click(screen.getByRole("button", { name: "Add" }));

    expect(
      await screen.findByText("Enter the OAuth client ID for this secret."),
    ).toBeInTheDocument();
    expect(mocks.createConnector).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Add" })).toBeEnabled();
  });

  it("leaves the saved client as it is when nothing about it changes", async () => {
    const payload = await editConnector();

    expect(payload).toEqual({
      name: "Acme",
      server_url: "https://mcp.acme.test/mcp",
    });
  });

  it("sends a new secret together with its client ID", async () => {
    const payload = await editConnector(() =>
      fill(SECRET_FIELD, "next-client-secret"),
    );

    expect(payload.oauth_client_id).toBe("client-123");
    expect(payload.oauth_client_secret).toBe("next-client-secret");
  });

  it("sends another client ID", async () => {
    const payload = await editConnector(() => fill(ID_FIELD, "client-456"));

    expect(payload.oauth_client_id).toBe("client-456");
    expect(payload).not.toHaveProperty("oauth_client_secret");
  });

  it("does not carry the client ID over to a new address", async () => {
    const payload = await editConnector(() =>
      fill("Remote MCP server URL", "https://mcp.other.test/mcp"),
    );

    expect(payload).toEqual({
      name: "Acme",
      server_url: "https://mcp.other.test/mcp",
    });
  });
});
