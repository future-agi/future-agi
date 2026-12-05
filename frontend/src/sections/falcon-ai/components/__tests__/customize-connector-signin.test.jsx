import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, fireEvent, act } from "src/utils/test-utils";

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

const AUTH_URL = "https://auth.example.test/authorize?x=1";
const POPUP_FEATURES = "width=600,height=700,popup=yes";

const OAUTH_ROW = {
  id: "conn-oauth",
  name: "GitHub",
  server_url: "https://mcp.github.com/mcp",
  transport: "streamable_http",
  auth_type: "oauth",
  is_active: true,
  is_verified: false,
  tool_count: 0,
};

const OAUTH_DETAIL = {
  ...OAUTH_ROW,
  discovered_tools: [],
  enabled_tool_names: [],
};

const NEW_DETAIL = {
  id: "conn-new",
  name: "Acme",
  server_url: "https://mcp.acme.test/mcp",
  transport: "streamable_http",
  auth_type: "oauth",
  is_active: true,
  is_verified: false,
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

const openOAuthConnector = async () => {
  renderPanel();
  fireEvent.click(await screen.findByText("Connectors"));
  fireEvent.click(await screen.findByText("GitHub"));
  return screen.findByRole("button", { name: /re-authenticate/i });
};

describe("Customize panel — connector sign-in popup", () => {
  let openSpy;

  beforeEach(() => {
    vi.clearAllMocks();
    mocks.listSkills.mockResolvedValue({ results: [] });
    mocks.fetchConnectors.mockResolvedValue({ results: [OAUTH_ROW] });
    mocks.getConnector.mockImplementation((id) =>
      Promise.resolve(id === "conn-new" ? NEW_DETAIL : OAUTH_DETAIL),
    );
    mocks.authenticateConnector.mockResolvedValue({
      authorization_url: AUTH_URL,
    });
    openSpy = vi.spyOn(window, "open").mockReturnValue(null);
  });

  afterEach(() => {
    openSpy.mockRestore();
  });

  it("shows a notice and Continue sign-in when Re-authenticate is blocked", async () => {
    fireEvent.click(await openOAuthConnector());

    expect(
      await screen.findByText(/browser blocked the sign-in window/i),
    ).toBeInTheDocument();
    expect(openSpy).toHaveBeenCalledTimes(1);

    // Continue reuses the url already issued, from its own click.
    fireEvent.click(screen.getByRole("button", { name: /continue sign-in/i }));

    expect(openSpy).toHaveBeenCalledTimes(2);
    expect(openSpy).toHaveBeenLastCalledWith(
      AUTH_URL,
      "falcon_oauth",
      POPUP_FEATURES,
    );
    // Another authenticate call would rotate the OAuth state.
    expect(mocks.authenticateConnector).toHaveBeenCalledTimes(1);
  });

  it("keeps the notice on the saved connector after saving a new OAuth connector", async () => {
    mocks.createConnector.mockResolvedValue({ result: NEW_DETAIL });

    renderPanel();
    fireEvent.click(await screen.findByText("Connectors"));
    fireEvent.click(await screen.findByTitle("Add connector"));
    fireEvent.change(await screen.findByPlaceholderText("Name"), {
      target: { value: "Acme" },
    });
    fireEvent.change(screen.getByPlaceholderText("Remote MCP server URL"), {
      target: { value: "https://mcp.acme.test/mcp" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));

    // The editor closes, and the notice is on the saved connector, not lost.
    expect(
      await screen.findByText(/browser blocked the sign-in window/i),
    ).toBeInTheDocument();
    expect(screen.queryByText("Add custom connector")).not.toBeInTheDocument();
    expect(mocks.authenticateConnector).toHaveBeenCalledWith("conn-new");

    fireEvent.click(screen.getByRole("button", { name: /continue sign-in/i }));

    expect(openSpy).toHaveBeenLastCalledWith(
      AUTH_URL,
      "falcon_oauth",
      POPUP_FEATURES,
    );
    expect(mocks.authenticateConnector).toHaveBeenCalledTimes(1);
  });

  it("offers recovery without saying blocked when the popup is closed early", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    fireEvent.click(await openOAuthConnector());
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));
    expect(
      screen.queryByRole("button", { name: /continue sign-in/i }),
    ).not.toBeInTheDocument();

    popup.closed = true;

    expect(
      await screen.findByText(
        /closed before sign-in finished/i,
        {},
        { timeout: 3000 },
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/blocked/i)).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /continue sign-in/i }),
    ).toBeInTheDocument();
  });

  it("drops the notice once the callback arrives", async () => {
    mocks.discoverConnectorTools.mockResolvedValue({});

    fireEvent.click(await openOAuthConnector());
    await screen.findByText(/browser blocked the sign-in window/i);

    await act(async () => {
      window.dispatchEvent(
        new MessageEvent("message", {
          data: { type: "falcon_oauth_callback", status: "success" },
        }),
      );
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    await waitFor(() =>
      expect(
        screen.queryByText(/browser blocked the sign-in window/i),
      ).not.toBeInTheDocument(),
    );
  });
});
