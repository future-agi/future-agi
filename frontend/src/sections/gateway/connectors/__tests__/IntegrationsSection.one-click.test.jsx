import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "src/utils/test-utils";

import IntegrationsSection from "../IntegrationsSection";
import { buildUniversalClientSnippet } from "../components/universalMcpExposure";
import { spendSignInResume } from "../signin-result";

const { api, org, snackbars, browser } = vi.hoisted(() => ({
  api: { catalog: null, post: null, ownRows: [] },
  org: { level: 8, id: "org-1click" },
  snackbars: [],
  browser: { opened: [] },
}));

vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: { version: 4, mcp: { enabled: true } },
      isError: false,
      isPending: false,
    }),
  }),
);

vi.mock("../connect-flow", async (importOriginal) => ({
  ...(await importOriginal()),
  openSignIn: (url) => browser.opened.push(url),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: async (url) => {
      if (url === "/agentcc/mcp/connect/") {
        return { data: { result: { connections: api.ownRows } } };
      }
      if (url.endsWith("/oauth/")) {
        return {
          data: {
            result: {
              configured: false,
              mode: "per_user",
              registration: "dcr",
              redirect_uri:
                "https://api.example.test/agentcc/mcp/connect/callback/",
            },
          },
        };
      }
      return { data: api.catalog };
    },
    post: (...args) => api.post(...args),
    delete: vi.fn(),
  },
  endpoints: {
    gateway: {
      connectorCatalog: "/agentcc/connectors/catalog/",
      connectorAdd: (appId) => `/agentcc/connectors/apps/${appId}/add/`,
      connectorOAuthClients: "/agentcc/connectors/oauth-clients/",
      mcpCredentials: "/agentcc/mcp/credentials/",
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
      gateway_tools_enabled: true,
      features: {
        catalog: true,
        credential_vault: true,
        virtual_servers: true,
        upstream_oauth: true,
        connector_oauth_callback_v2: true,
        client_oauth: true,
        managed_connectors: true,
        k2_apps: true,
      },
    },
    isPending: false,
    isError: false,
  }),
}));

vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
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

