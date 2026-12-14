import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, render, screen, waitFor, within } from "src/utils/test-utils";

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
import connectedCatalog from "../__fixtures__/catalog-acme-connected.json";

// Disconnecting a sign-in app has one outcome. When the vendor or the
// gateway has not confirmed the cleanup, the drawer the admin is looking at
// says so, in a warning, with Retry disconnect beside it, and no green
// "is disconnected." shows. A confirmed removal stays one success.
const { api, snackbars } = vi.hoisted(() => ({
  api: { catalog: null, list: null, remove: null, account: null, config: null },
  snackbars: [],
}));

vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => api.config,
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
    orgLevel: 15,
    currentOrganizationId: testOrgId(),
    selectedOrganization: { id: testOrgId() },
  }),
}));

const removedResult = (extra = {}) => ({
  data: {
    status: true,
    result: {
      app: SLATE,
      removed_servers: [SLATE],
      removed_virtual_servers: [SLATE],
      revoked_credentials: [],
      version: 2,
      gateway_synced: true,
      ...extra,
    },
  },
});
// The admin's own account right after the app is removed: revoked here,
// the vendor has not confirmed and gateway cleanup is pending.
const cleanupPending = () =>
  revoked(SLATE, {
    cleanup_pending: true,
    upstream_revocation: "pending",
    start: { state: "unavailable", reason: "server_not_found" },
    start_url: null,
    disconnect_url: disconnectUrl(SLATE),
  });
