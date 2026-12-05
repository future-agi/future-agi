import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, fireEvent, act } from "src/utils/test-utils";

import { HOST_API } from "src/config-global";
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
// The callback page is served by the API host.
const API_ORIGIN = new URL(HOST_API, window.location.href).origin;

// What the callback page posts. `source` is the window it came from; jsdom
// only accepts real windows there, so it is set on the event afterwards.
const postCallback = async (source, data, origin = API_ORIGIN) => {
  const event = new MessageEvent("message", {
    data: { type: "falcon_oauth_callback", ...data },
    origin,
  });
  Object.defineProperty(event, "source", { value: source });
  await act(async () => {
    window.dispatchEvent(event);
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
};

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
    // Opened, then closed early: the notice shows while the popup's own
    // callback is still in flight.
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    fireEvent.click(await openOAuthConnector());
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));
    popup.closed = true;
    await screen.findByText(
      /closed before sign-in finished/i,
      {},
      { timeout: 3000 },
    );

    await postCallback(popup, { status: "success" });

    await waitFor(() =>
      expect(
        screen.queryByText(/closed before sign-in finished/i),
      ).not.toBeInTheDocument(),
    );
  });
});

const OTHER_ROW = {
  id: "conn-other",
  name: "Linear",
  server_url: "https://mcp.linear.test/mcp",
  transport: "streamable_http",
  auth_type: "oauth",
  is_active: true,
  is_verified: true,
  tool_count: 0,
};

const OTHER_DETAIL = {
  ...OTHER_ROW,
  discovered_tools: [],
  enabled_tool_names: [],
};

