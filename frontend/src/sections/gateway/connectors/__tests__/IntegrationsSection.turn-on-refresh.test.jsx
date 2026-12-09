import React from "react";
import { turnOnAction } from "../mcp-turn-on";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, render, screen, waitFor, within } from "src/utils/test-utils";

import noneAdded from "../__fixtures__/catalog-none-added.json";
import mixed from "../__fixtures__/catalog-acme-connected.json";
import addAcme from "../__fixtures__/add-acme-docs.json";
import {
  catalogWith,
  slateApp,
  slateProvider,
  SLATE,
} from "../__fixtures__/sign-in";
import IntegrationsSection from "../IntegrationsSection";

// A connect or an OAuth app save that turns MCP on for the organization ends
// the page's "Connectors are off" line in the same render that shows the
// result, from the answer itself: the line never stands next to "connected"
// while the saved setting is being read again (that read goes through the
// gateway and can take seconds). While MCP is genuinely off, the line stays.
// The organization's saved MCP setting is read with the real hook here, so
// the read after the save can be held open.
const KEY = "test-turn-on-refresh-key-0001";
const OFF_LINE = "Connectors are off for this organization.";
const OAUTH_ROOT = `/agentcc/connectors/apps/${SLATE}/oauth/`;
const add = (appId) => `/agentcc/connectors/apps/${appId}/add/`;

const { api } = vi.hoisted(() => ({
  api: { catalog: null, oauth: null, post: null, config: null },
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: async (url) => {
      if (url === "/agentcc/gateways/gw-1/config/") return api.config();
      if (url === "/agentcc/connectors/apps/slate-mail/oauth/")
        return { data: { result: api.oauth } };
      return { data: api.catalog };
    },
    post: (...args) => api.post(...args),
    delete: vi.fn(),
  },
  endpoints: {
    gateway: {
      config: (id) => `/agentcc/gateways/${id}/config/`,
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
    orgLevel: 8,
    currentOrganizationId: "org-a",
    selectedOrganization: { id: "org-a" },
  }),
}));
vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const clone = (value) => JSON.parse(JSON.stringify(value));
const configAnswer = (mcp) => ({ data: { result: { mcp } } });

// The first read answers MCP off; every later read is held until released,
// as a slow read through the gateway is.
let releaseLaterReads;
let configReads;
function configOffThenHeld() {
  configReads = 0;
  const held = new Promise((resolve) => {
    releaseLaterReads = () => resolve(configAnswer({ enabled: true }));
  });
  api.config = () => {
    configReads += 1;
    return configReads === 1 ? configAnswer({ enabled: false }) : held;
  };
}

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
  return client;
}

async function openApp(appId) {
  await userEvent.click(await screen.findByTestId(`row-${appId}`));
  return screen.findByRole("dialog");
}

beforeEach(() => {
  window.history.replaceState({}, "", "/integrations");
  api.catalog = clone(noneAdded);
  api.oauth = null;
  configOffThenHeld();
  api.post = vi.fn(async (url) => {
    if (url === add("acme-docs")) {
      api.catalog = clone(mixed);
      const answer = clone(addAcme);
      answer.result.mcp_enabled = true;
      answer.result.mcp_turned_on = true;
      return { data: answer };
    }
    throw new Error(`unexpected POST ${url}`);
  });
});

afterEach(() => {
  releaseLaterReads?.();
});

