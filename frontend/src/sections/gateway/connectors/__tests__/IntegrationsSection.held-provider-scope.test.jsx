import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "src/utils/test-utils";

import IntegrationsSection from "../IntegrationsSection";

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

// Cards as the live catalog sends them. Gmail and Google Calendar have a served
// sign-in and a preview provider on hold; the other two are wholly held. The
// hold's one code names Microsoft whichever vendor signs in.
const provider = (app, id, connect) => ({
  id,
  kind: id === "futureagi-rest" ? "rest" : "vendor_mcp",
  tier: "listed",
  catalog_ref: `${app}/${id}@1.0.0`,
  account_modes: ["user"],
  credential: { mode: "per_user", kind: "oauth", label: "Sign in" },
  connect,
  url_variables: [],
  tools: [{ name: "search", read_only: true, gateway_posture: "allow" }],
});
const HELD = {
  served: false,
  state: "unavailable",
  one_click_ready: false,
  reason: "microsoft_coming_soon",
};
const READY = {
  served: true,
  state: "ready",
  one_click_ready: true,
  reason: "",
  own_app: {
    client_group: "google",
    redirect_uri: "https://api.example.test/agentcc/mcp/connect/callback/",
    required: false,
  },
};
const app = (id, name, group, extra) => ({
  id,
  name,
  group,
  description: `${name} tools.`,
  ee_category: "productivity",
  categories: ["productivity"],
  auth_kind: "oauth_client_needed",
  connected: false,
  servers: [],
  ...extra,
});
const served = (id, name) =>
  app(id, name, "google", {
    availability: "available",
    default_provider: "futureagi-rest",
    one_click: true,
    one_click_mode: "oauth_platform",
    quick_connect_url: `/agentcc/connectors/apps/${id}/quick-connect/`,
    providers: [
      provider(id, "futureagi-rest", READY),
      provider(id, "google-mcp", HELD),
    ],
  });
const held = (id, name, group) =>
  app(id, name, group, {
    status: "coming_soon",
    availability: "coming_soon",
    default_provider: null,
    providers: [provider(id, "futureagi-rest", HELD)],
  });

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
            element={
              <div data-testid="managed-mcp-route-stub">Managed Page</div>
            }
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
  snackbars.length = 0;
  browser.opened.length = 0;
  const results = [
    served("gmail", "Gmail"),
    served("google-calendar", "Google Calendar"),
    held("google-tasks", "Google Tasks", "google"),
    held("microsoft-excel", "Microsoft Excel", "microsoft"),
  ];
  api.catalog = { count: results.length, current_page: 1, next: null, results };
  api.post = vi.fn();
});

const NOT_AVAILABLE = "Not available in this release";

describe("a Google app with a served sign-in and a held preview provider", () => {
  it.each([
    ["gmail", "Gmail"],
    ["google-calendar", "Google Calendar"],
  ])("connects %s from its row", async (id, name) => {
    const authorize = `https://accounts.google.com/o/oauth2/v2/auth?state=${id}`;
    api.post.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          status: "redirect",
          mode: "oauth_platform",
          app_id: id,
          provider_id: "futureagi-rest",
          server_id: id,
          scope: "personal",
          authorize_url: authorize,
          expires_in: 600,
        },
      },
    });
    renderPage();

    const row = await screen.findByTestId(`row-${id}`);
    expect(within(row).getByText(name)).toBeVisible();
    expect(within(row).queryByText(NOT_AVAILABLE)).toBeNull();
    expect(row).not.toHaveTextContent(/sign-in is not open/);
    const connect = screen.getByTestId(`quick-connect-btn-${id}`);
    expect(connect).toHaveTextContent("Connect");
    expect(connect).toBeEnabled();
    await userEvent.click(connect);
    await waitFor(() => expect(browser.opened).toEqual([authorize]));
  });

  it.each(["gmail", "google-calendar"])(
    "offers the sign-in in %s's drawer, with no hold",
    async (id) => {
      renderPage();
      await userEvent.click(await screen.findByTestId(`row-${id}`));
      const drawer = within(await screen.findByRole("dialog"));
      expect(drawer.getByTestId("drawer-quick-connect-btn")).toBeEnabled();
      expect(drawer.queryByText(NOT_AVAILABLE)).toBeNull();
      expect(drawer.queryByText(/is not open in this deployment/)).toBeNull();
      expect(drawer.queryByTestId("held-next-step")).toBeNull();
    },
  );
});

describe("an app whose only provider is held", () => {
  it.each([
    ["google-tasks", "Google Tasks", "Google", "Microsoft"],
    ["microsoft-excel", "Microsoft Excel", "Microsoft", "Google"],
  ])(
    "keeps %s held and names its own sign-in",
    async (id, name, own, other) => {
      renderPage();
      const row = await screen.findByTestId(`row-${id}`);
      expect(within(row).getByText(NOT_AVAILABLE)).toBeVisible();
      expect(row).toHaveTextContent(
        `${own} sign-in is not open in this deployment yet.`,
      );
      expect(screen.queryByTestId(`quick-connect-btn-${id}`)).toBeNull();

      await userEvent.click(row);
      const dialog = await screen.findByRole("dialog");
      const drawer = within(dialog);
      expect(drawer.getByText(NOT_AVAILABLE)).toBeVisible();
      expect(
        drawer.getByText(
          `${own} sign-in for ${name} is not open in this deployment yet.`,
        ),
      ).toBeVisible();
      expect(dialog).not.toHaveTextContent(`${other} sign-in`);
      expect(drawer.queryByTestId("drawer-quick-connect-btn")).toBeNull();
    },
  );
});
