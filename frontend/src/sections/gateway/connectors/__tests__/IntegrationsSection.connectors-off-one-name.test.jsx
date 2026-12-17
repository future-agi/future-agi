import React from "react";
import { turnOnAction } from "../mcp-turn-on";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";

import {
  catalogWith,
  slateApp,
  slateProvider,
  SLATE,
} from "../__fixtures__/sign-in";
import IntegrationsSection from "../IntegrationsSection";

// While connectors are off for the organization, the page, the drawer and its
// buttons give the switch one name: connectors. The page says it once, in its
// banner (with the saved servers a turn-on activates); the drawer adds no
// alert of its own, because its button already says what the click does.
const KEY = "test-one-name-typed-key-0001";
const CODE = "connector_mcp_turn_on_not_allowed";
const ADMIN_LINE =
  "You turn them on when you connect an app with a key, add a sign-in app, or save an app’s OAuth setup here. You do not need to sign in first.";
const MEMBER_LINE =
  "Connectors are off for this organization. They turn on when an Owner or Admin connects an app.";
const MEMBER_BANNER =
  "An admin must turn connectors on. Connecting an app with a key, adding a sign-in app, or saving an app’s OAuth setup in the catalog turns them on.";
const activates = (n) =>
  `This also enables ${n} saved ${n === 1 ? "server" : "servers"} in your organization's configuration.`;
// Any wording of the switch as MCP, or a sentence in the drawer that the
// switch turns on.
const MCP_SWITCH_WORDS =
  /MCP on|turn on MCP|turns MCP on|MCP is off|MCP is turned off|turn MCP on/;
const DRAWER_TURN_ON_SENTENCE = /turns? (connectors|MCP|them|it) on/;

const { api, org, gatewayConfig } = vi.hoisted(() => ({
  api: { catalog: null, oauth: null, post: null },
  org: { level: 8 },
  gatewayConfig: { current: null },
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: async (url) =>
      url === "/agentcc/connectors/apps/slate-mail/oauth/"
        ? { data: { result: api.oauth } }
        : { data: api.catalog },
    post: (...args) => api.post(...args),
    delete: vi.fn(),
  },
  endpoints: {
    gateway: {
      connectorCatalog: "/agentcc/connectors/catalog/",
      connectorAdd: (appId) => `/agentcc/connectors/apps/${appId}/add/`,
      mcpCredentials: "/agentcc/mcp/credentials/",
    },
  },
}));
vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => gatewayConfig.current,
  }),
);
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
vi.mock("notistack", () => ({ enqueueSnackbar: () => {} }));

const saved = (mcp) => ({ data: { mcp }, isError: false, isPending: false });
const FAILED = {
  data: undefined,
  isError: true,
  isPending: false,
  error: new Error("down"),
};
// `count` saved servers the turn-on activates, and one that stays off.
function off(count = 0) {
  const servers = {
    paused: { url: "https://p.example.com/mcp", enabled: false },
  };
  for (let i = 0; i < count; i += 1)
    servers[`saved-${i}`] = { url: `https://s${i}.example.com/mcp` };
  return saved({ enabled: false, servers });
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
}

async function openApp(appId) {
  await userEvent.click(await screen.findByTestId(`row-${appId}`));
  return screen.findByRole("dialog");
}

function page() {
  return screen.getByTestId("integrations-page");
}

// The drawer's alerts that speak of the switch (any other alert, such as a
// failure, is not counted).
function switchAlerts(drawer) {
  return within(drawer)
    .queryAllByRole("alert")
    .filter((node) => /connectors|MCP/.test(node.textContent));
}

function expectOneName(drawer) {
  expect(page().textContent).not.toMatch(MCP_SWITCH_WORDS);
  expect(document.body.textContent).not.toMatch(MCP_SWITCH_WORDS);
  expect(switchAlerts(drawer)).toEqual([]);
  expect(drawer.textContent).not.toMatch(DRAWER_TURN_ON_SENTENCE);
  expect(drawer.textContent).not.toContain("Connectors are off");
}

beforeEach(() => {
  window.history.replaceState({}, "", "/integrations");
  org.level = 8;
  gatewayConfig.current = off();
  api.catalog = catalogWith(slateApp());
  api.oauth = null;
  api.post = vi.fn(async (url) => {
    throw new Error(`unexpected POST ${url}`);
  });
});

