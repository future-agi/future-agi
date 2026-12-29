import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";

const mockPost = vi.fn();
const mockGet = vi.fn();

vi.mock("../../../../utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
  },
  endpoints: {
    gateway: {
      mcpResources: (id) => `/agentcc/gateways/${id}/mcp-resources/`,
      mcpPrompts: (id) => `/agentcc/gateways/${id}/mcp-prompts/`,
      readMcpResource: (id) => `/agentcc/gateways/${id}/mcp-resources/read/`,
      getMcpPrompt: (id) => `/agentcc/gateways/${id}/mcp-prompts/get/`,
    },
  },
}));

const { org } = vi.hoisted(() => ({ org: { level: 8 } }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));
vi.mock("../../components/useCardLayout", () => ({
  default: () => true,
}));

import ResourcesTab from "../resources/ResourcesTab";
import PromptsTab from "../prompts/PromptsTab";

function renderWithProviders(ui) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <ThemeProvider theme={createTheme()}>
      <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>
    </ThemeProvider>,
  );
}

describe("MCP hub resource reader and prompt renderer", () => {
  beforeEach(() => {
    mockGet.mockReset();
    mockPost.mockReset();
    org.level = 8;
  });

  it.each([
    ["Member", 3],
    ["Viewer", 1],
  ])("tells a %s who can read, and sends nothing", async (_, level) => {
    org.level = level;
    const item = { uri: "file:///guide", name: "guide", server_id: "docs" };
    mockGet.mockResolvedValue({ data: { result: [item] } });
    const said = "Only an Owner or Admin can read this.";
    const { unmount } = renderWithProviders(<ResourcesTab gatewayId="gw-1" />);
    fireEvent.click(await screen.findByText("guide"));
    expect(await screen.findByText(said)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Read resource" }),
    ).toBeDisabled();
    unmount();
    renderWithProviders(<PromptsTab gatewayId="gw-1" />);
    fireEvent.click(await screen.findByText("guide"));
    expect(await screen.findByText(said)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Render prompt" }),
    ).toBeDisabled();
    expect(mockPost).not.toHaveBeenCalled();
  });

  it("reads and displays MCP resource contents when clicking a resource", async () => {
    mockGet.mockResolvedValueOnce({
      data: {
        result: [
          {
            uri: "file:///docs/readme.md",
            name: "README",
            server_id: "docs",
            mimeType: "text/markdown",
            description: "Project README",
          },
        ],
      },
    });
    mockPost.mockResolvedValueOnce({
      data: {
        result: {
          contents: [
            {
              uri: "file:///docs/readme.md",
              mimeType: "text/markdown",
              text: "# Hello MCP Resource",
            },
          ],
        },
      },
    });

    renderWithProviders(<ResourcesTab gatewayId="gw-1" />);

    const card = await screen.findByText("README");
    fireEvent.click(card);

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/gateways/gw-1/mcp-resources/read/",
        { uri: "file:///docs/readme.md" },
      );
    });
    expect(await screen.findByText("# Hello MCP Resource")).toBeTruthy();
  });

  it("opens the one that was clicked when two servers list the same name", async () => {
    const of = (server) => ({
      uri: "file:///guide",
      ref: `mcp://${server}/file:///guide`,
      name: `Guide of ${server}`,
      server_id: server,
    });
    mockGet.mockResolvedValue({
      data: { result: [of("docs"), of("wiki")] },
    });
    mockPost.mockResolvedValue({ data: { result: { contents: [] } } });
    renderWithProviders(<ResourcesTab gatewayId="gw-1" />);
    fireEvent.click(await screen.findByText("Guide of wiki"));
    await waitFor(() =>
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/gateways/gw-1/mcp-resources/read/",
        { uri: "mcp://wiki/file:///guide" },
      ),
    );
  });

  it("renders the prompt of the server that was clicked", async () => {
    const of = (server) => ({
      name: "greet",
      ref: `${server}__greet`,
      server_id: server,
      description: `Greeting of ${server}`,
    });
    mockGet.mockResolvedValue({
      data: { result: [of("docs"), of("wiki")] },
    });
    mockPost.mockResolvedValue({ data: { result: { messages: [] } } });
    renderWithProviders(<PromptsTab gatewayId="gw-1" />);
    fireEvent.click(await screen.findByText("Greeting of wiki"));
    fireEvent.click(
      await screen.findByRole("button", { name: "Render prompt" }),
    );
    await waitFor(() =>
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/gateways/gw-1/mcp-prompts/get/",
        { name: "wiki__greet", arguments: {} },
      ),
    );
  });

  it("validates required prompt arguments and renders prompt messages", async () => {
    mockGet.mockResolvedValueOnce({
      data: {
        result: [
          {
            name: "greet_user",
            server_id: "docs",
            description: "Greeting template",
            arguments: [
              { name: "who", required: true, description: "Recipient" },
              { name: "tone", required: false, description: "Tone" },
            ],
          },
        ],
      },
    });
    mockPost.mockResolvedValueOnce({
      data: {
        result: {
          description: "Rendered greeting",
          messages: [
            {
              role: "user",
              content: { type: "text", text: "Hello Alice in friendly tone" },
            },
          ],
        },
      },
    });

    renderWithProviders(<PromptsTab gatewayId="gw-1" />);

    const card = await screen.findByText("greet_user");
    fireEvent.click(card);

    const renderBtn = await screen.findByRole("button", {
      name: /render prompt/i,
    });
    fireEvent.click(renderBtn);
    expect(
      await screen.findByText(/missing required argument: who/i),
    ).toBeTruthy();
    expect(mockPost).not.toHaveBeenCalled();

    const whoInput = screen.getByLabelText(/who/i);
    fireEvent.change(whoInput, { target: { value: "Alice" } });
    fireEvent.click(renderBtn);

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/gateways/gw-1/mcp-prompts/get/",
        { name: "greet_user", arguments: { who: "Alice" } },
      );
    });
    expect(
      await screen.findByText("Hello Alice in friendly tone"),
    ).toBeTruthy();
  });
});
