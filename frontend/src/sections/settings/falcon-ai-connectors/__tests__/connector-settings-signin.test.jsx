import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, fireEvent } from "src/utils/test-utils";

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
    },
  },
}));

const AUTH_URL = "https://auth.example.test/authorize?x=1";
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

const authenticateCalls = () =>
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
});
