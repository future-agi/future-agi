import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import {
  catalogWith,
  slateApp,
  slateProvider,
  slateServer,
  SLATE,
  SLATE_NAME,
} from "../__fixtures__/sign-in";
import IntegrationsSection from "../IntegrationsSection";

// Setup and viewer sign-in are separate facts. The immediate registration
// receipt names the reviewed host; a later unversioned read cannot.
const { api, org } = vi.hoisted(() => ({ api: {}, org: { level: 8 } }));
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
    get: (...args) => api.get(...args),
    post: (...args) => api.post(...args),
  },
  endpoints: { gateway: { connectorCatalog: "/agentcc/connectors/catalog/" } },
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
        client_oauth: false,
        k2_apps: false,
      },
    },
    isPending: false,
    isError: false,
  }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: org.level,
    currentOrganizationId: "org-a",
    selectedOrganization: { id: "org-a" },
  }),
}));
vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const ROOT = `/agentcc/connectors/apps/${SLATE}/oauth/`;
const URL = "https://mcp.slate-mail.example.com/mcp";
const REDIRECT = "https://api.example.test/agentcc/mcp/connect/callback/";
const VENDOR = "Slate Labs";
const HOST = "register.slate-auth.example.test";
const DCR = `Register Future AGI with ${VENDOR} automatically`;
const SIGN_IN = `Sign in to ${SLATE_NAME}`;
const SERVER = slateServer({
  start_url: `/agentcc/mcp/connect/${SLATE}/start/`,
});

function catalog(servers = []) {
  const provider = slateProvider({ connect: { configure_oauth: true } });
  return catalogWith(slateApp({ providers: [provider], servers }));
}

beforeEach(() => {
  org.level = 8;
  window.sessionStorage.clear();
  api.config = {
    configured: true,
    mode: "per_user",
    registration: "dcr",
    has_secret: false,
    redirect_uri: REDIRECT,
    discovery_url: URL,
    gateway_synced: true,
  };
  api.catalog = undefined;
  api.get = vi.fn(async (url) => ({
    data:
      url === ROOT
        ? { result: api.config }
        : api.catalog || catalog(api.config.configured ? [SERVER] : []),
  }));
  api.post = vi.fn(async (url) => {
    if (url === ROOT) api.config = { ...api.config, configured: true };
    return {
      data: {
        result: url.endsWith("discovery/")
          ? {
              issuer: "https://auth.example.test",
              dcr_supported: true,
              registration_host: HOST,
              pkce_s256: true,
              redirect_uri: REDIRECT,
            }
          : { ...api.config, configured: true },
      },
    };
  });
});

afterEach(() => {
  cleanup();
  window.sessionStorage.clear();
});

// Opens the app's drawer on a fresh page (a new query client, as after the
// browser comes back from the vendor's sign-in page).
async function open() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>,
  );
  await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
  if (!api.config.configured) {
    await userEvent.click(
      await screen.findByRole("button", { name: "Set up sign-in" }),
    );
    await screen.findByRole("heading", { name: "Set up sign-in" });
  }
  return screen.findByRole("dialog");
}

// The configured line, with no box and no next step around it, and the
// registration hidden until Advanced is opened.
async function expectOneLine(drawer) {
  const line = await within(drawer).findByRole("heading", {
    name: "Organization setup: OAuth app configured",
  });
  expect(line).toBeVisible();
  expect(line.closest(".MuiAlert-root")).toBeNull();
  expect(within(drawer).queryByText(/Next: sign in/)).toBeNull();
  expect(
    within(drawer).queryByText(/Registered Future AGI with (?!.* at )/),
  ).toBeNull();
  expect(within(drawer).queryByLabelText("Redirect URI")).toBeNull();
  const advanced = within(drawer).getByRole("button", { name: "Advanced" });
  expect(advanced).toHaveAttribute("aria-expanded", "false");
  expect(within(drawer).getByText(/Your sign-in:/)).toBeVisible();
  return advanced;
}

