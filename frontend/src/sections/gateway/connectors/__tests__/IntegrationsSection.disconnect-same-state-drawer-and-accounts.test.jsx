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

// A sign-in app's disconnect ends in one state, said in the same words in
// the app's drawer and, once the drawer closes, on the account's row in
// "Your accounts", with the same one next action. While the account's
// cleanup is still pending both say the disconnect is not finished, with
// Retry disconnect and no Connect again; once nothing is pending both are
// settled: the drawer reads Not connected with Connect again, and the
// account leaves "Your accounts".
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

const removedResult = () => ({
  data: {
    status: true,
    result: {
      app: SLATE,
      removed_servers: [SLATE],
      removed_virtual_servers: [SLATE],
      revoked_credentials: [],
      version: 2,
      gateway_synced: true,
    },
  },
});
// The admin's own account right after the app is removed: revoked here,
// its gateway cleanup still pending.
const cleanupPending = (extra = {}) =>
  revoked(SLATE, {
    cleanup_pending: true,
    upstream_revocation: "confirmed",
    start: { state: "unavailable", reason: "server_not_found" },
    start_url: null,
    disconnect_url: disconnectUrl(SLATE),
    ...extra,
  });
const finished = () =>
  revoked(SLATE, {
    upstream_revocation: "confirmed",
    start: { state: "unavailable", reason: "server_not_found" },
    start_url: null,
  });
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
// The gateway still has not confirmed the account's cleanup when it is
// asked again.
const stillPending = (row) =>
  vi.fn(async () => {
    api.list = listOf([row, connected("tickets")]);
    return accountAnswer({ gateway_synced: false, cleanup_pending: true });
  });
const nowFinished = () =>
  vi.fn(async () => {
    api.list = listOf([finished(), connected("tickets")]);
    return accountAnswer();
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

// Disconnects Slate Mail in its drawer and returns the drawer once the
// confirm has closed and the drawer said the outcome.
async function disconnectInDrawer() {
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
  await userEvent.click(
    within(confirm).getByRole("button", { name: "Disconnect for everyone" }),
  );
  await waitFor(() => expect(confirm).not.toBeInTheDocument(), {
    timeout: 5000,
  });
  const notice = await within(drawer).findByTestId(
    "drawer-notice",
    {},
    { timeout: 5000 },
  );
  return { drawer, notice };
}

async function closeDrawer(drawer) {
  await userEvent.click(
    await within(drawer).findByRole(
      "button",
      { name: /close/i },
      { timeout: 5000 },
    ),
  );
}

const UNFINISHED = "Future AGI hasn't confirmed that the disconnect finished.";

beforeEach(() => {
  testNumber += 1;
  snackbars.length = 0;
  window.history.replaceState({}, "", "/integrations");
  api.catalog = catalogWith(
    slateApp({ servers: [slateServer({ connected: true })] }),
  );
  api.list = listOf([connected(SLATE), connected("tickets")]);
  api.remove = vi.fn(async () => {
    api.catalog = catalogWith(slateApp());
    api.list = listOf([cleanupPending(), connected("tickets")]);
    return removedResult();
  });
  api.account = vi.fn();
});

describe("a sign-in app's disconnect whose cleanup is still pending", () => {
  it.each([
    ["the gateway", "confirmed"],
    ["the vendor", "pending"],
  ])(
    "keeps own cleanup distinct from the organization receipt and offers scoped Retry disconnect (%s not confirmed)",
    async (_party, revocation) => {
      const row = cleanupPending({ upstream_revocation: revocation });
      api.remove = vi.fn(async () => {
        api.catalog = catalogWith(slateApp());
        api.list = listOf([row, connected("tickets")]);
        return removedResult();
      });
      api.account = stillPending(row);
      const { drawer, notice } = await disconnectInDrawer();

      // The drawer: not finished, Retry disconnect, Connect again held.
      const said = notice.textContent;
      expect(said).toMatch(UNFINISHED);
      expect(said).not.toMatch(/^Disconnected\./);
      expect(within(drawer).queryByText("Not connected")).toBeNull();
      expect(
        within(drawer).queryByRole("button", { name: "Connect again" }),
      ).toBeNull();
      expect(
        within(drawer).getAllByRole("button", { name: /Retry disconnect/ }),
      ).toHaveLength(1);
      expect(snackbars).toEqual([]);
      expect(api.account).not.toHaveBeenCalled();
      await closeDrawer(drawer);
      const account = await screen.findByTestId(`my-connection-${SLATE}`);
      expect(account).toHaveTextContent(UNFINISHED);
      expect(within(account).getByText("Disconnect not finished")).toBeTruthy();
      expect(
        within(account).getAllByRole("button", { name: /Retry disconnect/ }),
      ).toHaveLength(1);
      expect(
        within(account).queryByRole("button", { name: /^Connect/ }),
      ).toBeNull();
      expect(account).not.toHaveTextContent(/Retry disconnect before/);
      expect(snackbars).toEqual([]);
    },
  );

  it("settles with Connect again once Retry disconnect in the drawer finishes it, and the account leaves Your accounts", async () => {
    api.account = stillPending(cleanupPending());
    const { drawer, notice } = await disconnectInDrawer();
    expect(notice).toHaveTextContent(UNFINISHED);

    api.account = nowFinished();
    await userEvent.click(
      within(drawer).getByRole("button", { name: /Retry disconnect/ }),
    );
    await waitFor(
      () =>
        expect(within(drawer).getByTestId("drawer-notice")).toHaveTextContent(
          `The organization's saved setup for ${SLATE_NAME} was removed.`,
        ),
      { timeout: 5000 },
    );
    expect(api.account).toHaveBeenCalledWith(
      expect.stringContaining(disconnectUrl(SLATE)),
    );
    expect(drawer).not.toHaveTextContent(UNFINISHED);
    expect(
      await within(drawer).findByText("No connection shown"),
    ).toBeVisible();
    expect(
      await within(drawer).findByRole("button", { name: "Connect again" }),
    ).toBeVisible();
    expect(
      within(drawer).queryByRole("button", { name: /Retry disconnect/ }),
    ).toBeNull();

    await closeDrawer(drawer);
    expect(await screen.findByTestId("my-connection-tickets")).toBeTruthy();
    expect(screen.queryByTestId(`my-connection-${SLATE}`)).toBeNull();
    expect(snackbars).toEqual([]);
  });
});

describe("a sign-in app's disconnect with nothing pending", () => {
  it("is settled in the drawer after positive reads, and the obsolete account leaves the strip", async () => {
    api.remove = vi.fn(async () => {
      api.catalog = catalogWith(slateApp());
      api.list = listOf([finished(), connected("tickets")]);
      return removedResult();
    });
    const { drawer, notice } = await disconnectInDrawer();
    expect(notice).toHaveTextContent(
      `The organization's saved setup for ${SLATE_NAME} was removed.`,
    );
    expect(
      await within(drawer).findByText("No connection shown"),
    ).toBeVisible();
    expect(
      await within(drawer).findByRole("button", { name: "Connect again" }),
    ).toBeVisible();
    expect(
      within(drawer).queryByRole("button", { name: /Retry disconnect/ }),
    ).toBeNull();

    await closeDrawer(drawer);
    expect(await screen.findByTestId("my-connection-tickets")).toBeTruthy();
    expect(screen.queryByTestId(`my-connection-${SLATE}`)).toBeNull();
    expect(screen.queryByText(/Retry disconnect/)).toBeNull();
    expect(snackbars).toEqual([]);
  });
});