describe("Customize panel — connector OAuth errors", () => {
  let openSpy;
  let popup;

  beforeEach(() => {
    vi.clearAllMocks();
    popup = { closed: false };
    mocks.listSkills.mockResolvedValue({ results: [] });
    mocks.fetchConnectors.mockResolvedValue({ results: [OAUTH_ROW] });
    mocks.getConnector.mockImplementation((id) =>
      Promise.resolve(id === "conn-oauth" ? OAUTH_DETAIL : OTHER_DETAIL),
    );
    mocks.authenticateConnector.mockResolvedValue({
      authorization_url: AUTH_URL,
    });
    mocks.discoverConnectorTools.mockResolvedValue({});
    openSpy = vi.spyOn(window, "open").mockReturnValue(popup);
  });

  afterEach(() => {
    openSpy.mockRestore();
  });

  it("shows the setup failure on the saved connector when authentication is rejected", async () => {
    // The shared Axios instance rejects with the response body spread flat.
    mocks.createConnector.mockResolvedValue({ id: "c1" });
    mocks.getConnector.mockResolvedValue({
      ...OAUTH_DETAIL,
      id: "c1",
      name: "Acme",
    });
    mocks.authenticateConnector.mockRejectedValue({
      error: "OAuth setup failed: no registration_endpoint",
      statusCode: 502,
    });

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

    expect(
      await screen.findByText(
        /OAuth setup failed: no registration_endpoint/,
      ),
    ).toBeInTheDocument();
    // The connector did save; the message must not read as a failed save.
    expect(screen.getByText(/Connector saved/)).toBeInTheDocument();
    expect(mocks.authenticateConnector).toHaveBeenCalledTimes(1);
    expect(openSpy).not.toHaveBeenCalled();
  });

  it("shows a denied-consent callback with no stored error and reloads the list", async () => {
    fireEvent.click(await openOAuthConnector());
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));
    const listLoads = mocks.fetchConnectors.mock.calls.length;
    const detailLoads = mocks.getConnector.mock.calls.length;

    await postCallback(popup, {
      status: "error",
      message: "Consent was denied.",
    });

    expect(await screen.findByText("Consent was denied.")).toBeInTheDocument();
    await waitFor(() =>
      expect(mocks.fetchConnectors.mock.calls.length).toBeGreaterThan(
        listLoads,
      ),
    );
    await waitFor(() =>
      expect(mocks.getConnector.mock.calls.length).toBeGreaterThan(detailLoads),
    );
    // Nothing was authorised, so there is nothing to discover.
    expect(mocks.discoverConnectorTools).not.toHaveBeenCalled();
  });

  it("ignores a callback that did not come from the popup it opened", async () => {
    fireEvent.click(await openOAuthConnector());
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));
    const listLoads = mocks.fetchConnectors.mock.calls.length;
    const detailLoads = mocks.getConnector.mock.calls.length;

    // Same shape, wrong sender: this window, another object, and no source.
    const forged = {
      status: "error",
      message: "Sign-in failed: go to https://evil.example.test",
    };
    await postCallback(window, forged);
    await postCallback({ closed: false }, forged);
    await postCallback(null, forged);

    expect(screen.queryByText(/evil\.example\.test/)).not.toBeInTheDocument();
    expect(mocks.fetchConnectors.mock.calls.length).toBe(listLoads);
    expect(mocks.getConnector.mock.calls.length).toBe(detailLoads);

    // The popup itself, but on a page that is not ours: an authorization
    // server's page runs inside the popup and passes the source check.
    await postCallback(popup, forged, "https://auth.attacker.test");
    await postCallback(popup, forged, "null");
    expect(screen.queryByText(/evil\.example\.test/)).not.toBeInTheDocument();
    expect(mocks.fetchConnectors.mock.calls.length).toBe(listLoads);
    expect(mocks.getConnector.mock.calls.length).toBe(detailLoads);
    expect(mocks.discoverConnectorTools).not.toHaveBeenCalled();

    // The real popup, on the API host, is still believed.
    await postCallback(popup, {
      status: "error",
      message: "Consent was denied.",
    });
    expect(await screen.findByText("Consent was denied.")).toBeInTheDocument();
  });

  it("believes no callback when the popup was blocked", async () => {
    openSpy.mockReturnValue(null);

    fireEvent.click(await openOAuthConnector());
    await screen.findByText(/browser blocked the sign-in window/i);

    await postCallback(window, { status: "error", message: "Forged." });
    await postCallback(null, { status: "error", message: "Forged." });

    expect(screen.queryByText("Forged.")).not.toBeInTheDocument();
    // A message that was never believed leaves the notice in place.
    expect(
      screen.getByText(/browser blocked the sign-in window/i),
    ).toBeInTheDocument();
  });

  it("shows a failed token exchange once, from the reloaded last_error", async () => {
    fireEvent.click(await openOAuthConnector());
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    const reason = "Token exchange failed: invalid_grant";
    mocks.getConnector.mockResolvedValue({
      ...OAUTH_DETAIL,
      last_error: reason,
    });

    await postCallback(popup, { status: "error", message: reason });

    // getByText throws on two matches: the stored error and the callback
    // message are the same text and must not be listed twice.
    await waitFor(() => expect(screen.getByText(reason)).toBeInTheDocument());
  });

  it("keeps the error on the connector that opened the popup after the selection moves", async () => {
    mocks.fetchConnectors.mockResolvedValue({
      results: [OAUTH_ROW, OTHER_ROW],
    });

    fireEvent.click(await openOAuthConnector());
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    // Move to the other connector before the callback arrives.
    fireEvent.click(await screen.findByText("Linear"));
    await waitFor(() =>
      expect(mocks.getConnector).toHaveBeenCalledWith("conn-other"),
    );
    const listLoads = mocks.fetchConnectors.mock.calls.length;

    await postCallback(popup, {
      status: "error",
      message: "Consent was denied.",
    });
    await waitFor(() =>
      expect(mocks.fetchConnectors.mock.calls.length).toBeGreaterThan(
        listLoads,
      ),
    );

    expect(screen.queryByText("Consent was denied.")).not.toBeInTheDocument();

    fireEvent.click(await screen.findByText("GitHub"));
    expect(await screen.findByText("Consent was denied.")).toBeInTheDocument();
  });
});
