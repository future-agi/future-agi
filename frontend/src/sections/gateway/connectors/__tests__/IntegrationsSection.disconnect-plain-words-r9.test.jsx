import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";

import {
  catalogWith,
  slateAccount,
  slateApp,
  slateServer,
  SLATE,
  SLATE_NAME,
  SLATE_SIGN_IN,
} from "../__fixtures__/sign-in";
import {
  connected,
  disconnectUrl,
  listOf,
  revoked,
  startUrl,
} from "../__fixtures__/my-connections";
import {
  cleanupNotice,
  disconnectToast,
  unfinishedText,
} from "../components/connection-cleanup";
import IntegrationsSection from "../IntegrationsSection";

// What a disconnect says, in plain words naming the app. While Future AGI
// has not finished removing an account's access (the gateway may still hold
// it until it expires), the account's row, the drawer and the toast say one
// honest sentence: agents may still use it, and Retry disconnect is the one
// next step. Both confirms name the app, never internal words. While only
// the vendor has not confirmed, the row's one action is Retry disconnect.
const { api, snackbars } = vi.hoisted(() => ({
  api: { catalog: null, list: null, remove: null, account: null },
  snackbars: [],
}));

vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: { mcp: { enabled: true } },
      isError: false,
      isPending: false,
    }),
  }),
);
vi.mock("src/utils/axios", () => ({
  default: {
    get: async (url) => {
      if (url === "/agentcc/mcp/connect/") return { data: api.list };
      if (url.endsWith("/oauth/"))
        return {
          data: {
            result: {
              configured: true,
              mode: "per_user",
              registration: "dcr",
              has_secret: false,
              redirect_uri:
                "https://api.example.test/agentcc/mcp/connect/callback/",
              discovery_url: "https://mcp.slate-mail.example.com/mcp",
            },
          },
        };
      return { data: api.catalog };
    },
    post: vi.fn(),
    delete: (url) =>
      url.includes("/agentcc/mcp/connect/")
        ? api.account(url)
        : api.remove(url),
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
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 15,
    currentOrganizationId: "org-a",
    selectedOrganization: { id: "org-a" },
  }),
}));

const LABEL = "ana@slate-mail.example.com";
const INTERNALS = /gateway|upstream|eviction|cache|vendor/i;
const STILL = `Your account on ${SLATE_NAME} is not fully disconnected yet: agents may still use it until Future AGI finishes removing it; use Retry disconnect, then you can connect again.`;

const signedIn = () =>
  catalogWith(
    slateApp({
      servers: [
        slateServer({
          connected: true,
          connect_url: SLATE_SIGN_IN,
          accounts: [slateAccount()],
        }),
      ],
    }),
  );

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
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
  snackbars.length = 0;
  window.history.replaceState({}, "", "/integrations");
  api.catalog = signedIn();
  api.list = listOf([connected(SLATE), connected("tickets")]);
  api.remove = vi.fn(async () => {
    throw new Error("unexpected removal");
  });
  api.account = vi.fn(async () => {
    throw new Error("unexpected disconnect");
  });
});

describe("an account Future AGI has not finished removing", () => {
  it("reads as one sentence saying agents may still use it, on the row, in the drawer and in a toast", () => {
    const row = unfinishedText(SLATE_NAME, "confirmed");
    const notice = cleanupNotice("confirmed", true, SLATE_NAME);
    const toast = disconnectToast(
      SLATE,
      {
        disconnected: true,
        gateway_synced: false,
        cleanup_pending: true,
        upstream_revocation: "confirmed",
      },
      SLATE_NAME,
    );
    for (const said of [row, notice, toast]) {
      expect(said).toBe(STILL);
      expect(said).not.toMatch(/no longer use/);
      expect(said).not.toMatch(INTERNALS);
    }
  });
});

describe("the disconnect confirms", () => {
  it("in the drawer name the app and limit the action to the reader’s account", async () => {
    renderPage();
    await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
    const drawer = await screen.findByRole("dialog");
    const accounts = within(drawer).getByRole("region", { name: "Accounts" });
    await userEvent.click(
      within(accounts).getByRole("button", { name: `Disconnect ${LABEL}` }),
    );
    const confirm = (
      await screen.findByText(`Disconnect your account on ${SLATE_NAME}?`)
    ).closest('[role="dialog"]');
    expect(confirm).toHaveTextContent(
      "This removes your saved gateway sign-in. It does not remove the organization's setup or anyone else's sign-in.",
    );
    expect(
      within(confirm).getByRole("button", { name: "Disconnect your account" }),
    ).toBeVisible();
  });

  it("in Your accounts say the drawer's words, naming the app", async () => {
    renderPage();
    const row = await screen.findByTestId(`my-connection-${SLATE}`);
    await userEvent.click(
      within(row).getByRole("button", {
        name: `Disconnect your account on ${SLATE_NAME}`,
      }),
    );
    const confirm = (
      await screen.findByText(`Disconnect your account on ${SLATE_NAME}?`)
    ).closest('[role="dialog"]');
    expect(confirm).toHaveTextContent(
      "This removes your saved gateway sign-in. It does not remove the organization's setup or anyone else's sign-in.",
    );
    expect(
      within(confirm).getByRole("button", { name: "Disconnect your account" }),
    ).toBeVisible();
  });
});

describe("an account with unclassified cleanup and vendor uncertainty", () => {
  it("offers Retry disconnect as its row's one action, with no Connect until it finishes", async () => {
    api.list = listOf([
      revoked(SLATE, {
        cleanup_pending: true,
        upstream_revocation: "pending",
        start: { state: "ready", reason: "org_oauth_app" },
        start_url: startUrl(SLATE),
        disconnect_url: disconnectUrl(SLATE),
      }),
      connected("tickets"),
    ]);
    renderPage();
    const row = await screen.findByTestId(`my-connection-${SLATE}`);
    expect(within(row).getAllByRole("button")).toHaveLength(1);
    expect(
      within(row).getByRole("button", { name: /Retry disconnect/ }),
    ).toBeTruthy();
    expect(within(row).queryByRole("button", { name: /^Connect/ })).toBeNull();
  });
});
