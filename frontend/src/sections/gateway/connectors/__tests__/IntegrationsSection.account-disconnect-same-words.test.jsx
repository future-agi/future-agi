import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "src/utils/test-utils";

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
import IntegrationsSection from "../IntegrationsSection";

// Disconnecting one's own account in a sign-in app's drawer (its Accounts
// section) ends in the state its row in "Your accounts" shows once the
// drawer closes: the same label and the same words. While the gateway's
// cleanup is pending both say the disconnect is not finished, with Retry
// disconnect and no Connect; while only the vendor has not confirmed and a
// new sign-in can start, both say that, in the same words, and the row's
// one action is still Retry disconnect.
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
const accountGone = () =>
  catalogWith(
    slateApp({
      servers: [slateServer({ connect_url: SLATE_SIGN_IN, accounts: [] })],
    }),
  );
const answer = (extra = {}) => ({
  data: {
    status: true,
    result: {
      server_id: SLATE,
      disconnected: true,
      gateway_synced: true,
      cleanup_pending: false,
      upstream_revocation: "confirmed",
      ...extra,
    },
  },
});
// The account as "Your accounts" reads it after the disconnect, with what
// is left to clean up.
const gatewayPending = () =>
  revoked(SLATE, {
    cleanup_pending: true,
    upstream_revocation: "confirmed",
    start: { state: "unavailable", reason: "cleanup_pending" },
    start_url: null,
    disconnect_url: disconnectUrl(SLATE),
  });
const vendorPending = () =>
  revoked(SLATE, {
    cleanup_pending: false,
    upstream_revocation: "pending",
    start: { state: "ready", reason: "org_oauth_app" },
    start_url: startUrl(SLATE),
    disconnect_url: null,
  });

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

// Disconnects the reader's own Slate Mail account in the drawer's Accounts
// section; returns the drawer and the section's warning once the confirm
// has closed.
async function disconnectMine() {
  renderPage();
  await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
  const drawer = await screen.findByRole("dialog");
  const accounts = await within(drawer).findByRole("region", {
    name: "Accounts",
  });
  await userEvent.click(
    within(accounts).getByRole("button", { name: `Disconnect ${LABEL}` }),
  );
  const confirm = (
    await screen.findByText(`Disconnect your account on ${SLATE_NAME}?`)
  ).closest('[role="dialog"]');
  await userEvent.click(
    within(confirm).getByRole("button", { name: "Disconnect your account" }),
  );
  await waitFor(() => expect(confirm).not.toBeInTheDocument(), {
    timeout: 5000,
  });
  const section = within(drawer).getByRole("region", { name: "Accounts" });
  const alert = await waitFor(
    () => {
      const found = section.querySelector(".MuiAlert-root");
      expect(found).not.toBeNull();
      return found;
    },
    { timeout: 5000 },
  );
  return { drawer, alert };
}

beforeEach(() => {
  snackbars.length = 0;
  window.history.replaceState({}, "", "/integrations");
  api.catalog = signedIn();
  api.list = listOf([connected(SLATE), connected("tickets")]);
  api.remove = vi.fn(async () => {
    throw new Error("unexpected removal");
  });
});

describe("one's own account disconnected in a sign-in app's drawer", () => {
  it.each([
    ["the gateway's cleanup is pending", gatewayPending, false],
    ["only the vendor has not confirmed", vendorPending, true],
  ])(
    "says the same state in the drawer and on its Your accounts row when %s",
    async (_case, row, connectable) => {
      api.account = vi.fn(async () => {
        api.catalog = accountGone();
        api.list = listOf([row(), connected("tickets")]);
        return answer({
          gateway_synced: connectable,
          cleanup_pending: true,
          upstream_revocation: row().upstream_revocation,
        });
      });
      const { drawer, alert } = await disconnectMine();
      const warning = connectable
        ? "Slate Labs has not confirmed that it removed Future AGI's access. You can check access in your Slate Labs account settings."
        : `Agents may still have access to ${SLATE_NAME} until the gateway confirms the change.`;
      expect(alert).toHaveTextContent(warning);
      expect(alert).toHaveTextContent(
        `Your saved sign-in for ${SLATE_NAME} was removed.`,
      );
      expect(snackbars).toEqual([]);
      await userEvent.click(
        await within(drawer).findByRole("button", { name: /close/i }),
      );
      const account = await screen.findByTestId(`my-connection-${SLATE}`);
      expect(account).toHaveTextContent(warning);
      if (connectable) {
        expect(
          within(account).getByRole("button", { name: /Connect your account/ }),
        ).toBeVisible();
        expect(
          within(account).queryByRole("button", { name: /Retry disconnect/ }),
        ).toBeNull();
      } else {
        expect(
          within(account).getByRole("button", { name: /Retry disconnect/ }),
        ).toBeVisible();
        expect(
          within(account).queryByRole("button", { name: /^Connect/ }),
        ).toBeNull();
      }
    },
  );
});