describe("OAuth setup guidance", () => {
  it("visibly labels both choices and updates guidance with the selected client", async () => {
    api.config = { ...api.config, configured: false };
    const provider = slateProvider({ connect: { configure_oauth: true } });
    provider.account_modes = ["user", "agent"];
    api.catalog = catalogWith(slateApp({ providers: [provider] }));
    const drawer = within(await open());
    const registration = "Client registration";
    const mode = "Account mode";
    expect(
      await drawer.findByRole("heading", { name: registration }),
    ).toBeVisible();
    expect(drawer.getByRole("heading", { name: mode })).toBeVisible();
    expect(
      drawer.getByRole("radiogroup", { name: registration }),
    ).toHaveAccessibleDescription(
      `Use the Client ID and client secret from the OAuth app your organization creates with ${VENDOR}.`,
    );
    expect(
      drawer.getByText(
        "An admin sets up sign-in first, then chooses who signs in.",
      ),
    ).toBeVisible();
    await userEvent.click(drawer.getByRole("radio", { name: DCR }));
    expect(
      drawer.getByRole("radiogroup", { name: registration }),
    ).toHaveAccessibleDescription(
      `Check whether ${VENDOR} supports automatic registration. Nothing is registered until you confirm.`,
    );
    expect(
      drawer.getByRole("radiogroup", { name: mode }),
    ).toHaveAccessibleDescription(
      "Each person signs in with their own account.",
    );
  });

  it("uses text for a single account mode and names only evidenced availability", async () => {
    api.config = { ...api.config, configured: false, registration: "manual" };
    const drawer = within(await open());
    expect(
      await drawer.findByText("Use your organization's own OAuth app"),
    ).toBeVisible();
    expect(
      drawer.getByText("Each person signs in with their own account."),
    ).toBeVisible();
    expect(
      drawer.getByText(
        "Account sign-in hasn't been checked on this deployment.",
      ),
    ).toBeVisible();
    expect(
      drawer.queryByText(/doesn't offer automatic registration/),
    ).toBeNull();
    expect(drawer.getByText("Per-user accounts")).toBeVisible();
    expect(drawer.queryByRole("radio")).toBeNull();
    expect(drawer.getByLabelText("Client ID")).toBeVisible();
  });

  it("shows the registered client and host after an automatic save", async () => {
    api.config = { ...api.config, configured: false };
    const drawer = within(await open());
    await userEvent.click(await drawer.findByRole("radio", { name: DCR }));
    await userEvent.click(
      drawer.getByRole("button", { name: "Review registration" }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Review automatic registration",
    });
    await userEvent.click(
      within(confirm).getByRole("button", { name: "Register" }),
    );
    expect(
      await drawer.findByText(
        `Registered Future AGI with ${VENDOR} at ${HOST}.`,
      ),
    ).toBeVisible();
    expect(
      await drawer.findByRole("button", { name: "Advanced" }),
    ).toHaveAttribute("aria-expanded", "false");
  });
});

describe("a configured per-user OAuth app", () => {
  it("reads as one configured line with Advanced, not a box that says to sign in next", async () => {
    api.catalog = catalog([slateServer()]);
    const drawer = await open();
    await within(drawer).findByText("OAuth app configured");
    expect(within(drawer).queryByRole("button", { name: SIGN_IN })).toBeNull();
    const advanced = await expectOneLine(drawer);
    await userEvent.click(advanced);
    expect(
      within(drawer).getByText(`Registered Future AGI with ${VENDOR}.`),
    ).toBeVisible();
    expect(within(drawer).getByLabelText("Redirect URI")).toHaveValue(REDIRECT);
  });

  it("reads as one configured line when the Sign in button is the drawer's own", async () => {
    api.catalog = catalog([
      slateServer({
        start: { state: "ready" },
        start_url: `/agentcc/mcp/connect/${SLATE}/start/`,
      }),
    ]);
    const drawer = await open();
    expect(
      await within(drawer).findAllByRole("button", { name: SIGN_IN }),
    ).toHaveLength(1);
    await expectOneLine(drawer);
  });

  it("keeps a configured Member setup separate from the offered personal sign-in", async () => {
    org.level = 3;
    api.catalog = catalog([
      slateServer({ start_url: `/agentcc/mcp/connect/${SLATE}/start/` }),
    ]);
    const drawer = await open();
    expect(
      await within(drawer).findByText("OAuth app configured"),
    ).toBeVisible();
    expect(
      await within(drawer).findByRole("button", { name: SIGN_IN }),
    ).toBeEnabled();
    expect(within(drawer).queryByLabelText("Client secret")).toBeNull();
  });

  it("shows the saved fact without guessing a start for a read-only viewer", async () => {
    org.level = 1;
    api.catalog = catalog([slateServer()]);
    const drawer = await open();
    const title = await within(drawer).findByText("OAuth app configured");
    expect(title.closest(".MuiAlert-root")).toBeNull();
    expect(within(drawer).queryByRole("button", { name: SIGN_IN })).toBeNull();
  });
});

describe("an app registered automatically in this browser session", () => {
  it("names the confirmed host immediately but not after a fresh unversioned read", async () => {
    api.config = { ...api.config, configured: false };
    let drawer = await open();
    await userEvent.click(
      await within(drawer).findByRole("radio", { name: DCR }),
    );
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Review registration" }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Review automatic registration",
    });
    await userEvent.click(
      within(confirm).getByRole("button", {
        name: /^Register( and turn on connectors)?$/,
      }),
    );
    await expectOneLine(drawer);
    expect(
      await within(drawer).findByText(
        `Registered Future AGI with ${VENDOR} at ${HOST}.`,
      ),
    ).toBeVisible();

    // The browser leaves for the vendor's sign-in page and comes back: the
    // page starts over, and the API does not read the host back.
    cleanup();
    api.config = { ...api.config, configured: true };
    api.catalog = catalog([
      slateServer({ start_url: `/agentcc/mcp/connect/${SLATE}/start/` }),
    ]);
    drawer = await open();
    await userEvent.click(await expectOneLine(drawer));
    expect(
      within(drawer).getByText(`Registered Future AGI with ${VENDOR}.`),
    ).toBeVisible();
    expect(within(drawer).queryByText(HOST, { exact: false })).toBeNull();
  });
});
