import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, fireEvent, act } from "src/utils/test-utils";

import ConnectorSettingsPage from "../ConnectorSettingsPage";

// Mocked at the transport layer, as in the tool-permission tests, so the real
// request helpers run and every request they make is visible here.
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

const LIST_URL = "/falcon-ai/mcp-connectors/";
const DETAIL_URL_A = "/falcon-ai/mcp-connectors/conn-a/";
const AUTH_URL_A = "/falcon-ai/mcp-connectors/conn-a/authenticate/";

// A: goes through OAuth. B: one of its two tools is denied.
const ROW_A = {
  id: "conn-a",
  name: "Tracker",
  server_url: "https://mcp.tracker.example/mcp",
  transport: "streamable_http",
  auth_type: "oauth",
  is_verified: true,
  tool_count: 1,
};

const DETAIL_A = {
  ...ROW_A,
  discovered_tools: [{ name: "list_items", description: "List items." }],
  enabled_tool_names: ["list_items"],
};

const ROW_B = {
  id: "conn-b",
  name: "Helpdesk",
  server_url: "https://mcp.helpdesk.example/mcp",
  transport: "streamable_http",
  auth_type: "api_key",
  is_verified: true,
  tool_count: 2,
};

const DETAIL_B = {
  ...ROW_B,
  discovered_tools: [
    { name: "lookup", description: "Look a record up." },
    { name: "create_ticket", description: "Open a ticket." },
  ],
  enabled_tool_names: ["lookup"],
};

const DETAILS = {
  [DETAIL_URL_A]: DETAIL_A,
  "/falcon-ai/mcp-connectors/conn-b/": DETAIL_B,
};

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

const callsTo = (fn, url) => fn.mock.calls.filter(([u]) => u === url).length;

// jsdom cannot construct a MessageEvent with a stand-in window as its source,
// so the source is set on the event directly.
const deliver = async (source, data, origin = window.location.origin) => {
  await act(async () => {
    const event = new MessageEvent("message", { data, origin });
    Object.defineProperty(event, "source", { value: source });
    window.dispatchEvent(event);
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
};

const callback = (connectorId, status = "success") => ({
  type: "falcon_oauth_callback",
  status,
  message: "Connected successfully",
  connector_id: connectorId,
});

describe("Connector settings — OAuth popup", () => {
  let popup;
  let openSpy;

  // Opens A's consent popup from its Re-authenticate button.
  const startOAuthForA = async () => {
    renderPage();
    fireEvent.click(await screen.findByText("Tracker"));
    await screen.findByText("list_items");

    fireEvent.click(screen.getByRole("button", { name: /re-authenticate/i }));
    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));
    expect(mocks.post).toHaveBeenCalledWith(AUTH_URL_A);
  };

  beforeEach(() => {
    vi.clearAllMocks();
    popup = { closed: false };
    openSpy = vi.spyOn(window, "open").mockReturnValue(popup);
    mocks.get.mockImplementation((url) => {
      if (url === LIST_URL) {
        return Promise.resolve({ data: { results: [ROW_A, ROW_B] } });
      }
      if (DETAILS[url]) {
        return Promise.resolve({ data: { result: DETAILS[url] } });
      }
      return Promise.resolve({ data: {} });
    });
    mocks.post.mockImplementation((url) => {
      if (url === AUTH_URL_A) {
        return Promise.resolve({
          data: { authorization_url: "https://auth.tracker.example/authorize" },
        });
      }
      return Promise.resolve({ data: {} });
    });
    mocks.patch.mockResolvedValue({ data: {} });
  });

  afterEach(() => {
    openSpy.mockRestore();
  });

  it("leaves another selected connector alone when A's flow completes", async () => {
    await startOAuthForA();

    // Switch to B while A's popup is still open.
    fireEvent.click(await screen.findByText("Helpdesk"));
    await screen.findByText("lookup");
    const listLoads = callsTo(mocks.get, LIST_URL);

    await deliver(popup, callback("conn-a"));

    await waitFor(() =>
      expect(callsTo(mocks.get, LIST_URL)).toBeGreaterThan(listLoads),
    );
    // No discovery at all, and nothing written for B.
    expect(mocks.post).toHaveBeenCalledTimes(1);
    expect(mocks.patch).not.toHaveBeenCalled();
    const [lookup, createTicket] = screen.getAllByRole("checkbox");
    expect(lookup).toBeChecked();
    expect(createTicket).not.toBeChecked();
  });

  it("refreshes A without a second discovery when A is still shown", async () => {
    await startOAuthForA();
    const detailLoads = callsTo(mocks.get, DETAIL_URL_A);

    await deliver(popup, callback("conn-a"));

    await waitFor(() =>
      expect(callsTo(mocks.get, DETAIL_URL_A)).toBeGreaterThan(detailLoads),
    );
    expect(mocks.post).toHaveBeenCalledTimes(1);
    expect(await screen.findByText("list_items")).toBeInTheDocument();
  });

  it("ignores a callback message from an unrelated window", async () => {
    await startOAuthForA();
    const loads = mocks.get.mock.calls.length;

    await deliver({ closed: false }, callback("conn-a"));
    await deliver(window, callback("conn-a"));

    expect(mocks.post).toHaveBeenCalledTimes(1);
    expect(mocks.get).toHaveBeenCalledTimes(loads);
  });

  it("ignores a popup message for another connector or from another origin", async () => {
    await startOAuthForA();
    const loads = mocks.get.mock.calls.length;

    await deliver(popup, callback("conn-b"));
    await deliver(popup, callback("conn-a"), "https://elsewhere.example");

    expect(mocks.post).toHaveBeenCalledTimes(1);
    expect(mocks.get).toHaveBeenCalledTimes(loads);
  });
});
