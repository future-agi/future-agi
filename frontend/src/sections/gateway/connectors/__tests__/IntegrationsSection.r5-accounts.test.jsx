import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "src/utils/test-utils";

import {
  catalogWith,
  slateApp,
  slateServer,
  SLATE,
  SLATE_NAME,
} from "../__fixtures__/sign-in";
import {
  connected,
  disconnectUrl,
  listOf,
  revoked,
} from "../__fixtures__/my-connections";
import IntegrationsSection from "../IntegrationsSection";
import { seedAppliedReadiness } from "../__fixtures__/applied-readiness";
import addedKey from "../__fixtures__/catalog-acme-connected.json";

// After the last account on a sign-in app is disconnected: "Your accounts"
// shows the app's name (never its slug), ends with the account instead of
// leaving a finished row behind, and says in plain words what the vendor did
// and what, if anything, to do. The Connected view then says what to do next.
const { api, org, snackbars } = vi.hoisted(() => ({
  api: { catalog: null, list: null, remove: null },
  org: { level: 15 },
  snackbars: [],
}));

vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: { version: 1, mcp: { enabled: true } },
      isError: false,
      isPending: false,
    }),
  }),
);
vi.mock("src/utils/axios", () => ({
  default: {
    get: async (url) =>
      url === "/agentcc/mcp/connect/"
        ? { data: api.list }
        : { data: api.catalog },
    post: vi.fn(),
    delete: (...args) => api.remove(...args),
  },
  endpoints: {
    gateway: {
      connectorCatalog: "/agentcc/connectors/catalog/",
      connectorAdd: (appId) => `/agentcc/connectors/apps/${appId}/add/`,
      mcpCredentials: "/agentcc/mcp/credentials/",
      mcpConnections: "/agentcc/mcp/connect/",
    },
  },
}));
vi.mock("src/sections/gateway/context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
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
        connector_oauth_callback_v2: true,
        client_oauth: true,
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
  useAuthContext: () => ({ user: { id: "viewer-test" } }),
  useSafeAuthContext: () => ({
    authenticated: true,
    user: { id: "viewer-test" },
  }),
}));
let testNumber = 0;
const testOrgId = () => `org-test-${testNumber}`;

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: org.level,
    currentOrganizationId: testOrgId(),
  }),
}));

const withServer = () =>
  catalogWith(slateApp({ servers: [slateServer({ connected: true })] }));
const withoutServer = () => catalogWith(slateApp());
const gone = (extra = {}) => ({
  server_id: SLATE,
  connected: false,
  cleanup_pending: false,
  upstream_revocation: "pending",
  status: "revoked",
  connected_at: "2026-10-26T10:00:00Z",
  rotated_at: null,
  start: { state: "unavailable", reason: "server_not_found" },
  start_url: null,
  disconnect_url: null,
  ...extra,
});

function renderPage(appliedApp) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  if (appliedApp)
    seedAppliedReadiness(client, appliedApp, {
      orgId: testOrgId(),
      version: 1,
    });
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

beforeEach(() => {
  testNumber += 1;
  snackbars.length = 0;
  org.level = 15;
  window.history.replaceState({}, "", "/integrations");
  api.catalog = withServer();
  api.list = listOf([connected(SLATE)]);
});

describe("Your accounts names the app", () => {
  it("shows the app's name on the row and in its buttons, never the slug", async () => {
    renderPage();
    const section = await screen.findByRole("region", {
      name: "Your accounts",
    });
    const row = await within(section).findByTestId(`my-connection-${SLATE}`);
    expect(within(row).getByText(SLATE_NAME)).toBeVisible();
    expect(row.textContent).not.toContain(SLATE);
    expect(
      within(row).getByRole("button", {
        name: `Disconnect your account on ${SLATE_NAME}`,
      }),
    ).toBeVisible();
  });
});