describe("connectors off, read by an Owner or Admin", () => {
  it("names the switch connectors in the page banner and on the Connect button, with no switch alert in the drawer", async () => {
    gatewayConfig.current = off(2);
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    const banner = within(page())
      .getByText("Connectors are off for this organization.")
      .closest('[role="alert"]');
    expect(banner).toHaveTextContent(ADMIN_LINE);
    expect(banner).toHaveTextContent(activates(2));
    const button = within(drawer).getByRole("button", {
      name: "Connect and turn on connectors",
    });
    expect(button).toBeDisabled();
    await userEvent.type(
      within(drawer).getByLabelText("API key"),
      "example-key",
    );
    expect(button).toBeEnabled();
    expect(within(drawer).queryByText(/already saved/)).toBeNull();
    expectOneName(drawer);
  });

  it("describes the Connect button by nothing that is not drawn", async () => {
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    const button = within(drawer).getByRole("button", {
      name: "Connect and turn on connectors",
    });
    const described = button.getAttribute("aria-describedby");
    if (described) {
      for (const id of described.split(/\s+/)) {
        expect(document.getElementById(id), id).not.toBeNull();
      }
    }
    expect(button).toHaveAccessibleDescription(
      "Connecting this app turns on connectors for this organization.",
    );
  });

  it("says no saved servers in the banner when none would be activated", async () => {
    renderPage();
    const drawer = await openApp("acme-docs");
    expect(within(page()).getByText(ADMIN_LINE)).toBeInTheDocument();
    expect(within(page()).queryByText(/This also enables/)).toBeNull();
    expectOneName(drawer);
  });

  it("names the switch connectors on a sign-in app's Connect button", async () => {
    gatewayConfig.current = off(1);
    renderPage();
    const drawer = await openApp(SLATE);
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    expect(
      within(drawer).getByRole("button", {
        name: "Connect and turn on connectors",
      }),
    ).toBeEnabled();
    expectOneName(drawer);
  });

  it("names the switch connectors on the OAuth app save and its confirm", async () => {
    const provider = slateProvider({ connect: { configure_oauth: true } });
    provider.account_modes = ["user", "agent"];
    api.catalog = catalogWith(slateApp({ providers: [provider] }));
    api.oauth = {
      configured: false,
      mode: "per_user",
      registration: "dcr",
      has_secret: false,
      redirect_uri: "https://api.example.test/agentcc/mcp/connect/callback/",
      discovery_url: "https://mcp.slate-mail.example.com/mcp",
    };
    api.post = vi.fn(async (url) => {
      if (url.endsWith("discovery/")) {
        return {
          data: {
            result: {
              issuer: "https://auth.example.test",
              dcr_supported: true,
              registration_host: "auth.example.test",
              pkce_s256: true,
              redirect_uri: api.oauth.redirect_uri,
            },
          },
        };
      }
      throw { statusCode: 403, code: CODE, message: "Refused." };
    });
    renderPage();
    const drawer = await openApp(SLATE);
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    await within(drawer).findByRole("heading", { name: "Set up sign-in" });
    const advanced = await within(drawer).findByRole("button", {
      name: "Advanced",
    });
    if (advanced.getAttribute("aria-expanded") === "false") {
      await userEvent.click(advanced);
    }
    await userEvent.click(
      await within(drawer).findByRole("radio", {
        name: "Use your organization's own OAuth app",
      }),
    );
    await within(drawer).findByLabelText("Redirect URI");
    await userEvent.click(
      await within(drawer).findByRole("radio", {
        name: /Register Future AGI with .* automatically/,
      }),
    );
    const save = within(drawer).getByRole("button", {
      name: "Review registration",
    });
    expectOneName(drawer);

    await userEvent.click(save);
    const dialog = await screen.findByRole("dialog", {
      name: "Review automatic registration",
    });
    await userEvent.click(
      within(dialog).getByRole("button", {
        name: "Register and turn on connectors",
      }),
    );
    // The server's refusal reads as the member's banner line.
    expect(await within(drawer).findByText(MEMBER_LINE)).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(MCP_SWITCH_WORDS);
  });

  it("uses the authority line for a refused key add", async () => {
    api.post = vi.fn(async () => {
      throw { statusCode: 403, code: CODE, message: "Refused." };
    });
    renderPage();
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
    expect(
      await within(drawer).findByText("An admin must turn connectors on."),
    ).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(MCP_SWITCH_WORDS);
  });

  it("while the setting cannot be read, says a connect turns connectors on if they are off", async () => {
    gatewayConfig.current = FAILED;
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    const button = within(drawer).getByRole("button", { name: "Connect" });
    expect(
      document.getElementById(button.getAttribute("aria-describedby")),
    ).toHaveTextContent(
      "If connectors are off, connecting this app turns them on.",
    );
    expect(document.body.textContent).not.toMatch(MCP_SWITCH_WORDS);
  });
});

describe("connectors off, read by a Member", () => {
  it("reads the member's banner line and nothing about MCP", async () => {
    org.level = 3;
    renderPage();
    const drawer = await openApp("acme-docs");
    expect(within(page()).getByText(MEMBER_BANNER)).toBeInTheDocument();
    expectOneName(drawer);
  });
});

it("does not make an automatic registration review sound like a write", () => {
  expect(turnOnAction("review_registration", { state: "off" })).toEqual({
    label: "Review registration",
    note: null,
    waiting: false,
  });
  expect(turnOnAction("register", { state: "off" }).label).toBe(
    "Register and turn on connectors",
  );
});
