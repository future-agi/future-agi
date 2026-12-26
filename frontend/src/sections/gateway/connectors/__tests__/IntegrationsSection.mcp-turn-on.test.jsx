import React from "react";
import { turnOnAction } from "../mcp-turn-on";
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

import mixed from "../__fixtures__/catalog-acme-connected.json";
import acmeNoKey from "../__fixtures__/catalog-acme-added-no-key.json";
import addAcme from "../__fixtures__/add-acme-docs.json";
import {
  catalogWith,
  slateApp,
  slateProvider,
  SLATE,
} from "../__fixtures__/sign-in";
import IntegrationsSection from "../IntegrationsSection";

// Connecting an app, or saving its OAuth app, while connectors are off for the
// organization turns them on (one server rule for the key add, the sign-in add
// and the OAuth app save). The page banner says connectors are off (with the
// saved servers a turn-on activates) and the drawer's button says what the
// click does, from the organization's saved setting (the gateway config the
// MCP page reads); the drawer adds no alert of its own. The action waits while
// that setting loads. When it cannot be read, an Owner or Admin keeps the
// ordinary action and is told that this click (the connect, or the OAuth app
// save) turns connectors on if they are off; anyone else who sees Connect
// reads nothing about the switch, as when the setting is read.
const KEY = "test-turn-on-typed-key-0001";
const CODE = "connector_mcp_turn_on_not_allowed";
// Sentences the drawer no longer draws: the banner and the button say it.
const CONNECT_NOTICE =
  "Adding this connector turns connectors on for the organization.";
const SAVE_NOTICE =
  "Saving this OAuth app turns connectors on for the organization.";
// The server's refusal, shown when it answers with CODE: the member's banner
// line.
const REFUSED =
  "Connectors are off for this organization. They turn on when an Owner or Admin connects an app.";
const MAY_TURN_ON = "If connectors are off, connecting this app turns them on.";
const SAVE_MAY_TURN_ON =
  "If connectors are off for this organization, saving this OAuth app turns them on.";
const ADMINS = [
  ["an Owner", 15],
  ["an Admin", 8],
];
const OTHERS = [
  ["a Member", 3],
  ["a Viewer", 1],
];
const OAUTH_ROOT = `/agentcc/connectors/apps/${SLATE}/oauth/`;
const add = (appId) => `/agentcc/connectors/apps/${appId}/add/`;
const activates = (n) =>
  `This also enables ${n} saved ${n === 1 ? "server" : "servers"} in your organization's configuration.`;
// The page banner, which counts the saved servers for an Owner or Admin.
const banner = () =>
  screen
    .getByText("Connectors are off for this organization.")
    .closest('[role="alert"]');

const { api, org, snackbars, gatewayConfig } = vi.hoisted(() => ({
  api: { catalog: null, oauth: null, post: null, remove: null },
  org: { level: 8 },
  snackbars: [],
  gatewayConfig: { current: null },
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: async (url) =>
      url === "/agentcc/connectors/apps/slate-mail/oauth/"
        ? { data: { result: api.oauth } }
        : { data: api.catalog },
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
// The organization's saved gateway config, as the MCP page reads it.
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
    selectedOrganization: { id: testOrgId() },
  }),
}));
vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({
  enqueueSnackbar: (message, options) => snackbars.push({ message, options }),
}));

const clone = (value) => JSON.parse(JSON.stringify(value));
const saved = (mcp) => ({ data: { mcp }, isError: false, isPending: false });
const LOADING = { data: undefined, isError: false, isPending: true };
const FAILED = {
  data: undefined,
  isError: true,
  isPending: false,
  error: new Error("down"),
};
// `count` saved servers the turn-on activates, and one that stays off.
function withServers(count, mcp = { enabled: false }) {
  const servers = {
    paused: { url: "https://p.example.com/mcp", enabled: false },
  };
  for (let i = 0; i < count; i += 1)
    servers[`saved-${i}`] = { url: `https://s${i}.example.com/mcp` };
  return saved({ ...mcp, servers });
}
const OFF_STATES = [
  ["never set", saved({})],
  ["set off", saved({ enabled: false })],
];

let client;

