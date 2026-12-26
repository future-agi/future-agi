import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

import {
  catalogWith,
  slateAccount,
  slateApp,
  slateProvider,
  slateServer,
  SLATE,
  SLATE_NAME,
} from "../__fixtures__/sign-in";
import {
  connected,
  connection,
  disconnectUrl,
  listOf,
  revoked,
} from "../__fixtures__/my-connections";
import IntegrationsSection from "../IntegrationsSection";

// Disconnecting a sign-in app has one outcome. When the vendor or the
// gateway has not confirmed the cleanup, the drawer the admin is looking at
// says so, in a warning, with Retry disconnect beside it, and no green
// "is disconnected." shows. A confirmed removal stays one success.
const { api, snackbars } = vi.hoisted(() => ({
  api: {
    catalog: null,
    list: null,
    remove: null,
    account: null,
    readCatalog: null,
    configured: true,
    k2Apps: true,
  },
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
              configured: api.configured,
              mode: "per_user",
              registration: "dcr",
              has_secret: false,
              redirect_uri:
                "https://api.example.test/agentcc/mcp/connect/callback/",
              discovery_url: "https://mcp.slate-mail.example.com/mcp",
            },
          },
        };
      return api.readCatalog ? api.readCatalog() : { data: api.catalog };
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
        k2_apps: api.k2Apps,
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

const PENDING =
  "Slate Labs has not confirmed that it removed Future AGI's access.";
const SAID = `The organization's saved setup for ${SLATE_NAME} was removed.`;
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
  api.configured = true;
  api.k2Apps = true;
  api.readCatalog = null;
  window.history.replaceState({}, "", "/integrations");
  api.catalog = catalogWith(
    slateApp({ servers: [slateServer({ connected: true })] }),
  );
  api.list = listOf([connected(SLATE)]);
  api.account = vi.fn();
});

describe("an OAuth disconnect the vendor has not confirmed", () => {
  beforeEach(() => {
    api.remove = vi.fn(async () => {
      api.catalog = catalogWith(slateApp());
      api.list = listOf([cleanupPending()]);
      return removedResult();
    });
  });

  it("says it once in the drawer, naming the vendor, with Retry disconnect and no Connect again while its cleanup is pending", async () => {
    const { drawer, confirm } = await disconnect();
    await userEvent.click(
      within(confirm).getByRole("button", { name: "Disconnect for everyone" }),
    );
    // The drawer's roles are read once the confirm has closed.
    await waitFor(() => expect(confirm).not.toBeInTheDocument(), {
      timeout: 5000,
    });
    const notice = await within(drawer).findByTestId("drawer-notice");
    expect(snackbars).toEqual([]);
    expect(notice).toHaveTextContent(
      "Future AGI hasn't confirmed that the disconnect finished.",
    );
    expect(drawer).toHaveTextContent(PENDING);
    expect(drawer).not.toHaveTextContent("Agents may still have access");
    expect(api.account).not.toHaveBeenCalled();
    expect(
      within(drawer).getByRole("button", { name: /Retry disconnect/ }),
    ).toBeVisible();
    expect(
      within(drawer).queryByRole("button", { name: "Connect again" }),
    ).toBeNull();
    expect(
      within(drawer).queryByText(/Connecting again starts a fresh setup/),
    ).toBeNull();
  });

  it("asks again for the account's cleanup on its own and ends in one success once it is confirmed", async () => {
    api.account = vi.fn(async () => {
      api.list = listOf([finished()]);
      return {
        data: {
          status: true,
          result: {
            server_id: SLATE,
            disconnected: true,
            gateway_synced: true,
            cleanup_pending: false,
            upstream_revocation: "confirmed",
          },
        },
      };
    });
    const { drawer, confirm } = await disconnect();
    await userEvent.click(
      within(confirm).getByRole("button", { name: "Disconnect for everyone" }),
    );
    await userEvent.click(
      await within(drawer).findByRole("button", { name: "Retry disconnect" }),
    );
    const done = await within(drawer).findByTestId("drawer-notice");
    expect(api.account).toHaveBeenCalledWith(
      expect.stringContaining(disconnectUrl(SLATE)),
    );
    expect(done).toHaveTextContent(SAID);
    expect(done).toHaveTextContent(SAID);
    expect(snackbars).toEqual([]);
  });
});