describe("a connect that turns MCP on", () => {
  it("keeps the last confirmed off list until a fresh switch read after a key add", async () => {
    renderPage();
    expect(await screen.findByText(OFF_LINE)).toBeVisible();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
    await userEvent.click(
      within(drawer).getByRole("button", {
        name: "Connect and turn on connectors",
      }),
    );
    await waitFor(() => expect(configReads).toBeGreaterThan(1));
    expect(within(drawer).queryByText("Acme Docs is connected.")).toBeNull();
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Close" }),
    );
    expect(await screen.findByText(OFF_LINE)).toBeVisible();
    releaseLaterReads();
    await waitFor(() => expect(screen.queryByText(OFF_LINE)).toBeNull());
  });

  it("keeps the line while MCP is genuinely off", async () => {
    renderPage();
    await screen.findAllByTestId(/^row-/);
    expect(await screen.findAllByText(OFF_LINE)).toHaveLength(1);
    expect(screen.queryByRole("button", { name: /^Connect / })).toBeNull();
  });

  it("keeps the line when the add is refused and MCP stays off", async () => {
    // Every read answers off: the refusal leaves MCP as it was.
    api.config = () => configAnswer({ enabled: false });
    api.post = vi.fn(async () => {
      const error = new Error("refused");
      error.code = "connector_credential_rejected";
      error.statusCode = 400;
      throw error;
    });
    renderPage();
    await screen.findByText(OFF_LINE);
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
    await userEvent.click(
      within(drawer).getByRole("button", {
        name: "Connect and turn on connectors",
      }),
    );
    // The add has settled (its re-reads included): the refusal is on the
    // key field and the unchanged bytes cannot be sent again.
    expect(
      await within(drawer).findByText(
        "Acme Docs did not accept this API key. Enter a different key to try again.",
      ),
    ).toBeVisible();
    expect(
      await within(drawer).findByRole("button", {
        name: "Connect and turn on connectors",
      }),
    ).toBeDisabled();
    expect(screen.getAllByText(OFF_LINE)).toHaveLength(1);
    expect(within(drawer).queryByText("Acme Docs is connected.")).toBeNull();
  });
});

describe("an OAuth app save that turns MCP on", () => {
  beforeEach(() => {
    const provider = slateProvider({ connect: { configure_oauth: true } });
    provider.account_modes = ["user", "agent"];
    api.catalog = catalogWith(slateApp({ providers: [provider] }));
    api.oauth = {
      configured: false,
      mode: "per_user",
      registration: "manual",
      has_secret: false,
      redirect_uri: "https://api.example.test/agentcc/mcp/connect/callback/",
      discovery_url: "https://mcp.slate-mail.example.com/mcp",
    };
    api.post = vi.fn(async (url) => {
      if (url === OAUTH_ROOT)
        return {
          data: {
            result: {
              ...api.oauth,
              configured: true,
              has_secret: true,
              mcp_enabled: true,
              mcp_turned_on: true,
            },
          },
        };
      throw new Error(`unexpected POST ${url}`);
    });
  });

  it("keeps the saved-off notice until the post-setup switch read reports on", async () => {
    const client = renderPage();
    await screen.findByText(OFF_LINE);
    const drawer = await openApp(SLATE);
    await userEvent.click(
      await within(drawer).findByRole("button", { name: "Set up sign-in" }),
    );
    await within(drawer).findByRole("heading", { name: "Set up sign-in" });
    const advanced = await within(drawer).findByRole("button", {
      name: "Advanced",
    });
    if (advanced.getAttribute("aria-expanded") === "false") {
      await userEvent.click(advanced);
    }
    await userEvent.type(
      await within(drawer).findByLabelText(/^Client ID/),
      "synthetic-client-id",
    );
    await userEvent.type(
      within(drawer).getByLabelText(/^Client secret/),
      "synthetic-client-secret",
    );
    await userEvent.click(
      within(drawer).getByRole("button", {
        name: "Save and turn on connectors",
      }),
    );
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(configReads).toBeGreaterThan(1));
    await within(drawer).findByText("OAuth app configured");
    // Neither the write's switch report nor an injected cache value can
    // clear the saved-off notice while the actual configuration read waits.
    act(() =>
      client.setQueryData(["agentcc-gateway-config", "gw-1"], {
        mcp: { enabled: true },
      }),
    );
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Close" }),
    );
    expect(await screen.findByText(OFF_LINE)).toBeVisible();
    await act(releaseLaterReads);
    await waitFor(() => expect(screen.queryByText(OFF_LINE)).toBeNull());
    expect(api.post.mock.calls.map(([url]) => url)).toEqual([OAUTH_ROOT]);
  });
});

it("describes an unread switch without presenting a confirmed off state", () => {
  expect(turnOnAction("connect", { state: "unread" })).toEqual({
    label: "Connect",
    note: "If connectors are off for this organization, connecting turns them on.",
    waiting: false,
  });
  expect(turnOnAction("connect", { state: "on" }).note).toBeNull();
});