describe("after the app is disconnected", () => {
  async function disconnectFromDrawer() {
    api.remove = vi.fn(async () => {
      api.catalog = withoutServer();
      api.list = listOf([gone()]);
      return {
        data: {
          status: true,
          result: {
            app: SLATE,
            removed_servers: [SLATE],
            gateway_synced: true,
            version: 2,
          },
        },
      };
    });
    await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
    const drawer = await screen.findByRole("dialog");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: "Disconnect for everyone",
      }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Disconnect Slate Mail for everyone?",
    });
    await userEvent.click(
      within(confirm).getByRole("button", { name: "Disconnect for everyone" }),
    );
    await waitFor(() => expect(api.remove).toHaveBeenCalled());
  }

  it("ends Your accounts at once: no finished row, no slug, no amber line", async () => {
    renderPage();
    await disconnectFromDrawer();
    await waitFor(() =>
      expect(screen.queryByTestId(`my-connection-${SLATE}`)).toBeNull(),
    );
    expect(screen.queryByRole("region", { name: "Your accounts" })).toBeNull();
    expect(document.body.textContent).not.toContain(SLATE + " ");
    // No amber line on the page: the drawer's one banner says what is left.
    const drawer = await screen.findByRole("dialog", { name: SLATE_NAME });
    expect(
      screen
        .queryAllByRole("alert", { hidden: true })
        .filter((alert) => !drawer.contains(alert)),
    ).toEqual([]);
  });

  it("keeps the search when browsing All from zero confirmed connections after removal", async () => {
    renderPage();
    await userEvent.type(
      await screen.findByRole("textbox", { name: "Search apps" }),
      SLATE_NAME,
    );
    await disconnectFromDrawer();
    const drawer = await screen.findByRole("dialog", { name: SLATE_NAME });
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Close" }),
    );

    const connectedToggle = await screen.findByRole("button", {
      name: "Connected (0)",
    });
    await userEvent.click(connectedToggle);
    expect(connectedToggle).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByText("No apps match")).not.toBeInTheDocument();
    expect(screen.queryByText(/Try another search/)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "Request this app" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Add a custom MCP server" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "No confirmed connections" }),
    ).toBeVisible();

    await userEvent.click(
      screen.getByRole("button", { name: "Browse all apps" }),
    );
    expect(
      within(screen.getByRole("group", { name: "Show" })).getByRole("button", {
        name: "All",
      }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("textbox", { name: "Search apps" })).toHaveValue(
      SLATE_NAME,
    );
    expect(await screen.findByTestId(`row-${SLATE}`)).toBeVisible();
  });
});

describe("a finished account whose vendor has not confirmed", () => {
  it("while the vendor has not answered yet, leaves no row: nothing is needed", async () => {
    api.catalog = withoutServer();
    api.list = listOf([gone()]);
    renderPage();
    await screen.findByTestId(`row-${SLATE}`);
    await waitFor(() =>
      expect(
        screen.queryByRole("region", { name: "Your accounts" }),
      ).toBeNull(),
    );
  });

  it("when the vendor never confirmed, says where to remove access, in words", async () => {
    api.catalog = withoutServer();
    api.list = listOf([gone({ upstream_revocation: "unconfirmed" })]);
    renderPage();
    const section = await screen.findByRole("region", {
      name: "Your accounts",
    });
    const row = await within(section).findByTestId(`my-connection-${SLATE}`);
    expect(row.textContent).toContain(
      "Slate Labs has not confirmed that it removed Future AGI's access.",
    );
    expect(row.textContent).toContain("your Slate Labs account settings");
  });

  it("a confirmed, finished account leaves no row at all", async () => {
    api.catalog = withoutServer();
    api.list = listOf([gone({ upstream_revocation: "confirmed" })]);
    renderPage();
    await screen.findByTestId(`row-${SLATE}`);
    await waitFor(() =>
      expect(
        screen.queryByRole("region", { name: "Your accounts" }),
      ).toBeNull(),
    );
  });
});

describe("the Connected empty state", () => {
  it("keeps the search empty state if a key app is connected but does not match", async () => {
    api.catalog = catalogWith(
      slateApp({ servers: [slateServer({ connected: true })] }),
    );
    const readyKey = addedKey.results.find((app) =>
      app.servers?.some((server) => server.connected === true),
    );
    api.catalog.results = api.catalog.results.map((app) =>
      app.id === readyKey.id ? readyKey : app,
    );
    renderPage(readyKey);
    const connectedToggle = await screen.findByRole("button", {
      name: "Connected (1)",
    });
    await userEvent.click(connectedToggle);
    await userEvent.type(
      screen.getByRole("textbox", { name: "Search apps" }),
      "no-such-app",
    );
    expect(connectedToggle).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("No apps match")).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Browse all apps" }),
    ).not.toBeInTheDocument();
  });

  it("says what to do next", async () => {
    api.catalog = withoutServer();
    api.list = listOf([
      revoked(SLATE, { disconnect_url: disconnectUrl(SLATE) }),
    ]);
    renderPage();
    await userEvent.click(
      await screen.findByRole("button", { name: /Connected \(/ }),
    );
    expect(
      await screen.findByRole("heading", { name: "No confirmed connections" }),
    ).toBeVisible();
    expect(
      screen.getByText("Connectors are on for this organization."),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Browse all apps" }),
    ).toBeVisible();
  });
});