describe("an OAuth disconnect that is confirmed", () => {
  it("stays one success with no warning in the drawer", async () => {
    api.remove = vi.fn(async () => {
      api.catalog = catalogWith(slateApp());
      api.list = listOf([finished()]);
      return removedResult();
    });
    const { drawer, confirm } = await disconnect();
    await userEvent.click(
      within(confirm).getByRole("button", { name: "Disconnect for everyone" }),
    );
    const done = await within(drawer).findByTestId("drawer-notice");
    expect(done).toHaveTextContent(SAID);
    expect(snackbars).toEqual([]);
    expect(within(drawer).queryByText(new RegExp(PENDING))).toBeNull();
  });
});

describe("the disconnect confirm of a sign-in app", () => {
  it("lists known losses without inferring a member count or vendor action", async () => {
    const provider = slateProvider({ connect: { configure_oauth: true } });
    api.catalog = catalogWith(
      slateApp({
        providers: [provider],
        servers: [
          slateServer({
            connected: true,
            accounts: [
              slateAccount(),
              slateAccount({
                id: "6f1c2a9e-0000-4000-8000-000000000002",
                label: "ben@slate-mail.example.com",
                mine: false,
              }),
              slateAccount({
                id: "6f1c2a9e-0000-4000-8000-000000000003",
                label: "old@slate-mail.example.com",
                mine: false,
                status: "revoked",
              }),
            ],
          }),
        ],
      }),
    );
    const { confirm } = await disconnect();
    const items = within(confirm)
      .getAllByRole("listitem")
      .map((item) => item.textContent);
    expect(items).toEqual([
      `Everyone’s gateway sign-ins for ${SLATE_NAME}, including yours.`,
      `The organization's OAuth setup for ${SLATE_NAME}.`,
      `${SLATE} — impact could not be confirmed`,
    ]);
    expect(confirm).toHaveTextContent(
      "Vendor accounts and data will not be deleted.",
    );
    expect(confirm).toHaveTextContent(
      "Agents may still have access until the gateway confirms the change.",
    );
    // A list, not one run-on sentence.
    expect(confirm).not.toHaveTextContent(
      /\b\d+ (other )?members?\b|publisher|Slate Labs/i,
    );
    expect(
      within(confirm).getByRole("button", { name: "Cancel" }),
    ).toBeVisible();
  });

  it("names the reader's own account and every other one, from the card the API sends", async () => {
    // The real card: no `accounts` on the server; the reader's own account
    // is their row in "Your accounts".
    const provider = slateProvider({ connect: { configure_oauth: true } });
    api.catalog = catalogWith(
      slateApp({
        providers: [provider],
        servers: [slateServer({ connected: true })],
      }),
    );
    const { confirm } = await disconnect();
    expect(
      within(confirm)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual([
      `Everyone’s gateway sign-ins for ${SLATE_NAME}, including yours.`,
      `The organization's OAuth setup for ${SLATE_NAME}.`,
      `${SLATE} — impact could not be confirmed`,
    ]);
  });

  it("names the organization's one account of a shared app, and no OAuth setup it does not have", async () => {
    api.list = listOf([]);
    api.catalog = catalogWith(
      slateApp({
        servers: [
          slateServer({
            connected: true,
            credential_mode: "shared",
            accounts: [slateAccount({ mine: false, scope: "shared" })],
          }),
        ],
      }),
    );
    const { confirm } = await disconnect();
    expect(
      within(confirm)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual([
      `Any gateway sign-ins people made for ${SLATE_NAME}.`,
      `The organization’s shared gateway sign-in for ${SLATE_NAME}.`,
      `${SLATE} — impact could not be confirmed`,
    ]);
  });
});

describe("Your accounts after a disconnect in the drawer", () => {
  it("drops the app's row at once, and lists it again once the drawer closes while its cleanup is still not confirmed", async () => {
    api.list = listOf([connected(SLATE)]);
    api.remove = vi.fn(async () => {
      api.catalog = catalogWith(slateApp());
      api.list = listOf([cleanupPending()]);
      return removedResult();
    });
    const { drawer, confirm } = await disconnect();
    expect(screen.getByTestId(`my-connection-${SLATE}`)).toBeTruthy();
    await userEvent.click(
      within(confirm).getByRole("button", { name: "Disconnect for everyone" }),
    );
    await waitFor(() => expect(confirm).not.toBeInTheDocument(), {
      timeout: 5000,
    });
    await within(drawer).findByTestId("drawer-notice");
    // One sentence, in the drawer: no row behind it and no toast.
    expect(screen.queryByTestId(`my-connection-${SLATE}`)).toBeNull();
    expect(screen.queryByTestId("my-connections")).toBeNull();
    expect(snackbars).toEqual([]);

    // Closed, the drawer no longer says it: the row is the place to retry.
    await userEvent.click(
      within(drawer).getByRole("button", { name: /close/i }),
    );
    expect(
      await screen.findByTestId(`my-connection-${SLATE}`),
    ).toHaveTextContent("Retry disconnect");
  });
});

const setupReceipt = `The organization's saved setup for ${SLATE_NAME} was removed.`;
const pushReceipt = "The gateway confirmed the configuration update.";
const oauthProvider = () =>
  slateProvider({ connect: { configure_oauth: true } });
const keyProvider = (kind = "api_key") => ({
  ...slateProvider(),
  credential: { mode: kind === "none" ? "none" : "shared", kind },
  id: kind,
});
const keyServer = (kind = "api_key") =>
  slateServer({
    provider: kind,
    credential_mode: kind === "none" ? "none" : "shared",
    server_id: "org-key-server",
  });
const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
};
async function openReview(action, title, keyboard = false) {
  renderPage();
  await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
  const drawer = await screen.findByRole("dialog");
  const opener = await within(drawer).findByRole("button", { name: action });
  if (keyboard) {
    opener.focus();
    await userEvent.keyboard("{Enter}");
  } else await userEvent.click(opener);
  return {
    drawer,
    opener,
    review: await screen.findByRole("dialog", { name: title }),
  };
}

it.each([
  [
    "key",
    [keyProvider()],
    [keyServer()],
    "Disconnect app",
    "Disconnect Slate Mail?",
    "Disconnect app",
    "Disconnecting…",
    true,
  ],
  [
    "no-auth",
    [keyProvider("none")],
    [keyServer("none")],
    "Disconnect app",
    "Disconnect Slate Mail?",
    "Disconnect app",
    "Disconnecting…",
    false,
  ],
  [
    "unsigned OAuth",
    [oauthProvider()],
    [slateServer()],
    "Remove setup",
    "Remove the organization's setup for Slate Mail?",
    "Remove setup for everyone",
    "Removing setup…",
    undefined,
  ],
  [
    "mixed methods",
    [oauthProvider(), keyProvider()],
    [slateServer(), keyServer()],
    "Disconnect for everyone",
    "Disconnect Slate Mail for everyone?",
    "Disconnect for everyone",
    "Disconnecting…",
    true,
  ],
])(
  "G-352 reports only proved local and gateway outcomes for %s",
  async (_, providers, servers, action, title, confirm, pending, synced) => {
    const write = deferred();
    api.catalog = catalogWith(slateApp({ providers, servers }));
    api.list = listOf([connection(SLATE)]);
    api.remove = vi.fn(() => write.promise);
    const opened = await openReview(action, title, action === "Disconnect app");
    const { drawer, opener } = opened;
    let { review } = opened;
    if (action === "Disconnect app") {
      const cancel = within(review).getByRole("button", { name: "Cancel" });
      expect(cancel).toHaveFocus();
      await userEvent.tab();
      expect(
        within(review).getByRole("button", { name: confirm }),
      ).toHaveFocus();
      await userEvent.tab({ shift: true });
      expect(cancel).toHaveFocus();
      await userEvent.keyboard("{Escape}");
      await waitFor(() => expect(opener).toHaveFocus());
      expect(api.remove).not.toHaveBeenCalled();
      await userEvent.keyboard("{Enter}");
      review = await screen.findByRole("dialog", { name: title });
    }
    expect(review).toHaveTextContent(
      `This will remove all of your organization’s saved connections and app-specific setup for ${SLATE_NAME}.`,
    );
    expect(review).toHaveTextContent(
      `Agents may still have access until the gateway confirms the change.`,
    );
    const confirmButton = within(review).getByRole("button", { name: confirm });
    await userEvent.click(confirmButton);
    fireEvent.click(confirmButton);
    fireEvent.keyDown(confirmButton, { key: "Enter" });
    expect(await within(drawer).findByText(pending)).toBeVisible();
    expect(within(drawer).getByTestId("drawer-notice")).toHaveAttribute(
      "aria-busy",
      "true",
    );
    expect(drawer).not.toHaveTextContent(setupReceipt);
    expect(drawer).not.toHaveTextContent(pushReceipt);
    expect(
      within(drawer).queryByRole("button", { name: "Connect again" }),
    ).toBeNull();
    api.catalog = catalogWith(slateApp({ providers }));
    api.configured = false;
    api.list = listOf([]);
    write.resolve(removedResult({ gateway_synced: synced }));
    expect(await within(drawer).findByText(setupReceipt)).toBeVisible();
    if (synced)
      await waitFor(() =>
        expect(within(drawer).getByText(pushReceipt)).toBeVisible(),
      );
    else expect(drawer).not.toHaveTextContent(pushReceipt);
    expect(drawer).not.toHaveTextContent(
      /agents can no longer|saved sign-in.*removed/i,
    );
    expect(api.remove).toHaveBeenCalledExactlyOnceWith(
      `/agentcc/connectors/apps/${SLATE}/add/`,
    );
    expect(api.account).not.toHaveBeenCalled();
    expect(snackbars).toEqual([]);
  },
);

it.each(["failed", "recreated", "absent"])(
  "G-335 waits for fresh inventory before a settled receipt: %s",
  async (after) => {
    const inventory = deferred();
    api.remove = vi.fn(async () => {
      api.readCatalog = () => inventory.promise;
      api.list = listOf([]);
      api.configured = false;
      return removedResult();
    });
    const { drawer, review } = await openReview(
      "Disconnect for everyone",
      "Disconnect Slate Mail for everyone?",
    );
    await userEvent.click(
      within(review).getByRole("button", { name: "Disconnect for everyone" }),
    );
    expect(await within(drawer).findByText(setupReceipt)).toBeVisible();
    expect(drawer).not.toHaveTextContent("No connection shown");
    expect(
      within(drawer).queryByRole("button", { name: "Connect again" }),
    ).toBeNull();
    if (after === "failed")
      inventory.reject(new Error("Inventory unavailable"));
    else
      inventory.resolve({
        data: after === "absent" ? catalogWith(slateApp()) : api.catalog,
      });
    if (after === "absent") {
      expect(
        await within(drawer).findByText("No connection shown"),
      ).toBeVisible();
      expect(
        within(drawer).getByRole("button", { name: "Connect again" }),
      ).toBeVisible();
      expect(drawer).toHaveTextContent(
        "Removed sign-ins and tool rules are not restored.",
      );
      await userEvent.click(
        within(drawer).getByRole("button", { name: "Close" }),
      );
      await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
      const reopened = await screen.findByRole("dialog");
      expect(
        await within(reopened).findByText(
          "This starts a fresh setup. If this app's setup was removed before, connecting it again does not restore old sign-ins or tool rules.",
        ),
      ).toBeVisible();
      expect(reopened).not.toHaveTextContent(setupReceipt);
    } else {
      expect(
        await within(drawer).findByRole("button", {
          name: "Back to Connectors",
        }),
      ).toBeVisible();
      expect(drawer).not.toHaveTextContent("No connection shown");
      expect(
        within(drawer).queryByRole("button", { name: "Connect again" }),
      ).toBeNull();
    }
    expect(api.remove).toHaveBeenCalledTimes(1);
  },
);

it("G-329 reviews only visible examples and dispatches the org-wide app DELETE once", async () => {
  api.k2Apps = false;
  const filteredProvider = { ...oauthProvider(), id: "arcade" };
  const hidden = slateServer({
    provider: "arcade",
    server_id: "hidden-same-app",
  });
  const other = {
    ...slateApp({ servers: [slateServer({ server_id: "other-server" })] }),
    id: "other-app",
    name: "Another App",
  };
  const visible = slateApp({
    providers: [keyProvider(), filteredProvider],
    servers: [keyServer(), hidden],
  });
  api.catalog = catalogWith(visible, other);
  api.remove = vi.fn(async () => {
    api.catalog = catalogWith({ ...visible, servers: [] }, other);
    return removedResult({
      removed_servers: ["org-key-server", "hidden-same-app"],
    });
  });
  const { drawer, review } = await openReview(
    "Disconnect for everyone",
    "Disconnect Slate Mail for everyone?",
  );
  expect(review).toHaveTextContent(
    "The catalog may not show every connection method this removes.",
  );
  expect(review).toHaveTextContent("Future AGI removes the stored key.");
  expect(review).not.toHaveTextContent(
    /hidden-same-app|organization's OAuth setup|Another App/,
  );
  await userEvent.click(
    within(review).getByRole("button", { name: "Disconnect for everyone" }),
  );
  expect(await within(drawer).findByText(setupReceipt)).toBeVisible();
  expect(api.remove).toHaveBeenCalledExactlyOnceWith(
    `/agentcc/connectors/apps/${SLATE}/add/`,
  );
  expect(api.account).not.toHaveBeenCalled();
  await userEvent.click(within(drawer).getByRole("button", { name: "Close" }));
  expect(await screen.findByTestId("row-other-app")).toBeVisible();
});

it.each([null, "active"])(
  "keeps header, configured Advanced, keyboard review and receipt aligned for own status %s",
  async (status) => {
    const setupOnly = status === null;
    const action = setupOnly ? "Remove setup" : "Disconnect for everyone";
    const confirm = setupOnly ? "Remove setup for everyone" : action;
    const title = setupOnly
      ? "Remove the organization's setup for Slate Mail?"
      : "Disconnect Slate Mail for everyone?";
    api.catalog = catalogWith(
      slateApp({ providers: [oauthProvider()], servers: [slateServer()] }),
    );
    api.list = listOf([connection(SLATE, { status })]);
    api.remove = vi.fn(async () => {
      api.catalog = catalogWith(slateApp({ providers: [oauthProvider()] }));
      api.list = listOf([]);
      api.configured = false;
      return removedResult({ gateway_synced: undefined });
    });
    renderPage();
    await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
    const drawer = await screen.findByRole("dialog");
    const opener = await within(drawer).findByRole("button", { name: action });
    expect(
      within(drawer).getByText("This affects everyone in your organization."),
    ).toBeVisible();
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Advanced" }),
    );
    expect(
      within(drawer).getByText(
        `To change the provider, client or account mode, choose ${action}, then set up the app again.`,
      ),
    ).toBeVisible();
    opener.focus();
    await userEvent.keyboard("{Enter}");
    let review = await screen.findByRole("dialog", { name: title });
    const cancel = within(review).getByRole("button", { name: "Cancel" });
    expect(cancel).toHaveFocus();
    await userEvent.tab();
    expect(within(review).getByRole("button", { name: confirm })).toHaveFocus();
    await userEvent.tab();
    expect(within(review).getByRole("button", { name: "Close" })).toHaveFocus();
    await userEvent.tab({ shift: true });
    expect(within(review).getByRole("button", { name: confirm })).toHaveFocus();
    expect(review).toHaveTextContent(/gateway sign-ins.*Slate Mail/i);
    expect(review).toHaveTextContent(
      /removed sign-ins and tool rules are not restored/i,
    );
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(opener).toHaveFocus());
    expect(api.remove).not.toHaveBeenCalled();
    await userEvent.keyboard("{Enter}");
    review = await screen.findByRole("dialog", { name: title });
    await userEvent.click(
      within(review).getByRole("button", { name: confirm }),
    );
    expect(await within(drawer).findByText(setupReceipt)).toBeVisible();
    expect(api.remove).toHaveBeenCalledTimes(1);
  },
);
