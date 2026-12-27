import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "src/utils/test-utils";

import { HOST_API } from "src/config-global";

import {
  SLATE,
  SLATE_NAME,
  SLATE_DISCONNECT,
  SLATE_SIGN_IN,
  catalogWith,
  slateAccount,
  slateApp,
  slateServer,
} from "../__fixtures__/sign-in";
import {
  connected,
  revoked,
  disconnectUrl,
  listOf,
} from "../__fixtures__/my-connections";
import IntegrationsSection from "../IntegrationsSection";

const { api, snackbars } = vi.hoisted(() => ({
  api: { catalog: null, remove: null, list: null },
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
vi.mock("../connect-flow", async (importOriginal) => ({
  ...(await importOriginal()),
  openSignIn: () => {},
}));
vi.mock("src/utils/axios", () => ({
  default: {
    get: async (url) => ({
      data: url === "/agentcc/mcp/connect/" ? api.list : api.catalog,
    }),
    post: async (url) => {
      throw new Error(`unexpected POST ${url}`);
    },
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
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

const ORIGIN = new URL(HOST_API).origin;
const LABEL = "ana@slate-mail.example.com";
const DONE = `Your saved sign-in for ${SLATE_NAME} was removed.`;
const VENDOR =
  "Slate Labs has not confirmed that it removed Future AGI's access.";
const GATEWAY = `Agents may still have access to ${SLATE_NAME} until the gateway confirms the change.`;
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

// Opens Slate Mail's drawer and disconnects this user's own account there.
async function disconnectMine() {
  await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
  const drawer = await screen.findByRole("dialog");
  const accounts = within(drawer).getByRole("region", { name: "Accounts" });
  await userEvent.click(
    within(accounts).getByRole("button", { name: `Disconnect ${LABEL}` }),
  );
  const confirm = (
    await screen.findByText(`Disconnect your account on ${SLATE_NAME}?`)
  ).closest('[role="dialog"]');
  await userEvent.click(
    within(confirm).getByRole("button", { name: "Disconnect your account" }),
  );
  await waitFor(() => expect(api.remove).toHaveBeenCalled());
  return drawer;
}

// The one result, said in the drawer's Accounts section, never in a toast.
async function accountsAlert(drawer, text) {
  const found = await within(drawer).findByText(text, { exact: false });
  // (The confirm may still be closing, hiding the drawer from roles.)
  expect(found.closest("section")).toBe(
    within(drawer).getByRole("region", { name: "Accounts", hidden: true }),
  );
  expect(snackbars).toEqual([]);
  return found.closest(".MuiAlert-root");
}

beforeEach(() => {
  snackbars.length = 0;
  api.list = listOf([connected(SLATE)]);
  api.catalog = catalogWith(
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
  api.remove = vi.fn(async () => {
    throw new Error("unexpected DELETE");
  });
});

// The catalog read again after the disconnect: the account has left.
const accountGone = () =>
  catalogWith(
    slateApp({
      servers: [slateServer({ connect_url: SLATE_SIGN_IN, accounts: [] })],
    }),
  );

describe("disconnecting an account in the drawer", () => {
  it("is the green success only when the gateway and the vendor confirmed", async () => {
    api.remove = vi.fn(async () => {
      api.catalog = accountGone();
      return answer();
    });
    renderPage();
    const drawer = await disconnectMine();
    const done = await accountsAlert(drawer, DONE);
    expect(done).toHaveTextContent(DONE);
    expect(done.className).toContain("Success");
  });

  it("keeps the local receipt separate from the vendor warning", async () => {
    api.remove = vi.fn(async () => {
      api.catalog = accountGone();
      return answer({ upstream_revocation: "pending" });
    });
    renderPage();
    const drawer = await disconnectMine();
    // The drawer says so, once; nothing is left to retry.
    const alert = await accountsAlert(drawer, VENDOR);
    expect(alert.className).toContain("Warning");
    expect(alert).toHaveTextContent(DONE);
    expect(drawer).not.toHaveTextContent("is disconnected");
    expect(within(drawer).queryByText("Retry disconnect")).toBeNull();
  });

  it("offers Retry disconnect while the gateway's cleanup is pending, and says the success once it is confirmed", async () => {
    let calls = 0;
    api.remove = vi.fn(async () => {
      calls += 1;
      api.catalog = accountGone();
      api.list =
        calls === 1
          ? listOf([
              revoked(SLATE, {
                cleanup_pending: true,
                start: { state: "unavailable", reason: "cleanup_pending" },
                start_url: null,
                disconnect_url: disconnectUrl(SLATE),
              }),
            ])
          : listOf([revoked(SLATE)]);
      return calls === 1
        ? answer({ gateway_synced: false, cleanup_pending: true })
        : answer();
    });
    renderPage();
    const drawer = await disconnectMine();
    expect(await accountsAlert(drawer, GATEWAY)).toBeTruthy();

    await userEvent.click(
      await within(drawer).findByRole("button", { name: "Retry disconnect" }),
    );
    await waitFor(() => expect(api.remove).toHaveBeenCalledTimes(2));
    expect(api.remove).toHaveBeenLastCalledWith(`${ORIGIN}${SLATE_DISCONNECT}`);
    expect(await accountsAlert(drawer, DONE)).toBeTruthy();
    await waitFor(() => expect(within(drawer).queryByText(GATEWAY)).toBeNull());
  });

  it.each([
    ["by the label it has", LABEL, LABEL],
    ["by the app when it has none", "", `${SLATE_NAME} account`],
  ])(
    "names the organization's account %s, not the admin's own, when the gateway has not confirmed its disconnect",
    async (_how, label, name) => {
      api.catalog = catalogWith(
        slateApp({
          servers: [
            slateServer({
              connected: true,
              credential_mode: "shared",
              connect_url: SLATE_SIGN_IN,
              accounts: [slateAccount({ mine: false, scope: "shared", label })],
            }),
          ],
        }),
      );
      api.remove = vi.fn(async () =>
        answer({ gateway_synced: false, cleanup_pending: true }),
      );
      renderPage();
      await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
      const drawer = await screen.findByRole("dialog");
      const accounts = within(drawer).getByRole("region", { name: "Accounts" });
      await userEvent.click(
        within(accounts).getByRole("button", { name: `Disconnect ${name}` }),
      );
      const confirm = (
        await screen.findByText(
          `Disconnect the organization's ${SLATE_NAME} account?`,
        )
      ).closest('[role="dialog"]');
      await userEvent.click(
        within(confirm).getByRole("button", { name: "Disconnect" }),
      );
      const alert = await accountsAlert(drawer, "Disconnect not finished");
      expect(alert).toHaveTextContent(
        `Disconnect not finishedThe organization's ${SLATE_NAME} account is not fully disconnected yet: agents may still use it until Future AGI finishes removing it; use Retry disconnect.`,
      );
    },
  );

  it("names the organization's account when its disconnect fails and the API says nothing", async () => {
    api.catalog = catalogWith(
      slateApp({
        servers: [
          slateServer({
            connected: true,
            credential_mode: "shared",
            connect_url: SLATE_SIGN_IN,
            accounts: [
              slateAccount({ mine: false, scope: "shared", label: "" }),
            ],
          }),
        ],
      }),
    );
    api.remove = vi.fn(() => Promise.reject({ statusCode: 500 }));
    renderPage();
    await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
    const drawer = await screen.findByRole("dialog");
    await userEvent.click(
      within(drawer).getByRole("button", {
        name: `Disconnect ${SLATE_NAME} account`,
      }),
    );
    const confirm = (
      await screen.findByText(
        `Disconnect the organization's ${SLATE_NAME} account?`,
      )
    ).closest('[role="dialog"]');
    await userEvent.click(
      within(confirm).getByRole("button", { name: "Disconnect" }),
    );
    const alert = await accountsAlert(drawer, "could not be disconnected");
    expect(alert).toHaveTextContent(
      `The organization's ${SLATE_NAME} account could not be disconnected.`,
    );
  });
});