function buildOneClickCatalog() {
  return {
    count: 6,
    current_page: 1,
    next: null,
    results: [
      {
        id: "gmail",
        name: "Gmail",
        description: "Read, search and send emails in Gmail.",
        ee_category: "communication",
        categories: ["email", "communication"],
        status: "available",
        default_provider: "google-oauth",
        one_click: true,
        one_click_mode: "oauth_platform",
        instant: false,
        has_triggers: true,
        quick_connect_url: "/agentcc/connectors/apps/gmail/quick-connect/",
        task_intents: ["send_email"],
        providers: [
          {
            id: "google-oauth",
            kind: "rest_openapi",
            tier: "verified",
            catalog_ref: "gmail/google-oauth@2026.12.1",
            account_modes: ["user", "agent"],
            credential: {
              mode: "per_user",
              kind: "oauth2",
              label: "Google OAuth",
            },
            connect: {
              served: true,
              state: "ready",
              one_click_ready: true,
              own_app: {
                client_group: "google",
                redirect_uri:
                  "https://api.example.test/agentcc/mcp/connect/callback/",
                required: false,
              },
            },
            tools: [
              { name: "send_email", read_only: false, gateway_posture: "allow" },
              { name: "list_messages", read_only: true, gateway_posture: "allow" },
            ],
          },
        ],
        servers: [],
      },
      {
        id: "linear",
        name: "Linear",
        description: "Track issues, cycles and projects in Linear.",
        ee_category: "productivity",
        categories: ["issue-tracking", "productivity"],
        status: "available",
        default_provider: "linear-dcr",
        one_click: true,
        one_click_mode: "oauth_dcr",
        instant: false,
        has_triggers: true,
        quick_connect_url: "/agentcc/connectors/apps/linear/quick-connect/",
        task_intents: ["create_issue"],
        providers: [
          {
            id: "linear-dcr",
            kind: "vendor_mcp",
            tier: "official",
            catalog_ref: "linear/linear-dcr@2026.12.1",
            url_template: "https://mcp.linear.app/mcp",
            account_modes: ["user", "agent"],
            credential: {
              mode: "per_user",
              kind: "mcp_oauth",
              label: "Linear OAuth",
            },
            connect: {
              served: true,
              state: "ready",
              one_click_ready: true,
              configure_oauth: true,
              registration: "dcr",
            },
            tools: [
              { name: "create_issue", read_only: false, gateway_posture: "allow" },
              { name: "list_issues", read_only: true, gateway_posture: "allow" },
              { name: "update_issue", read_only: false, gateway_posture: "allow" },
            ],
          },
        ],
        servers: [],
      },
      {
        id: "slack",
        name: "Slack",
        description: "Send and read channel messages in Slack.",
        ee_category: "communication",
        categories: ["communication"],
        status: "available",
        default_provider: "slack-oauth",
        one_click: true,
        one_click_mode: "oauth_platform",
        instant: false,
        has_triggers: true,
        quick_connect_url: "/agentcc/connectors/apps/slack/quick-connect/",
        task_intents: ["read_messages"],
        providers: [
          {
            id: "slack-oauth",
            kind: "rest_openapi",
            tier: "verified",
            catalog_ref: "slack/slack-oauth@2026.12.1",
            account_modes: ["user", "agent"],
            credential: {
              mode: "per_user",
              kind: "oauth2",
              label: "Slack OAuth",
            },
            connect: {
              served: true,
              state: "ready",
              one_click_ready: true,
            },
            tools: [{ name: "post_message", read_only: false, gateway_posture: "allow" }],
          },
        ],
        servers: [
          {
            server_id: "slack",
            provider: "slack-oauth",
            catalog_ref: "slack/slack-oauth@2026.12.1",
            credential_mode: "per_user",
            connection_scope: "personal",
            enabled: true,
            connected: true,
            healthy: true,
            tools: [{ name: "post_message", access: "allowed" }],
          },
        ],
      },
      {
        id: "perplexity",
        name: "Perplexity AI",
        description: "Grounded real-time web answers with citations.",
        ee_category: "research",
        categories: ["research", "search"],
        status: "available",
        default_provider: "perplexity-managed",
        one_click: true,
        one_click_mode: "instant",
        instant: true,
        has_triggers: false,
        quick_connect_url: "/agentcc/connectors/apps/perplexity/quick-connect/",
        task_intents: ["search_web"],
        providers: [
          {
            id: "perplexity-managed",
            kind: "rest_openapi",
            tier: "verified",
            catalog_ref: "perplexity/perplexity-managed@2026.12.1",
            managed_ready: true,
            credential: {
              mode: "none",
              kind: "managed_vendor",
              managed_by_platform: true,
              managed_ready: true,
              label: "Managed by Future AGI",
            },
            connect: { served: true, state: "ready" },
            tools: [{ name: "search", read_only: true, gateway_posture: "allow" }],
          },
        ],
        servers: [],
      },
      {
        id: "hubspot",
        name: "HubSpot",
        description: "Manage CRM contacts, companies and deals.",
        ee_category: "data",
        categories: ["crm", "data"],
        status: "available",
        default_provider: "hubspot-oauth",
        one_click: true,
        one_click_mode: "oauth_platform",
        instant: false,
        has_triggers: false,
        quick_connect_url: "/agentcc/connectors/apps/hubspot/quick-connect/",
        task_intents: ["update_crm"],
        providers: [
          {
            id: "hubspot-oauth",
            kind: "rest_openapi",
            tier: "verified",
            catalog_ref: "hubspot/hubspot-oauth@2026.12.1",
            account_modes: ["agent"],
            credential: {
              mode: "shared",
              kind: "oauth2",
              label: "HubSpot OAuth",
            },
            connect: { served: true, state: "ready", one_click_ready: true },
            tools: [
              { name: "update_deal", read_only: false, gateway_posture: "allow" },
            ],
          },
        ],
        servers: [
          {
            server_id: "hubspot",
            provider: "hubspot-oauth",
            catalog_ref: "hubspot/hubspot-oauth@2026.12.1",
            credential_mode: "shared",
            connection_scope: "workspace",
            enabled: true,
            connected: true,
            healthy: true,
            tools: [{ name: "update_deal", access: "allowed" }],
          },
        ],
      },
      {
        id: "pinecone",
        name: "Pinecone",
        description: "Vector database search and upsert.",
        ee_category: "data",
        categories: ["data"],
        status: "available",
        default_provider: "pinecone-key",
        one_click: false,
        one_click_mode: null,
        instant: false,
        has_triggers: false,
        quick_connect_url: "/agentcc/connectors/apps/pinecone/quick-connect/",
        task_intents: [],
        providers: [
          {
            id: "pinecone-key",
            kind: "rest_openapi",
            tier: "verified",
            catalog_ref: "pinecone/pinecone-key@2026.12.1",
            credential: {
              mode: "shared",
              kind: "api_key",
              label: "Pinecone API key",
            },
            tools: [
              { name: "query_vectors", read_only: true, gateway_posture: "allow" },
            ],
          },
        ],
        servers: [],
      },
    ],
  };
}

