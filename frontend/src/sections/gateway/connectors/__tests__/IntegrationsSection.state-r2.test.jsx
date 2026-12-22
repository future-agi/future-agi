import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "src/utils/test-utils";

import noneAdded from "../__fixtures__/catalog-none-added.json";
import {
  SLATE,
  SLATE_NAME,
  catalogWith,
  slateApp,
  slateServer,
} from "../__fixtures__/sign-in";
import IntegrationsSection from "../IntegrationsSection";

// Apps whose account is a sign-in (OAuth) rather than a key. The catalog
// answers here are hand-written to the contract in connect-flow.js (see
// __fixtures__/sign-in.js); the key apps beside them are the catalog API's
// own answers.

const { api, org, snackbars, browser } = vi.hoisted(() => ({
  api: { catalog: null, post: null, remove: null, reads: [] },
  org: { level: 8 },
  snackbars: [],
  browser: { opened: [] },
}));

// MCP is on for the organization here, so connecting never turns it on
// (IntegrationsSection.mcp-turn-on.test.jsx covers MCP off).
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
// Where the page sends the browser to sign in, recorded instead of followed.
vi.mock("../connect-flow", async (importOriginal) => ({
  ...(await importOriginal()),
  openSignIn: (url) => browser.opened.push(url),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: async (...args) => {
      api.reads.push(args[0]);
      return {
        data:
          args[0] === "/agentcc/mcp/connect/"
            ? { status: true, result: { connections: [] } }
            : api.catalog,
      };
    },
    post: (...args) => api.post(...args),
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

const clone = (value) => JSON.parse(JSON.stringify(value));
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

async function openApp(appId) {
  await userEvent.click(await screen.findByTestId(`row-${appId}`));
  return screen.findByRole("dialog");
}

beforeEach(() => {
  testNumber += 1;
  org.level = 8;
  snackbars.length = 0;
  browser.opened.length = 0;
  api.catalog = clone(noneAdded);
  api.reads = [];
  window.history.pushState({}, "", "/");
  api.post = vi.fn(async (url) => {
    throw new Error(`unexpected POST ${url}`);
  });
  api.remove = vi.fn(async (url) => {
    throw new Error(`unexpected DELETE ${url}`);
  });
});

// What the console does when the sign-in's callback page sends the browser
// back (?app=<id>&signin=<reason>): it opens the app, reads the catalog and
// the person's accounts afresh, and says what happened, once.
describe("coming back from a sign-in", () => {
  const land = (reason) =>
    window.history.pushState({}, "", `/?app=${SLATE}&signin=${reason}`);
  const catalogWithSlate = (servers = []) => catalogWith(slateApp({ servers }));

  it("opens the app, refreshes its state and reports an unverified return once", async () => {
    api.catalog = catalogWithSlate([slateServer({ connected: true })]);
    land("connected");
    renderPage();
    const drawer = await screen.findByRole("dialog");
    // One inline notice; the URL did not verify storage or gateway access.
    await waitFor(() => expect(window.location.search).not.toContain("signin"));
    await waitFor(() =>
      expect(
        within(drawer).getAllByText(
          "We couldn't check whether your sign-in was saved.",
        ),
      ).toHaveLength(1),
    );
    expect(snackbars).toEqual([]);
    expect(within(drawer).getByTestId("drawer-notice")).toBeVisible();
    expect(
      within(drawer).queryByRole("button", {
        name: `Sign in to ${SLATE_NAME}`,
      }),
    ).toBeNull();
    // One read to show the page, one more because a sign-in just finished.
    await waitFor(() => expect(api.reads.length).toBeGreaterThanOrEqual(2));
    // The reason is spent: reloading does not say it again.
    expect(window.location.search).not.toContain("signin");
    expect(window.location.search).toContain(`app=${SLATE}`);
  });

  it("says plainly that a decline connected nothing", async () => {
    api.catalog = catalogWithSlate();
    land("denied");
    renderPage();
    const drawer = await screen.findByRole("dialog");
    // Said in the drawer, where it stays, not in a toast that goes away.
    const notice = await within(drawer).findByTestId("drawer-notice");
    expect(notice.textContent).toBe(
      "This sign-in did not finish. It did not connect a new account.",
    );
    expect(notice.className).toContain("Info");
    expect(snackbars).toEqual([]);
  });

  it("does not confirm sign-in from an unverified gateway error hint", async () => {
    api.catalog = catalogWithSlate([slateServer()]);
    land("gateway_unreachable");
    renderPage();
    const drawer = await screen.findByRole("dialog");
    const notice = await within(drawer).findByTestId("drawer-notice");
    expect(notice.textContent).toBe(
      "We couldn't check whether your sign-in was saved.",
    );
    expect(notice.className).toContain("Info");
    expect(snackbars).toEqual([]);
  });

  it("uses the plain failure for the named exchange refusal", async () => {
    api.catalog = catalogWithSlate();
    land("exchange_failed");
    renderPage();
    const drawer = await screen.findByRole("dialog");
    const notice = await within(drawer).findByTestId("drawer-notice");
    expect(notice.textContent).toBe(
      "The sign-in didn't finish. Start a new sign-in.",
    );
    expect(notice.className).toContain("Warning");
    expect(snackbars).toEqual([]);
  });

  it("says nothing when the address names no sign-in result", async () => {
    api.catalog = catalogWithSlate();
    window.history.pushState({}, "", `/?app=${SLATE}`);
    renderPage();
    await screen.findByRole("dialog");
    expect(snackbars).toHaveLength(0);
  });
});

describe("Disconnect in the drawer", () => {
  const removed = {
    status: true,
    result: {
      app: SLATE,
      removed_servers: [SLATE],
      removed_virtual_servers: [SLATE],
      revoked_credentials: [],
      version: 2,
      gateway_synced: true,
    },
  };

  it("discloses the impact on everyone when the admin is not signed in and other sign-ins are unknown", async () => {
    api.catalog = catalogWith(slateApp({ servers: [slateServer()] }));
    api.remove = vi.fn(async () => {
      api.catalog = catalogWith(slateApp({ servers: [] }));
      return { data: clone(removed) };
    });
    renderPage();
    const drawer = await openApp(SLATE);
    expect(
      within(drawer).queryByRole("button", { name: "Remove setup" }),
    ).toBeNull();
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Disconnect for everyone" }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Disconnect Slate Mail for everyone?",
    });
    expect(confirm).toHaveTextContent(
      `Any gateway sign-ins people made for ${SLATE_NAME}.`,
    );
    expect(confirm).not.toHaveTextContent("No one has signed in");
    await userEvent.click(
      within(confirm).getByRole("button", { name: "Disconnect for everyone" }),
    );
    await waitFor(() => expect(api.remove).toHaveBeenCalledTimes(1));
    const notice = await within(drawer).findByTestId("drawer-notice");
    expect(notice).toHaveTextContent(
      `The organization's saved setup for ${SLATE_NAME} was removed.`,
    );
    await waitFor(() =>
      expect(within(drawer).getByTestId("drawer-notice")).toHaveClass(
        "MuiAlert-colorSuccess",
      ),
    );
    expect(snackbars).toEqual([]);
  });

  it("stays for a connected app", async () => {
    api.catalog = catalogWith(
      slateApp({ servers: [slateServer({ connected: true })] }),
    );
    renderPage();
    const drawer = await openApp(SLATE);
    expect(
      within(drawer).getByRole("button", { name: "Disconnect for everyone" }),
    ).toBeTruthy();
    expect(
      within(drawer).queryByRole("button", { name: "Remove setup" }),
    ).toBeNull();
  });

  it("gives one result when the gateway has not confirmed it, never a success beside it", async () => {
    api.catalog = catalogWith(
      slateApp({ servers: [slateServer({ connected: true })] }),
    );
    api.remove = vi.fn(async () => {
      // The catalog still lists the app, with nothing added.
      api.catalog = catalogWith(slateApp({ servers: [] }));
      return {
        data: {
          ...clone(removed),
          result: {
            ...removed.result,
            gateway_synced: false,
            gateway_warning:
              "The vendor has not confirmed that the shared account was revoked.",
          },
        },
      };
    });
    renderPage();
    const drawer = await openApp(SLATE);
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Disconnect for everyone" }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Disconnect Slate Mail for everyone?",
    });
    await userEvent.click(
      within(confirm).getByRole("button", { name: "Disconnect for everyone" }),
    );
    // One sentence, in the drawer; no toast repeats it.
    const notice = await within(drawer).findByTestId("drawer-notice");
    expect(notice).toHaveTextContent(
      "Agents may still have access. This page can't check whether that access stopped.",
    );
    expect(drawer.textContent).not.toContain(`${SLATE_NAME} is disconnected`);
    expect(drawer.textContent).not.toContain(
      "The vendor has not confirmed that the shared account was revoked.",
    );
    expect(snackbars).toEqual([]);
  });

  it("gives one success when everything is confirmed", async () => {
    api.catalog = catalogWith(
      slateApp({ servers: [slateServer({ connected: true })] }),
    );
    api.remove = vi.fn(async () => {
      // The catalog still lists the app, with nothing added.
      api.catalog = catalogWith(slateApp({ servers: [] }));
      return { data: clone(removed) };
    });
    renderPage();
    const drawer = await openApp(SLATE);
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Disconnect for everyone" }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Disconnect Slate Mail for everyone?",
    });
    await userEvent.click(
      within(confirm).getByRole("button", { name: "Disconnect for everyone" }),
    );
    const notice = await within(drawer).findByTestId("drawer-notice");
    expect(notice).toHaveTextContent(
      `The organization's saved setup for ${SLATE_NAME} was removed.`,
    );
    await waitFor(() =>
      expect(within(drawer).getByTestId("drawer-notice")).toHaveClass(
        "MuiAlert-colorSuccess",
      ),
    );
    expect(snackbars).toEqual([]);
  });
});
