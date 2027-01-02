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
import { noticePresentation, notify, sayInDrawer } from "../notify";

// One rule for toasts (notify.js): while an app's drawer is open, what a
// change came to is said once, inline in the drawer, and no toast repeats it
// over the drawer. A toast says only what no open drawer can show.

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
      return { data: api.catalog };
    },
    post: (...args) => api.post(...args),
    delete: (...args) => api.remove(...args),
  },
  endpoints: {
    gateway: {
      connectorCatalog: "/agentcc/connectors/catalog/",
      connectorAdd: (appId) => `/agentcc/connectors/apps/${appId}/add/`,
      mcpCredentials: "/agentcc/mcp/credentials/",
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

async function disconnectSlate() {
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
  await waitFor(() => expect(api.remove).toHaveBeenCalledTimes(1));
  return drawer;
}

describe("notify", () => {
  it("is a toast with no drawer open, and inline while one is", () => {
    notify("Saved.", { variant: "success" });
    expect(snackbars).toEqual([
      { message: "Saved.", options: { variant: "success" } },
    ]);
    const said = [];
    const stop = sayInDrawer((entry) => said.push(entry));
    notify("Declined.", { variant: "info", kind: "denied" });
    expect(said).toEqual([
      { message: "Declined.", variant: "info", kind: "denied" },
    ]);
    expect(snackbars).toHaveLength(1);
    stop();
    notify("Again.");
    expect(snackbars.at(-1)).toEqual({
      message: "Again.",
      options: { variant: "default" },
    });
  });
});

describe("one toast rule on the Connectors page", () => {
  it("shows one inline fallback and no toast when the returned app is missing", async () => {
    window.history.pushState({}, "", "/?app=gone-app&signin=denied");
    renderPage();
    const notices = await screen.findAllByText(
      "We couldn't open this app in Connectors.",
    );
    expect(notices).toHaveLength(1);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(snackbars).toEqual([]);
    expect(window.location.search).not.toContain("signin=");
  });

  it("keeps a disconnect inline in the drawer at a phone's width too", async () => {
    window.innerWidth = 390;
    window.dispatchEvent(new Event("resize"));
    try {
      api.catalog = catalogWith(
        slateApp({ servers: [slateServer({ connected: true })] }),
      );
      api.remove = vi.fn(async () => {
        api.catalog = catalogWith(slateApp({ servers: [] }));
        return { data: clone(removed) };
      });
      renderPage();
      const drawer = await disconnectSlate();
      expect(
        await within(drawer).findByTestId("drawer-notice"),
      ).toHaveTextContent(
        `The organization's saved setup for ${SLATE_NAME} was removed.`,
      );
      expect(snackbars).toEqual([]);
    } finally {
      window.innerWidth = 1024;
    }
  });

  it("keeps one inline outcome when the app leaves the list and its drawer closes", async () => {
    api.catalog = catalogWith(
      slateApp({ servers: [slateServer({ connected: true })] }),
    );
    api.remove = vi.fn(async () => {
      // The catalog no longer lists the app at all.
      api.catalog = clone(noneAdded);
      return { data: clone(removed) };
    });
    renderPage();
    await disconnectSlate();
    expect(
      await screen.findByText(
        `The organization's saved setup for ${SLATE_NAME} was removed.`,
      ),
    ).toBeVisible();
    expect(snackbars).toEqual([]);
  });

  it("does not say a shown notice again once the person closes the drawer", async () => {
    api.catalog = catalogWith(
      slateApp({ servers: [slateServer({ connected: true })] }),
    );
    api.remove = vi.fn(async () => {
      api.catalog = catalogWith(slateApp({ servers: [] }));
      return { data: clone(removed) };
    });
    renderPage();
    const drawer = await disconnectSlate();
    await within(drawer).findByTestId("drawer-notice");
    // Wait for the confirm's exit transition to release the drawer.
    await userEvent.click(
      await within(drawer).findByRole("button", { name: "Close" }),
    );
    await waitFor(() => expect(window.location.search).not.toContain("app="));
    expect(snackbars).toEqual([]);
  });
});

it("keeps the latest drawer as sole notice owner and maps politeness separately", () => {
  const older = vi.fn();
  const active = vi.fn();
  const stopOlder = sayInDrawer(older);
  const stop = sayInDrawer(active);
  try {
    stopOlder();
    notify("No changes were made.", { variant: "warning" });
    expect(active).toHaveBeenCalledExactlyOnceWith({
      message: "No changes were made.",
      variant: "warning",
      kind: undefined,
    });
    expect(older).not.toHaveBeenCalled();
    expect(snackbars).toHaveLength(0);
    expect(noticePresentation("warning")).toEqual({
      severity: "warning",
      role: "alert",
    });
    expect(noticePresentation("success")).toEqual({
      severity: "success",
      role: "status",
    });
    expect(noticePresentation("default")).toEqual({
      severity: "info",
      role: "status",
    });
  } finally {
    stop();
  }
});
