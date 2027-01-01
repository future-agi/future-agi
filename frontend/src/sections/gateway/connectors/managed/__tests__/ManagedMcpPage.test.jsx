import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";

import ManagedMcpPage from "../ManagedMcpPage";
import { PERSONAL_TOOL_RUN_NOTE, postureMeta } from "../managedMcpHelpers";

const { api, org, snackbars, browser } = vi.hoisted(() => ({
  api: {
    managed: null,
    managedError: null,
    catalog: { results: [] },
    ownRows: [],
    post: null,
    del: null,
  },
  org: { level: 8, id: "org-managed" },
  snackbars: [],
  browser: { opened: [] },
}));

vi.mock("../../connect-flow", async (importOriginal) => ({
  ...(await importOriginal()),
  openSignIn: (url) => browser.opened.push(url),
}));

vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: { version: 5, mcp: { enabled: true, client_oauth_enabled: true } },
      isError: false,
      isPending: false,
    }),
  }),
);

vi.mock("src/utils/axios", () => ({
  default: {
    get: async (url) => {
      if (url.includes("/managed/")) {
        if (api.managedError) throw api.managedError;
        return { data: api.managed };
      }
      if (url === "/agentcc/mcp/connect/") {
        return { data: { result: { connections: api.ownRows } } };
      }
      return { data: api.catalog };
    },
    post: (...args) => api.post(...args),
    delete: (...args) => api.del(...args),
  },
  endpoints: {
    gateway: {
      connectorCatalog: "/agentcc/connectors/catalog/",
      connectorAdd: (appId) => `/agentcc/connectors/apps/${appId}/add/`,
      connectorVirtualBundles: "/agentcc/connectors/virtual-bundles/",
      mcpConnections: "/agentcc/mcp/connect/",
    },
  },
}));

vi.mock("src/sections/gateway/context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gw-1",
    gateway: { baseUrl: "https://gw.example.test" },
    hosted: true,
    deploymentModeConfirmed: true,
  }),
}));

vi.mock("src/sections/gateway/mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: {
      enabled: true,
      features: {
        catalog: true,
        credential_vault: true,
        virtual_servers: true,
        upstream_oauth: true,
        client_oauth: true,
        k2_apps: true,
      },
    },
    isPending: false,
    isError: false,
  }),
  useMCPTools: () => ({ data: [], isPending: false, isError: false }),
  useTestMCPTool: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({
  enqueueSnackbar: (message, options) => snackbars.push({ message, options }),
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useAuthContext: () => ({ user: { id: "viewer-1" } }),
  useSafeAuthContext: () => ({
    authenticated: true,
    user: { id: "viewer-1" },
  }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: org.level,
    currentOrganizationId: org.id,
  }),
}));

function gmailManagedPayload(overrides = {}) {
  return {
    status: true,
    result: {
      app: {
        id: "gmail",
        name: "Gmail",
        vendor: "Google",
        icon_url: "",
        description: "Read, search and send emails in Gmail.",
      },
      posture: "platform_oauth",
      server_id: "gmail",
      provider_id: "futureagi-rest",
      endpoint: {
        url: "https://gw.example.test/mcp/v/gmail",
        slug: "gmail",
        virtual_server_id: "vs_gmail",
        client_oauth_enabled: true,
      },
      connection: {
        state: "connected",
        scope: "personal",
        account_label: "nikhil@futureagi.com",
        connected_at: "2026-12-29T18:00:00Z",
        can_reconnect: true,
        can_disconnect: true,
      },
      requested_scopes: [
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.send",
      ],
      tools: [
        {
          name: "list_messages",
          title: "List messages",
          description: "Search and list inbox messages.",
          access: "allow",
        },
        {
          name: "send_message",
          title: "Send message",
          description: "Send an email from your Gmail account.",
          access: "ask",
        },
        {
          name: "trash_thread",
          title: "Trash thread",
          description: "Move an email thread to trash.",
          access: "deny",
        },
      ],
      gateway_synced: true,
      ...overrides,
    },
  };
}

