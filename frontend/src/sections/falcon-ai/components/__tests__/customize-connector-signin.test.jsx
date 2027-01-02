import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  render,
  screen,
  waitFor,
  fireEvent,
  act,
  within,
} from "src/utils/test-utils";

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
// Every attempt opens a window of its own name.
const POPUP_NAME = expect.stringMatching(/^falcon_oauth_[a-z0-9]+_\d+$/);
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

// The callback's text sits under this label, apart from the app's sentence.
const SIGN_IN_SERVER = /^Message from the connector's sign-in server:$/;
const DID_NOT_COMPLETE = "Sign-in did not complete.";

// Finds `text` under the sign-in server's label, in the same alert as the
// app's own sentence but outside the labelled box that holds the text.
const findServerMessage = async (text) => {
  const box = await screen.findByRole("group", { name: SIGN_IN_SERVER });
  expect(within(box).getByText(text)).toBeInTheDocument();
  expect(within(box).queryByText(DID_NOT_COMPLETE)).not.toBeInTheDocument();
  const alert = box.closest('[role="alert"]');
  expect(alert).not.toBeNull();
  expect(within(alert).getByText(DID_NOT_COMPLETE)).toBeInTheDocument();
  return box;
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
      POPUP_NAME,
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
      POPUP_NAME,
      POPUP_FEATURES,
    );
    expect(mocks.authenticateConnector).toHaveBeenCalledTimes(1);
  });

  it("says a refused sign-in address on the saved connector after saving", async () => {
    mocks.createConnector.mockResolvedValue({ result: NEW_DETAIL });
    // Only an https authorization page is opened.
    mocks.authenticateConnector.mockResolvedValue({
      authorization_url: "http://auth.example.test/authorize?x=1",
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

    // The editor has closed, so the message is on the saved connector.
    expect(
      await screen.findByText(
        "The connector's sign-in address is not allowed.",
      ),
    ).toBeInTheDocument();
    // The app's own message: nothing is labelled as the sign-in server's.
    expect(
      screen.queryByRole("group", { name: SIGN_IN_SERVER }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("Add custom connector")).not.toBeInTheDocument();
    expect(openSpy).not.toHaveBeenCalled();
  });

  it("shows the record authentication returns after saving a connector without OAuth", async () => {
    // Without OAuth, authenticate tests the connection and returns the
    // updated record, not an authorization url.
    const pending = { ...NEW_DETAIL, auth_type: "none" };
    const verified = {
      ...pending,
      is_verified: true,
      discovered_tools: [{ name: "search_docs", description: "Search." }],
      enabled_tool_names: ["search_docs"],
    };
    mocks.createConnector.mockResolvedValue({ result: pending });
    mocks.getConnector.mockResolvedValue(pending);
    let finishAuth;
    mocks.authenticateConnector.mockReturnValue(
      new Promise((resolve) => {
        finishAuth = resolve;
      }),
    );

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

    // The detail read the save started lands first, from before
    // authentication: pending, no tools.
    await waitFor(() =>
      expect(mocks.getConnector).toHaveBeenCalledWith("conn-new"),
    );
    expect(
      await screen.findByText(/No tools discovered yet/i),
    ).toBeInTheDocument();
    expect(screen.getByText("Pending")).toBeInTheDocument();
    await waitFor(() => expect(mocks.authenticateConnector).toHaveBeenCalled());

    await act(async () => {
      finishAuth({
        status: true,
        result: verified,
        message: "Connected successfully",
      });
    });

    expect(await screen.findByText("search_docs")).toBeInTheDocument();
    expect(screen.getByText("Connected")).toBeInTheDocument();
    expect(
      screen.queryByText(/No tools discovered yet/i),
    ).not.toBeInTheDocument();
    expect(openSpy).not.toHaveBeenCalled();
  });

  it("offers a fresh sign-in when the popup closes without reporting back", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    fireEvent.click(await openOAuthConnector());
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));
    expect(
      screen.queryByRole("button", { name: /sign in again/i }),
    ).not.toBeInTheDocument();

    // The connector is read again first; a failed exchange is stored on it.
    mocks.getConnector.mockResolvedValue({
      ...OAUTH_DETAIL,
      last_error: "invalid_grant",
    });
    popup.closed = true;

    expect(
      await screen.findByText(
        /sign-in did not report back/i,
        {},
        { timeout: 3000 },
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/blocked/i)).not.toBeInTheDocument();
    expect(await screen.findByText("invalid_grant")).toBeInTheDocument();

    // The first url may have been used, so a new one is asked for.
    const freshUrl = "https://auth.example.test/authorize?x=2";
    mocks.authenticateConnector.mockResolvedValue({
      authorization_url: freshUrl,
    });
    openSpy.mockReturnValue({ closed: false });
    fireEvent.click(screen.getByRole("button", { name: /sign in again/i }));

    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(2));
    expect(openSpy).toHaveBeenLastCalledWith(
      freshUrl,
      POPUP_NAME,
      POPUP_FEATURES,
    );
    expect(mocks.authenticateConnector).toHaveBeenCalledTimes(2);
    await waitFor(() =>
      expect(
        screen.queryByText(/sign-in did not report back/i),
      ).not.toBeInTheDocument(),
    );
  });

  it("treats a popup that signed in but never reported back as signed in", async () => {
    mocks.discoverConnectorTools.mockResolvedValue({});
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    fireEvent.click(await openOAuthConnector());
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    // The callback page signed the connector in, but its post never arrived:
    // a Cross-Origin-Opener-Policy cut window.opener, so the popup reads as
    // closed here and no message comes.
    mocks.getConnector.mockResolvedValue({
      ...OAUTH_DETAIL,
      is_verified: true,
      last_error: "",
    });
    popup.closed = true;

    await waitFor(
      () =>
        expect(mocks.discoverConnectorTools).toHaveBeenCalledWith(
          "conn-oauth",
        ),
      { timeout: 3000 },
    );
    expect(
      screen.queryByText(/sign-in did not report back/i),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /sign in again/i }),
    ).not.toBeInTheDocument();
  });

  it("drops the notice once the callback arrives", async () => {
    mocks.discoverConnectorTools.mockResolvedValue({});
    // Read as closed with no callback: the notice shows while the popup's
    // own callback is still in flight.
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    fireEvent.click(await openOAuthConnector());
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));
    popup.closed = true;
    await screen.findByText(
      /sign-in did not report back/i,
      {},
      { timeout: 3000 },
    );

    await postCallback(popup, { status: "success" });

    await waitFor(() =>
      expect(
        screen.queryByText(/sign-in did not report back/i),
      ).not.toBeInTheDocument(),
    );
    await waitFor(() =>
      expect(mocks.discoverConnectorTools).toHaveBeenCalledWith("conn-oauth"),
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
    // The app's own message: nothing is labelled as the sign-in server's.
    expect(
      screen.queryByRole("group", { name: SIGN_IN_SERVER }),
    ).not.toBeInTheDocument();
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

    await findServerMessage("Consent was denied.");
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
    await findServerMessage("Consent was denied.");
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

    // As the backend sends them: it stores the bare reason as last_error and
    // the callback page posts it with a prefix.
    const stored = "invalid_grant";
    const posted = `Token exchange failed: ${stored}`;
    mocks.getConnector.mockResolvedValue({
      ...OAUTH_DETAIL,
      last_error: stored,
    });

    await postCallback(popup, { status: "error", message: posted });

    // The reload lands with the stored reason...
    expect(await screen.findByText(stored)).toBeInTheDocument();
    // ...and the callback's copy of it is not listed as a second error.
    expect(screen.queryByText(posted)).not.toBeInTheDocument();
    expect(screen.getAllByText(/invalid_grant/)).toHaveLength(1);
    expect(
      screen.queryByRole("group", { name: SIGN_IN_SERVER }),
    ).not.toBeInTheDocument();
  });

  it("keeps the stored reason once when the callback cut it short", async () => {
    fireEvent.click(await openOAuthConnector());
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    // The callback page keeps 300 characters, the stored error 500.
    const stored = `invalid_grant: ${"x".repeat(400)}`;
    const posted = `Token exchange failed: ${stored}`.slice(0, 300);
    mocks.getConnector.mockResolvedValue({
      ...OAUTH_DETAIL,
      last_error: stored,
    });

    await postCallback(popup, { status: "error", message: posted });

    expect(await screen.findByText(stored)).toBeInTheDocument();
    expect(screen.queryByText(posted)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("group", { name: SIGN_IN_SERVER }),
    ).not.toBeInTheDocument();
  });

  it("keeps what the user typed when an error callback arrives under the editor", async () => {
    fireEvent.click(await openOAuthConnector());
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(await screen.findByPlaceholderText("Name"), {
      target: { value: "GitHub (work)" },
    });
    // A reload returns a new record object, as a real fetch does; replacing
    // the record under the editor is what would reset the form.
    mocks.getConnector.mockImplementation(() =>
      Promise.resolve({ ...OAUTH_DETAIL }),
    );
    const detailLoads = mocks.getConnector.mock.calls.length;

    await postCallback(popup, {
      status: "error",
      message: "Consent was denied.",
    });
    await waitFor(() =>
      expect(mocks.getConnector.mock.calls.length).toBeGreaterThan(detailLoads),
    );
    // Let the reload's response land.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(screen.getByPlaceholderText("Name")).toHaveValue("GitHub (work)");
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
    await findServerMessage("Consent was denied.");
  });

  it("shows the sign-in server's text as plain text under its own label", async () => {
    fireEvent.click(await openOAuthConnector());
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    // Markup and an address arrive as the server wrote them.
    const remote =
      '<a href="https://evil.example.test">Reset your password</a> at https://evil.example.test';
    await postCallback(popup, { status: "error", message: remote });

    const box = await findServerMessage(remote);
    const alert = box.closest('[role="alert"]');
    expect(within(alert).queryByRole("link")).not.toBeInTheDocument();
    expect(
      within(alert).queryByText("Reset your password"),
    ).not.toBeInTheDocument();
  });

  it("shows no text from an error that arrives after the popup's success", async () => {
    fireEvent.click(await openOAuthConnector());
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));
    const detailLoads = mocks.getConnector.mock.calls.length;

    await postCallback(popup, { status: "success" });
    await waitFor(() =>
      expect(mocks.discoverConnectorTools).toHaveBeenCalledWith("conn-oauth"),
    );
    // The success path ends by reading the connector again.
    await waitFor(() =>
      expect(mocks.getConnector.mock.calls.length).toBeGreaterThan(detailLoads),
    );
    const listLoads = mocks.fetchConnectors.mock.calls.length;

    await postCallback(popup, {
      status: "error",
      message: "Sign in again at https://evil.example.test",
    });

    expect(screen.queryByText(/evil\.example\.test/)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("group", { name: SIGN_IN_SERVER }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(DID_NOT_COMPLETE)).not.toBeInTheDocument();
    // Not believed at all: nothing was reloaded for it.
    expect(mocks.fetchConnectors.mock.calls.length).toBe(listLoads);
  });

  it("shows no text from an error that arrives after sign-in was said not to report back", async () => {
    fireEvent.click(await openOAuthConnector());
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    popup.closed = true;
    await screen.findByText(
      /sign-in did not report back/i,
      {},
      { timeout: 3000 },
    );

    await postCallback(popup, {
      status: "error",
      message: "Sign in again at https://evil.example.test",
    });

    // The late error still settles the attempt, in the app's own words...
    expect(await screen.findByText(DID_NOT_COMPLETE)).toBeInTheDocument();
    await waitFor(() =>
      expect(
        screen.queryByText(/sign-in did not report back/i),
      ).not.toBeInTheDocument(),
    );
    // ...and its text is not shown.
    expect(screen.queryByText(/evil\.example\.test/)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("group", { name: SIGN_IN_SERVER }),
    ).not.toBeInTheDocument();
  });
});


