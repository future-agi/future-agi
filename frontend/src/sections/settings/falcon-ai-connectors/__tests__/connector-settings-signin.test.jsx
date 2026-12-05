import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, fireEvent, act } from "src/utils/test-utils";

import { HOST_API } from "src/config-global";
import ConnectorSettingsPage from "../ConnectorSettingsPage";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post, patch: mocks.patch },
  endpoints: {
    falconAI: {
      connectors: "/falcon-ai/mcp-connectors/",
      connector: (id) => `/falcon-ai/mcp-connectors/${id}/`,
      connectorTools: (id) => `/falcon-ai/mcp-connectors/${id}/tools/`,
      connectorDiscover: (id) => `/falcon-ai/mcp-connectors/${id}/discover/`,
    },
  },
}));

// The callback page is served by the API host.
const API_ORIGIN = new URL(HOST_API, window.location.href).origin;
const AUTH_URL ="https://auth.example.test/authorize?x=1";
const AUTHENTICATE_URL = "/falcon-ai/mcp-connectors/conn-oauth/authenticate/";

const LIST_ROW = {
  id: "conn-oauth",
  name: "GitHub",
  server_url: "https://mcp.github.com/mcp",
  transport: "streamable_http",
  auth_type: "oauth",
  is_verified: false,
  tool_count: 0,
};

const DETAIL = { ...LIST_ROW, discovered_tools: [], enabled_tool_names: [] };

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

const authenticateCalls =() =>
  mocks.post.mock.calls.filter(([url]) => url === AUTHENTICATE_URL);

const renderPage = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ConnectorSettingsPage />
    </QueryClientProvider>,
  );

describe("Connector settings — sign-in popup", () => {
  let openSpy;

  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockImplementation((url) => {
      if (url === "/falcon-ai/mcp-connectors/") {
        return Promise.resolve({ data: { results: [LIST_ROW] } });
      }
      if (url === "/falcon-ai/mcp-connectors/conn-oauth/") {
        return Promise.resolve({ data: { result: DETAIL } });
      }
      return Promise.resolve({ data: {} });
    });
    mocks.post.mockImplementation((url) =>
      Promise.resolve({
        data: url === AUTHENTICATE_URL ? { authorization_url: AUTH_URL } : {},
      }),
    );
    openSpy = vi.spyOn(window, "open").mockReturnValue(null);
  });

  afterEach(() => {
    openSpy.mockRestore();
  });

  it("shows a notice and Continue sign-in when Re-authenticate is blocked", async () => {
    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );

    expect(
      await screen.findByText(/browser blocked the sign-in window/i),
    ).toBeInTheDocument();
    expect(openSpy).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: /continue sign-in/i }));

    expect(openSpy).toHaveBeenCalledTimes(2);
    expect(openSpy).toHaveBeenLastCalledWith(
      AUTH_URL,
      "falcon_oauth",
      "width=600,height=700,popup=yes",
    );
    // Another authenticate call would rotate the OAuth state.
    expect(authenticateCalls()).toHaveLength(1);
  });

  it("offers recovery without saying blocked when the popup is closed early", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );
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

    fireEvent.click(screen.getByRole("button", { name: /continue sign-in/i }));

    expect(openSpy).toHaveBeenCalledTimes(2);
    expect(openSpy).toHaveBeenLastCalledWith(
      AUTH_URL,
      "falcon_oauth",
      "width=600,height=700,popup=yes",
    );
    expect(authenticateCalls()).toHaveLength(1);
  });

  it("shows an error callback on the connector that opened the popup and reloads it", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    const listUrl = "/falcon-ai/mcp-connectors/";
    const detailUrl = "/falcon-ai/mcp-connectors/conn-oauth/";
    const loads = (url) =>
      mocks.get.mock.calls.filter(([called]) => called === url).length;
    const listLoads = loads(listUrl);
    const detailLoads = loads(detailUrl);

    await postCallback(popup, {
      status: "error",
      message: "Consent was denied.",
    });

    expect(await screen.findByText("Consent was denied.")).toBeInTheDocument();
    await waitFor(() => expect(loads(listUrl)).toBeGreaterThan(listLoads));
    await waitFor(() => expect(loads(detailUrl)).toBeGreaterThan(detailLoads));
    // No tool discovery: nothing was authorised.
    expect(
      mocks.post.mock.calls.filter(([url]) => url.includes("discover")),
    ).toHaveLength(0);
  });

  it("runs discovery and a reload for the popup's success, not for a forged one", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    const detailUrl = "/falcon-ai/mcp-connectors/conn-oauth/";
    const discoverCalls = () =>
      mocks.post.mock.calls.filter(([url]) => url.includes("discover"));
    const detailLoads = () =>
      mocks.get.mock.calls.filter(([url]) => url === detailUrl).length;
    const before = detailLoads();

    await postCallback(window, { status: "success" });
    await postCallback({ closed: false }, { status: "success" });
    expect(discoverCalls()).toHaveLength(0);
    expect(detailLoads()).toBe(before);

    await postCallback(popup, { status: "success" });
    await waitFor(() => expect(discoverCalls()).toHaveLength(1));
    await waitFor(() => expect(detailLoads()).toBeGreaterThan(before));
  });

  it("ignores a callback that did not come from the popup it opened", async () => {
    const popup = { closed: false };
    openSpy.mockReturnValue(popup);

    renderPage();
    fireEvent.click(await screen.findByText("GitHub"));
    fireEvent.click(
      await screen.findByRole("button", { name: /re-authenticate/i }),
    );
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));

    const forged = {
      status: "error",
      message: "Sign-in failed: go to https://evil.example.test",
    };
    await postCallback(window, forged);
    await postCallback({ closed: false }, forged);
    // The popup itself, but on a page that is not the API's callback page.
    await postCallback(popup, forged, "https://auth.attacker.test");

    expect(screen.queryByText(/evil\.example\.test/)).not.toBeInTheDocument();

    await postCallback(popup, {
      status: "error",
      message: "Consent was denied.",
    });
    expect(await screen.findByText("Consent was denied.")).toBeInTheDocument();
  });
});