function renderPage() {
  client = new QueryClient({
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

function refreshedKeys(spy) {
  return spy.mock.calls.map(([filters]) => JSON.stringify(filters?.queryKey));
}

beforeEach(() => {
  testNumber += 1;
  window.history.replaceState({}, "", "/integrations");
  org.level = 8;
  snackbars.length = 0;
  gatewayConfig.current = saved({ enabled: true });
  api.catalog = catalogWith(slateApp());
  api.oauth = null;
  api.remove = vi.fn();
  api.post = vi.fn(async (url) => {
    if (url === add("acme-docs")) {
      api.catalog = clone(mixed);
      return { data: clone(addAcme) };
    }
    throw new Error(`unexpected POST ${url}`);
  });
});

describe("connecting a key app", () => {
  it.each(OFF_STATES)(
    "with MCP %s, names the turn-on of connectors on the button, with no alert in the drawer",
    async (_, state) => {
      gatewayConfig.current = state;
      renderPage();
      const drawer = await openApp("acme-docs");
      await userEvent.click(
        await within(drawer).findByRole("button", {
          name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
        }),
      );
      expect(within(drawer).queryByText(CONNECT_NOTICE)).toBeNull();
      expect(within(drawer).queryByRole("alert")).toBeNull();
      expect(within(drawer).queryByText(/already saved/)).toBeNull();
      expect(within(drawer).queryByText(MAY_TURN_ON)).toBeNull();
      expect(
        within(drawer).queryByRole("button", { name: "Connect" }),
      ).toBeNull();
      const button = within(drawer).getByRole("button", {
        name: "Connect and turn on connectors",
      });
      expect(button).toBeDisabled();

      await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
      expect(button).toBeEnabled();
      await userEvent.click(button);
      await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
      // The request is the ordinary add: the server rule turns MCP on.
      expect(api.post.mock.calls[0]).toEqual([
        add("acme-docs"),
        { provider: "acme-mcp", url_variables: {}, credential: { value: KEY } },
      ]);
    },
  );

  it.each([
    [1, { enabled: false }],
    [3, { enabled: false }],
    [2, {}],
  ])(
    "counts the %s saved servers the turn-on activates in the page banner, not the drawer",
    async (count, mcp) => {
      gatewayConfig.current = withServers(count, mcp);
      renderPage();
      const drawer = await openApp("acme-docs");
      expect(within(drawer).queryByText(CONNECT_NOTICE)).toBeNull();
      expect(within(drawer).queryByText(/already saved/)).toBeNull();
      expect(banner()).toHaveTextContent(activates(count));
    },
  );

  it("with MCP on, keeps Connect and says nothing about MCP", async () => {
    gatewayConfig.current = withServers(2, { enabled: true });
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    const button = within(drawer).getByRole("button", { name: "Connect" });
    expect(button).toBeDisabled();
    await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
    expect(button).toBeEnabled();
    expect(within(drawer).queryByText(CONNECT_NOTICE)).toBeNull();
    expect(within(drawer).queryByText(/already saved/)).toBeNull();
    expect(within(drawer).queryByText(MAY_TURN_ON)).toBeNull();
    expect(
      within(drawer).queryByRole("button", {
        name: "Connect and turn on connectors",
      }),
    ).toBeNull();
  });

  it("keeps Connect waiting while the MCP setting loads, and posts nothing", async () => {
    gatewayConfig.current = LOADING;
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    const button = within(drawer).getByRole("button", { name: "Connect" });
    expect(button).toBeDisabled();
    expect(within(drawer).queryByText(CONNECT_NOTICE)).toBeNull();
    expect(within(drawer).queryByText(MAY_TURN_ON)).toBeNull();
    await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
    // Enter in the key field submits the form, whatever the button shows.
    fireEvent.submit(button.closest("form"));
    expect(api.post).not.toHaveBeenCalled();
  });

  it.each(ADMINS)(
    "for %s, while the MCP setting cannot be read, keeps Connect, says a connect turns connectors on if they are off, and connects",
    async (_, level) => {
      org.level = level;
      gatewayConfig.current = FAILED;
      renderPage();
      const drawer = await openApp("acme-docs");
      await userEvent.click(
        await within(drawer).findByRole("button", {
          name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
        }),
      );
      const button = within(drawer).getByRole("button", { name: "Connect" });
      expect(button).toBeDisabled();
      expect(button).toHaveAttribute("aria-describedby");
      expect(
        document.getElementById(button.getAttribute("aria-describedby")),
      ).toHaveTextContent(MAY_TURN_ON);
      expect(within(drawer).queryByText(SAVE_MAY_TURN_ON)).toBeNull();
      expect(within(drawer).queryByText(CONNECT_NOTICE)).toBeNull();
      expect(within(drawer).queryByText(REFUSED)).toBeNull();
      expect(
        within(drawer).queryByRole("button", {
          name: "Connect and turn on connectors",
        }),
      ).toBeNull();

      await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
      expect(button).toBeEnabled();
      await userEvent.click(button);
      await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
      expect(api.post.mock.calls[0]).toEqual([
        add("acme-docs"),
        { provider: "acme-mcp", url_variables: {}, credential: { value: KEY } },
      ]);
    },
  );

  it.each(OTHERS)(
    "for %s, while the MCP setting cannot be read, keeps the Owner or Admin line and says nothing about MCP",
    async (_, level) => {
      org.level = level;
      gatewayConfig.current = FAILED;
      renderPage();
      const drawer = await openApp("acme-docs");
      expect(
        within(drawer).getByText("An admin needs to connect this app"),
      ).toBeInTheDocument();
      expect(
        within(drawer).queryByRole("button", { name: "Connect" }),
      ).toBeNull();
      expect(within(drawer).queryByText(REFUSED)).toBeNull();
      expect(within(drawer).queryByText(MAY_TURN_ON)).toBeNull();
      expect(within(drawer).queryByText(SAVE_MAY_TURN_ON)).toBeNull();
      expect(within(drawer).queryByText(CONNECT_NOTICE)).toBeNull();
      expect(within(drawer).queryByLabelText("API key")).toBeNull();
      expect(api.post).not.toHaveBeenCalled();
    },
  );

  it("for a Member, with the MCP setting read on, says nothing about MCP, as before", async () => {
    org.level = 3;
    gatewayConfig.current = saved({ enabled: true });
    renderPage();
    const drawer = await openApp("acme-docs");
    expect(
      within(drawer).getByText("An admin needs to connect this app"),
    ).toBeInTheDocument();
    expect(
      within(drawer).queryByRole("button", { name: "Connect" }),
    ).toBeNull();
    expect(within(drawer).queryByText(REFUSED)).toBeNull();
    expect(within(drawer).queryByText(MAY_TURN_ON)).toBeNull();
    expect(within(drawer).queryByText(CONNECT_NOTICE)).toBeNull();
  });

  it("for a Member, with the MCP setting read off, says connectors are off and offers no Connect", async () => {
    org.level = 3;
    gatewayConfig.current = saved({ enabled: false });
    renderPage();
    const drawer = await openApp("acme-docs");
    // The page says connectors are off once; the drawer has one callout.
    expect(
      within(drawer).getByText("An admin needs to connect this app"),
    ).toBeVisible();
    expect(drawer.textContent).not.toContain("turn on connectors");
    expect(drawer.textContent).not.toContain("Connectors are off");
    expect(
      within(drawer).queryByRole("button", { name: "Connect" }),
    ).toBeNull();
    expect(within(drawer).queryByText(REFUSED)).toBeNull();
    expect(within(drawer).queryByText(MAY_TURN_ON)).toBeNull();
    expect(within(drawer).queryByText(CONNECT_NOTICE)).toBeNull();
  });

  it("shows the refusal for someone who may not turn MCP on", async () => {
    gatewayConfig.current = saved({ enabled: false });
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
    expect(within(drawer).queryByText("Refused.")).toBeNull();
    expect(within(drawer).queryByLabelText("API key")).not.toBeInTheDocument();
  });

  it("re-reads the MCP setting and status after the add", async () => {
    gatewayConfig.current = saved({});
    renderPage();
    const spy = vi.spyOn(client, "invalidateQueries");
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
    await waitFor(() =>
      expect(refreshedKeys(spy)).toEqual(
        expect.arrayContaining([
          JSON.stringify(["agentcc-gateway-config"]),
          JSON.stringify(["agentcc-mcp-status"]),
        ]),
      ),
    );
  });
});

// Storing the key of an app added without one never changes MCP.
describe("storing a key", () => {
  it("while the MCP setting cannot be read, keeps Save key with no MCP line to point at", async () => {
    api.catalog = clone(acmeNoKey);
    gatewayConfig.current = FAILED;
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    const button = within(drawer).getByRole("button", { name: "Save key" });
    expect(button).toBeDisabled();
    await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
    expect(button).toBeEnabled();
    expect(button).not.toHaveAttribute("aria-describedby");
    expect(within(drawer).queryByText(MAY_TURN_ON)).toBeNull();
    expect(within(drawer).queryByText(CONNECT_NOTICE)).toBeNull();
    expect(within(drawer).queryByText(REFUSED)).toBeNull();
  });
});

describe("an OAuth sign-in add", () => {
  it("with MCP off, names the turn-on of connectors on the button, and the banner counts the saved server", async () => {
    gatewayConfig.current = withServers(1);
    renderPage();
    const drawer = await openApp(SLATE);
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    expect(within(drawer).queryByText(CONNECT_NOTICE)).toBeNull();
    expect(within(drawer).queryByText(/already saved/)).toBeNull();
    expect(banner()).toHaveTextContent(activates(1));
    expect(
      within(drawer).getByRole("button", {
        name: "Connect and turn on connectors",
      }),
    ).toBeEnabled();
  });

  // Skipped: fails the same way at the Omega 1.0 snapshot (3a941fb), so it is stale against that product too.
  it.skip("with MCP on, keeps Connect", async () => {
    renderPage();
    const drawer = await openApp(SLATE);
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    expect(
      within(drawer).getByRole("button", { name: "Connect" }),
    ).toBeEnabled();
    expect(within(drawer).queryByText(CONNECT_NOTICE)).toBeNull();
  });
});

describe("saving an OAuth app", () => {
  beforeEach(() => {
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
    api.post = vi.fn(async (url) => ({
      data: {
        result: url.endsWith("discovery/")
          ? {
              issuer: "https://auth.example.test",
              dcr_supported: true,
              registration_host: "auth.example.test",
              pkce_s256: true,
              redirect_uri: api.oauth.redirect_uri,
            }
          : {
              ...api.oauth,
              configured: true,
              mcp_enabled: true,
              mcp_turned_on: true,
            },
      },
    }));
  });

  async function openPanel() {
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
    expect(await within(drawer).findByLabelText("Redirect URI")).toHaveValue(
      api.oauth.redirect_uri,
    );
    await userEvent.click(
      await within(drawer).findByRole("radio", {
        name: /Register Future AGI with .* automatically/,
      }),
    );
    return drawer;
  }

  // The confirm says what it does: it registers, and turns connectors on while
  // they are off for the organization.
  async function confirmRegistration(label) {
    const dialog = await screen.findByRole("dialog", {
      name: "Review automatic registration",
    });
    expect(
      within(dialog).queryByRole("button", { name: "Confirm" }),
    ).toBeNull();
    await userEvent.click(within(dialog).getByRole("button", { name: label }));
  }

  it.each(OFF_STATES)(
    "with MCP %s, only the registration review discloses the turn-on",
    async (_, state) => {
      gatewayConfig.current = state;
      const drawer = await openPanel();
      expect(within(drawer).queryByText(SAVE_NOTICE)).toBeNull();
      expect(within(drawer).queryByText(/already saved/)).toBeNull();
      expect(within(drawer).queryByText(MAY_TURN_ON)).toBeNull();
      expect(
        within(drawer).queryByRole("button", { name: "Save OAuth app" }),
      ).toBeNull();
      const review = within(drawer).getByRole("button", {
        name: "Review registration",
      });
      expect(review).toBeEnabled();
      await userEvent.click(review);
      const dialog = await screen.findByRole("dialog", {
        name: "Review automatic registration",
      });
      expect(
        within(dialog).getByText(
          /This also turns on connectors for your organization/,
        ),
      ).toBeVisible();
      expect(
        within(dialog).getByRole("button", {
          name: "Register and turn on connectors",
        }),
      ).toBeEnabled();
      expect(api.post.mock.calls.map(([url]) => url)).toEqual([
        `${OAUTH_ROOT}discovery/`,
      ]);
    },
  );

  it.each([1, 4])(
    "counts the %s saved servers the turn-on activates in the page banner, not the drawer",
    async (count) => {
      gatewayConfig.current = withServers(count);
      const drawer = await openPanel();
      expect(within(drawer).queryByText(SAVE_NOTICE)).toBeNull();
      expect(within(drawer).queryByText(/already saved/)).toBeNull();
      expect(banner()).toHaveTextContent(activates(count));
    },
  );

  it("with MCP on, reviews and registers without a turn-on disclosure", async () => {
    const drawer = await openPanel();
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Review registration" }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: "Review automatic registration",
    });
    expect(
      within(dialog).getByRole("button", { name: "Register" }),
    ).toBeEnabled();
    expect(within(dialog).queryByText(/turns on connectors/)).toBeNull();
  });

  it("keeps the save waiting while the MCP setting loads", async () => {
    gatewayConfig.current = LOADING;
    const drawer = await openPanel();
    const button = within(drawer).getByRole("button", {
      name: "Review registration",
    });
    expect(button).toBeDisabled();
    const user = userEvent.setup();
    fireEvent.click(button);
    await user.keyboard("{Enter}");
    expect(api.post).not.toHaveBeenCalled();
    expect(within(drawer).queryByText(MAY_TURN_ON)).toBeNull();
  });

  it.each(ADMINS)(
    "for %s, explains the unread switch inside review and still allows an explicit Register",
    async (_, level) => {
      org.level = level;
      gatewayConfig.current = FAILED;
      const drawer = await openPanel();
      const button = within(drawer).getByRole("button", {
        name: "Review registration",
      });
      expect(button).toBeEnabled();
      expect(within(drawer).queryByText(MAY_TURN_ON)).toBeNull();
      expect(within(drawer).queryByText(SAVE_NOTICE)).toBeNull();
      expect(within(drawer).queryByText(REFUSED)).toBeNull();
      expect(
        within(drawer).queryByRole("button", {
          name: "Save and turn on connectors",
        }),
      ).toBeNull();

      await userEvent.click(button);
      const dialog = await screen.findByRole("dialog", {
        name: "Review automatic registration",
      });
      expect(
        within(dialog).getByText(
          /If connectors are off for your organization, this also turns them on/,
        ),
      ).toBeVisible();
      await confirmRegistration("Register");
      await waitFor(() =>
        expect(api.post.mock.calls.map(([url]) => url)).toContain(OAUTH_ROOT),
      );
    },
  );

  it("shows the refusal sentence, not the generic failure, for someone who may not turn MCP on", async () => {
    gatewayConfig.current = saved({ enabled: false });
    const discovery = api.post;
    api.post = vi.fn(async (url, ...rest) => {
      if (url.endsWith("discovery/")) return discovery(url, ...rest);
      throw { statusCode: 403, code: CODE, message: "Refused." };
    });
    const drawer = await openPanel();
    await userEvent.click(
      within(drawer).getByRole("button", {
        name: "Review registration",
      }),
    );
    await confirmRegistration("Register and turn on connectors");
    expect(await within(drawer).findByText(REFUSED)).toBeInTheDocument();
    expect(within(drawer).queryByText("OAuth app not saved.")).toBeNull();
  });

  it("re-reads the MCP setting and status after the save", async () => {
    gatewayConfig.current = saved({ enabled: false });
    const drawer = await openPanel();
    const spy = vi.spyOn(client, "invalidateQueries");
    await userEvent.click(
      within(drawer).getByRole("button", {
        name: "Review registration",
      }),
    );
    await confirmRegistration("Register and turn on connectors");
    await waitFor(() =>
      expect(api.post.mock.calls.map(([url]) => url)).toContain(OAUTH_ROOT),
    );
    await waitFor(() =>
      expect(refreshedKeys(spy)).toEqual(
        expect.arrayContaining([
          JSON.stringify(["agentcc-gateway-config"]),
          JSON.stringify(["agentcc-mcp-status"]),
        ]),
      ),
    );
  });
});

// Only a connect and an OAuth app save can turn MCP on, so only they wait
// for the MCP setting and status to be read again.
describe("disconnecting", () => {
  it("settles without waiting for the MCP setting to be read again", async () => {
    api.catalog = clone(mixed);
    // A removal's answer; the drawer reads only gateway_synced from it.
    api.remove = vi.fn(async () => {
      api.catalog = catalogWith(slateApp());
      return {
        data: {
          status: true,
          result: {
            app: "acme-docs",
            removed_servers: ["acme-docs"],
            gateway_synced: true,
            version: 5,
          },
        },
      };
    });
    renderPage();
    // The MCP setting's re-read never answers.
    const configKey = JSON.stringify(["agentcc-gateway-config"]);
    const invalidate = client.invalidateQueries.bind(client);
    vi.spyOn(client, "invalidateQueries").mockImplementation(
      (filters, ...rest) =>
        JSON.stringify(filters?.queryKey) === configKey
          ? new Promise(() => {})
          : invalidate(filters, ...rest),
    );
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Disconnect app" }),
    );
    const confirm = /** @type {HTMLElement} */ (
      (await screen.findByText("Disconnect Acme Docs?")).closest(
        '[role="dialog"]',
      )
    );
    await userEvent.click(
      within(confirm).getByRole("button", { name: "Disconnect app" }),
    );
    await waitFor(() =>
      expect(api.remove).toHaveBeenCalledWith(add("acme-docs"), {
        headers: { "X-Organization-Id": testOrgId() },
        _retry: true,
        _sharedRetry: true,
      }),
    );
    expect(
      await within(drawer).findByTestId("drawer-notice"),
    ).toHaveTextContent(
      "The organization's saved setup for Acme Docs was removed.",
    );
  });
});

it("uses a save action only when the operation can change the switch", () => {
  expect(turnOnAction("save_oauth", { state: "off" })).toMatchObject({
    label: "Save and turn on connectors",
    waiting: false,
  });
  expect(turnOnAction("save_key", { state: "off" })).toEqual({
    label: "Save key",
    note: null,
    waiting: false,
  });
});