function renderManaged(appId = "gmail") {
  window.history.replaceState({}, "", `/dashboard/gateway/connectors/${appId}`);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <Routes>
          <Route
            path="/dashboard/gateway/connectors"
            element={<div data-testid="connectors-catalog-stub">Catalog</div>}
          />
          <Route
            path="/dashboard/gateway/connectors/:appId"
            element={<ManagedMcpPage />}
          />
        </Routes>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

beforeEach(() => {
  org.level = 8;
  org.id = "org-managed";
  snackbars.length = 0;
  browser.opened.length = 0;
  api.managedError = null;
  api.managed = gmailManagedPayload();
  api.catalog = { results: [] };
  api.ownRows = [];
  api.post = vi.fn();
  api.del = vi.fn();
});

describe("Dedicated Managed by Future AGI MCP Page", () => {
  it("maps all 6 backend postures to the exact trust posture badges", () => {
    expect(postureMeta("platform_key").label).toBe("Managed by Future AGI");
    expect(postureMeta("platform_oauth").label).toBe("Managed by Future AGI");
    expect(postureMeta("dcr").label).toBe("Served through Future AGI");
    expect(postureMeta("no_auth").label).toBe("Served through Future AGI");
    expect(postureMeta("org_oauth").label).toBe(
      "Your credentials, served through Future AGI",
    );
    expect(postureMeta("api_key").label).toBe(
      "Your credentials, served through Future AGI",
    );
  });

  it("renders Gmail MCP with Managed by Future AGI badge, per-app /mcp/v/gmail endpoint, all 8 client tabs, tool policies, and personal note", async () => {
    const user = userEvent.setup();
    renderManaged("gmail");

    expect(await screen.findByTestId("managed-mcp-title")).toHaveTextContent(
      "Gmail MCP",
    );
    expect(screen.getByTestId("managed-mcp-posture-badge")).toHaveTextContent(
      "Managed by Future AGI",
    );

    // Endpoint card
    const endpointCard = screen.getByTestId("managed-mcp-endpoint-card");
    expect(endpointCard).toHaveTextContent("Your Gmail MCP endpoint");
    expect(endpointCard).toHaveTextContent(
      "Only Gmail's tools are served here.",
    );
    expect(
      within(endpointCard).getByTestId("managed-mcp-endpoint-url"),
    ).toHaveTextContent("https://gw.example.test/mcp/v/gmail");

    await user.click(
      within(endpointCard).getByTestId("managed-mcp-copy-url-btn"),
    );
    expect(await navigator.clipboard.readText()).toBe(
      "https://gw.example.test/mcp/v/gmail",
    );

    // Every client install tab targets /mcp/v/gmail via clientInstalls()
    for (const tabId of [
      "claude",
      "claude-code",
      "codex",
      "chatgpt",
      "cursor",
      "vscode",
      "windsurf",
      "omega",
      "json",
    ]) {
      const tab = screen.getByTestId(`managed-install-tab-${tabId}`);
      await user.click(tab);
      expect(screen.getByTestId("managed-install-snippet")).toHaveTextContent(
        "https://gw.example.test/mcp/v/gmail",
      );
    }

    // The JSON tab, last above, copies as JSON alone.
    expect(
      JSON.parse(screen.getByTestId("managed-install-snippet").textContent),
    ).toHaveProperty("mcpServers.gmail.url");

    // Cursor exposes its deep-link install button
    await user.click(screen.getByTestId("managed-install-tab-cursor"));
    expect(
      screen.getByTestId("managed-install-deeplink-cursor"),
    ).toHaveAttribute("href", expect.stringContaining("cursor://"));

    // Tools panel with real allow / ask / deny badges
    expect(
      screen.getByTestId("managed-tool-access-list_messages"),
    ).toHaveTextContent("Allow");
    expect(
      screen.getByTestId("managed-tool-access-send_message"),
    ).toHaveTextContent("Ask approval");
    expect(
      screen.getByTestId("managed-tool-access-trash_thread"),
    ).toHaveTextContent("Deny");

    // Personal account displays the exact shared-account test-run note
    expect(screen.getByTestId("managed-personal-tools-note")).toHaveTextContent(
      PERSONAL_TOOL_RUN_NOTE,
    );

    // Requested scopes rendered on account card
    expect(screen.getByTestId("managed-requested-scopes")).toHaveTextContent(
      "https://www.googleapis.com/auth/gmail.send",
    );
  });

  it("renders Tavily platform_key Managed MCP with TryTool for shared workspace account", async () => {
    api.managed = {
      status: true,
      result: {
        app: {
          id: "tavily",
          name: "Tavily",
          vendor: "Tavily",
          icon_url: "",
          description: "Real-time web search built for AI agents.",
        },
        posture: "platform_key",
        server_id: "tavily",
        provider_id: "tavily-managed",
        endpoint: {
          url: "https://gw.example.test/mcp/v/tavily",
          slug: "tavily",
          virtual_server_id: "vs_tavily",
          client_oauth_enabled: true,
        },
        connection: {
          state: "connected",
          scope: "workspace",
          account_label: null,
          connected_at: "2026-12-29T18:00:00Z",
          can_reconnect: false,
          can_disconnect: true,
        },
        requested_scopes: [],
        tools: [
          {
            name: "search",
            title: "Web Search",
            description: "Search the web with Tavily.",
            access: "allow",
          },
        ],
        gateway_synced: true,
      },
    };
    api.catalog = {
      results: [
        {
          id: "tavily",
          name: "Tavily",
          providers: [
            {
              id: "tavily-managed",
              credential: { kind: "managed_vendor", mode: "none" },
            },
          ],
          servers: [
            {
              server_id: "tavily",
              provider: "tavily-managed",
              credential_mode: "none",
              connection_scope: "workspace",
              enabled: true,
              connected: true,
              tools: [{ name: "search", access: "allowed" }],
            },
          ],
        },
      ],
    };

    renderManaged("tavily");

    expect(await screen.findByTestId("managed-mcp-title")).toHaveTextContent(
      "Tavily MCP",
    );
    expect(screen.getByTestId("managed-mcp-posture-badge")).toHaveTextContent(
      "Managed by Future AGI",
    );
    expect(screen.queryByTestId("managed-personal-tools-note")).toBeNull();
    expect(
      await screen.findByTestId("managed-try-tool-container"),
    ).toBeVisible();
  });

  it("shows 'Saved, waiting for gateway' honestly when gateway_synced is false", async () => {
    api.managed = gmailManagedPayload({
      gateway_synced: false,
      connection: {
        state: "not_synced",
        scope: "personal",
        account_label: "nikhil@futureagi.com",
        connected_at: null,
        can_reconnect: true,
        can_disconnect: true,
      },
    });

    renderManaged("gmail");

    expect(
      await screen.findByTestId("managed-mcp-connection-status"),
    ).toHaveTextContent("Saved, waiting for gateway");
    expect(
      screen.getByTestId("managed-mcp-gateway-unsynced-alert"),
    ).toHaveTextContent("Saved, waiting for gateway");
  });

  it("shows honest client-OAuth disabled notice on Claude & ChatGPT tabs when client_oauth_enabled is false", async () => {
    api.managed = gmailManagedPayload({
      endpoint: {
        url: "https://gw.example.test/mcp/v/gmail",
        slug: "gmail",
        virtual_server_id: "vs_gmail",
        client_oauth_enabled: false,
      },
    });

    const user = userEvent.setup();
    renderManaged("gmail");

    await screen.findByTestId("managed-mcp-title");
    await user.click(screen.getByTestId("managed-install-tab-claude"));
    expect(
      screen.getByTestId("managed-install-oauth-off-alert"),
    ).toHaveTextContent("Client OAuth is off");

    await user.click(screen.getByTestId("managed-install-tab-chatgpt"));
    expect(
      screen.getByTestId("managed-install-oauth-off-alert"),
    ).toHaveTextContent("Client OAuth is off");
  });

  it("shows Branded Redirect Overlay on Reconnect and handles 404 not_connected cleanly", async () => {
    api.post.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          status: "redirect",
          mode: "oauth_platform",
          app_id: "gmail",
          provider_id: "futureagi-rest",
          server_id: "gmail",
          scope: "personal",
          authorize_url: "https://accounts.google.com/o/oauth2/v2/auth?r=1",
        },
      },
    });

    const user = userEvent.setup();
    renderManaged("gmail");

    await user.click(
      await screen.findByTestId("managed-account-reconnect-btn"),
    );
    expect(
      await screen.findByTestId("oauth-redirect-overlay"),
    ).toHaveTextContent("Taking you to Gmail to approve access.");
    expect(browser.opened).toEqual([
      "https://accounts.google.com/o/oauth2/v2/auth?r=1",
    ]);
  });

  it("renders a clean not-connected state on 404 not_connected", async () => {
    api.managedError = {
      statusCode: 404,
      code: "not_connected",
      response: {
        status: 404,
        data: { status: false, code: "not_connected" },
      },
    };

    renderManaged("linear");

    expect(
      await screen.findByTestId("managed-mcp-not-connected"),
    ).toHaveTextContent("linear is not connected yet");
  });
});