describe("Customize panel — connector advanced settings form", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.listSkills.mockResolvedValue({ results: [] });
    mocks.fetchConnectors.mockResolvedValue({ results: [OAUTH_ROW] });
    mocks.getConnector.mockResolvedValue(OAUTH_DETAIL);
    mocks.createConnector.mockResolvedValue({ result: NEW_DETAIL });
    mocks.updateConnector.mockResolvedValue({ result: OAUTH_DETAIL });
  });

  it("takes an OAuth client of the person's own on the Add connector form", async () => {
    renderPanel();
    fireEvent.click(await screen.findByText("Connectors"));
    fireEvent.click(await screen.findByTitle("Add connector"));
    fireEvent.click(await screen.findByText("Advanced settings"));

    expect(
      await screen.findByPlaceholderText("API Key / Bearer Token (optional)"),
    ).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/OAuth Client ID/i)).toHaveValue("");
    expect(screen.getByPlaceholderText(/OAuth Client Secret/i)).toHaveAttribute(
      "type",
      "password",
    );
  });

  it("shows the saved OAuth client ID and no secret on the Edit connector form", async () => {
    mocks.getConnector.mockResolvedValue({
      ...OAUTH_DETAIL,
      oauth_client_id: "client-123",
      has_oauth_client_secret: true,
    });
    await openOAuthConnector();
    fireEvent.click(await screen.findByRole("button", { name: /^edit$/i }));

    // Advanced settings are open when a client ID is saved.
    expect(await screen.findByPlaceholderText(/OAuth Client ID/i)).toHaveValue(
      "client-123",
    );
    expect(screen.getByPlaceholderText(/OAuth Client Secret/i)).toHaveValue("");
    expect(
      screen.getByPlaceholderText("API Key / Bearer Token (optional)"),
    ).toBeInTheDocument();
  });
});