function renderPage(initialPath = "/dashboard/gateway/connectors") {
  window.history.replaceState({}, "", initialPath);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <Routes>
          <Route
            path="/dashboard/gateway/connectors"
            element={<IntegrationsSection />}
          />
          <Route
            path="/dashboard/gateway/connectors/:appId"
            element={<div data-testid="managed-mcp-route-stub">Managed Page</div>}
          />
        </Routes>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

beforeEach(() => {
  window.history.replaceState({}, "", "/dashboard/gateway/connectors");
  window.localStorage.clear();
  window.sessionStorage.clear();
  org.level = 8;
  org.id = "org-1click";
  snackbars.length = 0;
  browser.opened.length = 0;
  api.catalog = buildOneClickCatalog();
  api.ownRows = [
    {
      server_id: "slack",
      status: "active",
      connected: true,
      account_label: "user@example.test",
    },
  ];
  api.post = vi.fn();
});

describe("1-Click Connectors & MCP UX", () => {
  it("performs 1-click OAuth redirect with credentials, omits default provider_id, shows branded overlay, and records server-chosen resume marker", async () => {
    api.post.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          status: "redirect",
          mode: "oauth_platform",
          app_id: "gmail",
          provider_id: "futureagi-rest",
          server_id: "gmail",
          scope: "workspace",
          authorize_url: "https://accounts.google.com/o/oauth2/v2/auth?state=abc",
          expires_in: 600,
        },
      },
    });

    const user = userEvent.setup();
    renderPage();

    const connectBtn = await screen.findByTestId("quick-connect-btn-gmail");
    expect(connectBtn).toHaveTextContent("Connect");
    await user.click(connectBtn);

    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    const [url, body, config] = api.post.mock.calls[0];
    expect(url).toContain("/agentcc/connectors/apps/gmail/quick-connect/");
    // P1 #10: provider_id omitted when user did not explicitly choose a method.
    expect(body.provider_id).toBeUndefined();
    expect(body).toEqual(expect.objectContaining({ scope: "personal" }));
    expect(config).toEqual(expect.objectContaining({ withCredentials: true }));
    expect(browser.opened).toEqual([
      "https://accounts.google.com/o/oauth2/v2/auth?state=abc",
    ]);

    // Branded pre-OAuth redirect overlay is rendered without a 2nd confirmation step.
    const overlay = await screen.findByTestId("oauth-redirect-overlay");
    expect(overlay).toHaveTextContent("Taking you to Gmail to approve access.");

    // P1 #9: back-button resume marker uses server-chosen provider_id and scope.
    expect(
      spendSignInResume({
        orgId: "org-1click",
        viewerId: "viewer-1",
        appId: "gmail",
        methodScope: JSON.stringify(["futureagi-rest", "gmail", "shared"]),
      }),
    ).toBe(true);
  });

  it("enables an Instant zero-key app in 1 click and navigates directly to its Managed MCP page", async () => {
    api.post.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          status: "connected",
          mode: "instant",
          app_id: "perplexity",
          provider_id: "perplexity-managed",
          server_id: "perplexity",
          scope: "workspace",
          tools_count: 1,
          mcp_url: "https://gw.example.test/mcp/v/perplexity",
          gateway_synced: true,
          mcp_enabled: true,
        },
      },
    });

    const user = userEvent.setup();
    renderPage();

    const instantStrip = await screen.findByTestId("instant-connectors-strip");
    const enableBtn = within(instantStrip).getByTestId(
      "instant-app-connect-perplexity",
    );
    expect(enableBtn).toHaveTextContent("Enable");
    await user.click(enableBtn);

    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    expect(api.post.mock.calls[0][0]).toContain(
      "/agentcc/connectors/apps/perplexity/quick-connect/",
    );
    expect(api.post.mock.calls[0][2]).toEqual(
      expect.objectContaining({ withCredentials: true }),
    );

    expect(
      await screen.findByTestId("managed-mcp-route-stub"),
    ).toBeVisible();
    expect(window.location.pathname).toBe(
      "/dashboard/gateway/connectors/perplexity",
    );
    expect(snackbars).toHaveLength(1);
    expect(snackbars[0].message).toContain("Perplexity AI connected and ready.");
  });

  it("reports 'Saved, waiting for gateway' honestly when gateway_synced is false (P1 #6)", async () => {
    api.post.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          status: "connected",
          mode: "instant",
          app_id: "perplexity",
          provider_id: "perplexity-managed",
          server_id: "perplexity",
          scope: "workspace",
          gateway_synced: false,
          mcp_enabled: true,
        },
      },
    });

    const user = userEvent.setup();
    renderPage();

    const instantStrip = await screen.findByTestId("instant-connectors-strip");
    await user.click(
      within(instantStrip).getByTestId("instant-app-connect-perplexity"),
    );

    await waitFor(() => expect(snackbars).toHaveLength(1));
    expect(snackbars[0].message).toContain("Saved, waiting for gateway");
    expect(snackbars[0].message).not.toContain("connected and ready");
  });

  it("navigates to the Managed MCP page when clicking a connected app, while unconnected apps open the drawer", async () => {
    const user = userEvent.setup();
    renderPage();

    await screen.findByTestId("row-slack");
    await user.click(screen.getByTestId("row-slack"));

    expect(
      await screen.findByTestId("managed-mcp-route-stub"),
    ).toBeVisible();
    expect(window.location.pathname).toBe("/dashboard/gateway/connectors/slack");
  });

  it("handles ?app=<id>&signin=saved by refreshing, toasting, and redirecting to /dashboard/gateway/connectors/:appId", async () => {
    renderPage("/dashboard/gateway/connectors?app=gmail&signin=saved");

    expect(
      await screen.findByTestId("managed-mcp-route-stub"),
    ).toBeVisible();
    expect(window.location.pathname).toBe("/dashboard/gateway/connectors/gmail");
    expect(snackbars.length).toBeGreaterThanOrEqual(1);
  });

  it("renders url_variables inputs on requires_input and resubmits quick-connect with entered values (P1 #4)", async () => {
    api.post
      .mockResolvedValueOnce({
        data: {
          status: true,
          result: {
            status: "requires_input",
            mode: "url_variables",
            next_step: "url_variables",
            app_id: "gmail",
            reason: "url_variables_required",
            message: "Enter your workspace subdomain before connecting.",
            url_variables: [
              {
                name: "subdomain",
                label: "Subdomain",
                placeholder: "acme",
                required: true,
              },
            ],
          },
        },
      })
      .mockResolvedValueOnce({
        data: {
          status: true,
          result: {
            status: "redirect",
            mode: "oauth_platform",
            app_id: "gmail",
            provider_id: "google-oauth",
            server_id: "gmail",
            scope: "personal",
            authorize_url:
              "https://accounts.google.com/o/oauth2/v2/auth?state=sub",
          },
        },
      });

    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByTestId("quick-connect-btn-gmail"));
    const drawer = await screen.findByRole("dialog");
    expect(
      within(drawer).getByTestId("drawer-requires-input-alert"),
    ).toHaveTextContent("Enter your workspace subdomain before connecting.");

    const input = within(drawer).getByTestId("quick-connect-url-var-subdomain");
    await user.type(input, "acme-corp");
    await user.click(within(drawer).getByTestId("quick-connect-url-var-submit"));

    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(2));
    expect(api.post.mock.calls[1][1]).toEqual(
      expect.objectContaining({
        url_variables: { subdomain: "acme-corp" },
      }),
    );
    expect(browser.opened).toEqual([
      "https://accounts.google.com/o/oauth2/v2/auth?state=sub",
    ]);
  });

  it("filters by Start-from-a-task intent pills and clears cleanly", async () => {
    const user = userEvent.setup();
    renderPage();

    const strip = await screen.findByTestId("start-from-task-strip");
    await user.click(within(strip).getByTestId("task-intent-send-email"));

    await waitFor(() => {
      const ids = screen
        .getAllByTestId(/^row-/)
        .map((el) => el.getAttribute("data-testid").replace("row-", ""));
      expect(ids).toEqual(["gmail"]);
    });

    await user.click(screen.getByTestId("clear-task-intent-btn"));
    await waitFor(() => {
      expect(screen.getAllByTestId(/^row-/)).toHaveLength(6);
    });
  });

  it("supports Personal vs Shared/Workspace scope toggle and left filter rail capabilities", async () => {
    const user = userEvent.setup();
    renderPage();

    const rail = await screen.findByTestId("catalog-filter-rail");
    expect(within(rail).getByTestId("rail-toggle-one-click")).toBeVisible();
    expect(within(rail).getByTestId("rail-toggle-instant")).toBeVisible();
    expect(within(rail).getByTestId("rail-toggle-triggers")).toBeVisible();

    await user.click(within(rail).getByTestId("rail-scope-personal"));
    await waitFor(() => {
      const ids = screen
        .getAllByTestId(/^row-/)
        .map((el) => el.getAttribute("data-testid").replace("row-", ""));
      expect(ids).toEqual(["slack"]);
    });

    await user.click(within(rail).getByTestId("rail-scope-workspace"));
    await waitFor(() => {
      const ids = screen
        .getAllByTestId(/^row-/)
        .map((el) => el.getAttribute("data-testid").replace("row-", ""));
      expect(ids).toEqual(["hubspot"]);
    });

    await user.click(within(rail).getByTestId("rail-scope-all"));
    await user.click(
      within(within(rail).getByTestId("rail-toggle-instant")).getByRole(
        "checkbox",
      ),
    );
    await waitFor(() => {
      const ids = screen
        .getAllByTestId(/^row-/)
        .map((el) => el.getAttribute("data-testid").replace("row-", ""));
      expect(ids).toEqual(["perplexity"]);
    });
  });

  it("hides multi-step OAuth wizard on 1-click DCR apps and collapses custom OAuth behind Advanced disclosure", async () => {
    api.post.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          status: "redirect",
          mode: "oauth_dcr",
          app_id: "linear",
          provider_id: "linear-dcr",
          server_id: "linear",
          scope: "workspace",
          authorize_url: "https://linear.app/oauth/authorize?state=xyz",
          expires_in: 600,
        },
      },
    });

    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByTestId("row-linear"));
    const drawer = await screen.findByRole("dialog");

    const quickPanel = within(drawer).getByTestId("drawer-quick-connect-panel");
    expect(
      within(quickPanel).getByTestId("drawer-quick-connect-btn"),
    ).toHaveTextContent("Continue with Linear");
    expect(within(drawer).queryByLabelText("Client ID")).toBeNull();
    expect(
      within(drawer).queryByRole("button", { name: "Test discovery" }),
    ).toBeNull();

    const disclosure = within(drawer).getByTestId(
      "advanced-custom-oauth-disclosure",
    );
    const toggleBtn = within(disclosure).getByRole("button", {
      name: "Use your own OAuth app (Advanced)",
    });
    expect(toggleBtn).toHaveAttribute("aria-expanded", "false");

    await user.click(toggleBtn);
    expect(toggleBtn).toHaveAttribute("aria-expanded", "true");
    expect(await within(disclosure).findByLabelText("Client ID")).toBeVisible();
    await user.click(toggleBtn);
    expect(within(drawer).queryByLabelText("Client ID")).toBeNull();

    await user.click(
      within(quickPanel).getByTestId("connection-scope-option-workspace"),
    );
    await user.click(
      within(quickPanel).getByTestId("drawer-quick-connect-btn"),
    );
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    expect(api.post.mock.calls[0][1].provider_id).toBeUndefined();
    expect(api.post.mock.calls[0][1]).toEqual(
      expect.objectContaining({ scope: "workspace" }),
    );
    expect(browser.opened).toEqual([
      "https://linear.app/oauth/authorize?state=xyz",
    ]);
  });

  it("renders Universal MCP Hero Banner clearly distinguishing org hub vs per-app /mcp/v/<slug> and uses clientInstalls for Claude & ChatGPT", async () => {
    const user = userEvent.setup();
    renderPage();

    const hero = await screen.findByTestId("universal-mcp-hero-banner");
    expect(within(hero).getByTestId("hero-mcp-endpoint-url")).toHaveTextContent(
      "https://gw.example.test/mcp",
    );
    expect(hero).toHaveTextContent("/mcp/v/<slug>");

    await user.click(within(hero).getByTestId("hero-client-tab-claude"));
    expect(within(hero).getByTestId("hero-mcp-snippet")).toHaveTextContent(
      "Claude web and Desktop",
    );
    expect(within(hero).getByTestId("hero-mcp-snippet")).toHaveTextContent(
      "Settings > Connectors",
    );

    await user.click(within(hero).getByTestId("hero-client-tab-chatgpt"));
    expect(within(hero).getByTestId("hero-mcp-snippet")).toHaveTextContent(
      "ChatGPT",
    );
    expect(within(hero).getByTestId("hero-mcp-snippet")).toHaveTextContent(
      "developer mode",
    );

    // P1 #11: When client OAuth is off, Claude & ChatGPT snippets match clientInstalls' honest OAuth-off notice.
    const claudeTokenOff = buildUniversalClientSnippet({
      clientId: "claude",
      mcpUrl: "https://gw.example.test/mcp/v/gmail",
      authMode: "token",
    });
    expect(claudeTokenOff).toContain("Client OAuth is off");
    expect(claudeTokenOff).not.toContain("Authorization");
  });

  it("opens the detail drawer and reveals custom OAuth when quick-connect responds with requires_input own_oauth_app", async () => {
    api.post.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          status: "requires_input",
          mode: "own_oauth_app",
          app_id: "gmail",
          provider_id: "google-oauth",
          reason: "client_missing",
          message: "Configure OAuth client first.",
          fields: [],
        },
      },
    });

    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByTestId("quick-connect-btn-gmail"));
    const drawer = await screen.findByRole("dialog");
    expect(
      within(drawer).getByRole("heading", { level: 2, name: "Gmail" }),
    ).toBeVisible();
    expect(
      within(drawer).getByTestId("drawer-requires-input-alert"),
    ).toHaveTextContent("Configure OAuth client first.");
  });

  it("sorts connectors cleanly by Popular, Most Tools, and A-Z", async () => {
    const user = userEvent.setup();
    renderPage();

    await screen.findByTestId("row-gmail");
    const gridRowIds = () =>
      within(screen.getByTestId("integrations-grid"))
        .getAllByTestId(/^row-/)
        .map((el) => el.getAttribute("data-testid").replace("row-", ""));

    expect(gridRowIds().at(-1)).toBe("pinecone");

    await user.click(screen.getByTestId("connectors-sort-select"));
    await user.click(await screen.findByRole("option", { name: "Most Tools" }));
    await waitFor(() => {
      expect(gridRowIds()[0]).toBe("linear");
    });

    await user.click(screen.getByTestId("connectors-sort-select"));
    await user.click(await screen.findByRole("option", { name: "A–Z" }));
    await waitFor(() => {
      expect(gridRowIds()).toEqual([
        "gmail",
        "hubspot",
        "linear",
        "perplexity",
        "pinecone",
        "slack",
      ]);
    });
  });
});