const finished = () =>
  revoked(SLATE, {
    upstream_revocation: "confirmed",
    start: { state: "unavailable", reason: "server_not_found" },
    start_url: null,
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
  const page = () => (
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>
  );
  const rendered = render(page());
  return () => rendered.rerender(page());
}

async function disconnect() {
  renderPage();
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
  return { drawer, confirm };
}

beforeEach(() => {
  testNumber += 1;
  snackbars.length = 0;
  window.history.replaceState({}, "", "/integrations");
  api.catalog = catalogWith(
    slateApp({ servers: [slateServer({ connected: true })] }),
  );
  api.list = listOf([connected(SLATE)]);
  api.account = vi.fn();
  api.config = { data: { version: 1, mcp: { enabled: true } } };
});

const SAID = `The organization's saved setup for ${SLATE_NAME} was removed.`;
const accountAnswer = (extra = {}) => ({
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

async function confirmDisconnect() {
  const { drawer, confirm } = await disconnect();
  await userEvent.click(
    within(confirm).getByRole("button", { name: "Disconnect for everyone" }),
  );
  // The confirm has left before the drawer is read: until then the drawer
  // is hidden from accessibility queries.
  await waitFor(() => expect(confirm).not.toBeInTheDocument(), {
    timeout: 5000,
  });
  return drawer;
}

describe("the end state of a sign-in app's disconnect", () => {
  it("settles with one Connect again only after explicit own cleanup", async () => {
    api.remove = vi.fn(async () => {
      api.catalog = catalogWith(slateApp());
      api.list = listOf([cleanupPending()]);
      return removedResult();
    });
    // The gateway's own cleanup of the account is asked again at once, and
    // this time it is done.
    api.account = vi.fn(async () => {
      api.list = listOf([finished()]);
      return accountAnswer();
    });
    const drawer = await confirmDisconnect();
    expect(api.account).not.toHaveBeenCalled();
    await userEvent.click(
      await within(drawer).findByRole("button", { name: "Retry disconnect" }),
    );
    const notice = await within(drawer).findByTestId(
      "drawer-notice",
      {},
      { timeout: 5000 },
    );
    expect(notice).toHaveTextContent(SAID);
    expect(api.account).toHaveBeenCalledWith(
      expect.stringContaining(disconnectUrl(SLATE)),
    );
    expect(within(drawer).getAllByText(SAID)).toHaveLength(1);
    expect(snackbars).toEqual([]);
    expect(drawer).not.toHaveTextContent(
      "Future AGI hasn't confirmed that the disconnect finished.",
    );
    expect(
      within(drawer).queryByRole("button", { name: "Retry disconnect" }),
    ).toBeNull();
    expect(
      within(drawer).queryByRole("button", { name: "Set up again" }),
    ).toBeNull();
    expect(
      await within(drawer).findByText("No connection shown"),
    ).toBeVisible();
    expect(
      await within(drawer).findByRole("button", { name: "Connect again" }),
    ).toBeVisible();
  });

  it("reports a vendor-only warning independently of the confirmed push and allows eligible setup", async () => {
    api.remove = vi.fn(async () => {
      api.catalog = catalogWith(slateApp());
      api.list = listOf([
        revoked(SLATE, {
          upstream_revocation: "unconfirmed",
          start: { state: "unavailable", reason: "server_not_found" },
          start_url: null,
        }),
      ]);
      return removedResult();
    });
    const drawer = await confirmDisconnect();
    expect(await within(drawer).findByText(SAID)).toBeVisible();
    expect(
      await within(drawer).findByText(
        "The gateway confirmed the configuration update.",
      ),
    ).toBeVisible();
    expect(
      within(drawer).getByText(
        "Slate Labs has not confirmed that it removed Future AGI's access. You can check access in your Slate Labs account settings.",
      ),
    ).toBeVisible();
    expect(drawer).not.toHaveTextContent("Agents may still have access");
    expect(
      await within(drawer).findByRole("button", { name: "Connect again" }),
    ).toBeVisible();
    expect(api.account).not.toHaveBeenCalled();
    expect(snackbars).toEqual([]);
  });

  it("opens the setup again from Connect again", async () => {
    api.remove = vi.fn(async () => {
      api.catalog = catalogWith(slateApp());
      api.list = listOf([finished()]);
      return removedResult();
    });
    const drawer = await confirmDisconnect();
    await within(drawer).findByTestId("drawer-notice", {}, { timeout: 5000 });
    await userEvent.click(
      await within(drawer).findByRole("button", { name: "Connect again" }),
    );
    expect(
      within(drawer).queryByRole("button", { name: "Connect again" }),
    ).toBeNull();
  });
});

describe("Your accounts after a sign-in app's disconnect", () => {
  it("drops the app's account for good, also once the drawer closes, when the vendor did not confirm", async () => {
    api.list = listOf([connected(SLATE), connected("tickets")]);
    api.remove = vi.fn(async () => {
      api.catalog = catalogWith(slateApp());
      api.list = listOf([
        revoked(SLATE, {
          upstream_revocation: "unconfirmed",
          start: { state: "unavailable", reason: "server_not_found" },
          start_url: null,
        }),
        connected("tickets"),
      ]);
      return removedResult();
    });
    const drawer = await confirmDisconnect();
    await within(drawer).findByText("No connection shown");
    expect(screen.queryByTestId(`my-connection-${SLATE}`)).toBeNull();
    // The confirm is gone before the drawer's Close can be reached.
    await userEvent.click(
      await within(drawer).findByRole(
        "button",
        { name: /close/i },
        { timeout: 5000 },
      ),
    );
    expect(await screen.findByTestId("my-connection-tickets")).toBeTruthy();
    expect(screen.queryByTestId(`my-connection-${SLATE}`)).toBeNull();
    expect(snackbars).toEqual([]);
  });
});

it("removes the last confirmed app from Connected and reports the saved organization switch", async () => {
  api.catalog = JSON.parse(JSON.stringify(connectedCatalog));
  api.list = listOf([]);
  const id = "acme-docs";
  const before = api.catalog.results.find((app) => app.id === id);
  let finishRemove;
  api.remove = vi.fn(
    () =>
      new Promise((resolve) => {
        finishRemove = resolve;
      }),
  );
  const refresh = renderPage(before);
  const user = userEvent.setup();
  const connectedView = (count) =>
    screen.getByRole("button", { name: `Connected (${count})` });
  await user.click(
    await screen.findByRole("button", { name: "Connected (1)" }),
  );
  await user.click(screen.getByTestId(`row-${id}`));
  const drawer = await screen.findByRole("dialog");
  await user.click(
    within(drawer).getByRole("button", { name: "Disconnect app" }),
  );
  const confirmation = await screen.findByRole("dialog", {
    name: `Disconnect ${before.name}?`,
  });
  await user.click(
    within(confirmation).getByRole("button", { name: "Disconnect app" }),
  );
  await waitFor(() => expect(api.remove).toHaveBeenCalledTimes(1));
  expect(api.catalog.results.find((app) => app.id === id)).toBe(before);
  expect(screen.queryByTestId(`row-${id}`)).toBeNull();
  await act(async () => {
    api.catalog.results = api.catalog.results.map((app) =>
      app.id === id ? { ...app, servers: [] } : app,
    );
    finishRemove(
      removedResult({
        app: id,
        removed_servers: [before.servers[0].server_id],
      }),
    );
  });
  const receipt = await within(drawer).findByTestId("drawer-notice");
  expect(receipt).toHaveTextContent(
    `The organization's saved setup for ${before.name} was removed.`,
  );
  expect(receipt).toHaveTextContent(
    "The gateway confirmed the configuration update.",
  );
  await user.click(within(drawer).getByRole("button", { name: /close/i }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await user.click(connectedView(0));
  expect(screen.queryByTestId(`row-${id}`)).toBeNull();
  expect(
    screen.getByRole("heading", { name: "No confirmed connections" }),
  ).toBeVisible();
  expect(
    screen.queryByRole("heading", { name: "No apps connected" }),
  ).toBeNull();
  expect(
    screen.getByText("Connectors are still on for this organization."),
  ).toBeVisible();
  api.config = { isError: true };
  refresh();
  expect(
    screen.getByText("We could not check whether connectors are on."),
  ).toBeVisible();
  expect(
    screen.queryByText("Connectors are still on for this organization."),
  ).toBeNull();
  await user.click(screen.getByRole("button", { name: "Browse all apps" }));
  expect(screen.getByTestId(`row-${id}`)).toBeVisible();
  expect(api.remove).toHaveBeenCalledTimes(1);
  expect(api.account).not.toHaveBeenCalled();
});

it("does not say the saved switch is still on after an unproved app removal", async () => {
  api.catalog = JSON.parse(JSON.stringify(connectedCatalog));
  api.list = listOf([]);
  const id = "acme-docs";
  const before = api.catalog.results.find((app) => app.id === id);
  api.remove = vi.fn(async () => {
    api.catalog.results = api.catalog.results.map((app) =>
      app.id === id ? { ...app, servers: [] } : app,
    );
    // No removed servers: the response proves nothing about the removal.
    return { data: { status: true, result: { app: id } } };
  });
  renderPage(before);
  const user = userEvent.setup();
  await user.click(
    await screen.findByRole("button", { name: "Connected (1)" }),
  );
  await user.click(screen.getByTestId(`row-${id}`));
  const drawer = await screen.findByRole("dialog");
  await user.click(
    within(drawer).getByRole("button", { name: "Disconnect app" }),
  );
  const confirmation = await screen.findByRole("dialog", {
    name: `Disconnect ${before.name}?`,
  });
  await user.click(
    within(confirmation).getByRole("button", { name: "Disconnect app" }),
  );
  await waitFor(() => expect(api.remove).toHaveBeenCalledTimes(1));
  await waitFor(() =>
    expect(
      within(drawer).queryByText(
        `The organization's saved setup for ${before.name} was removed.`,
      ),
    ).toBeNull(),
  );
  await user.click(within(drawer).getByRole("button", { name: /close/i }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(
    screen.queryByText("Connectors are still on for this organization."),
  ).toBeNull();
  expect(api.remove).toHaveBeenCalledTimes(1);
});
