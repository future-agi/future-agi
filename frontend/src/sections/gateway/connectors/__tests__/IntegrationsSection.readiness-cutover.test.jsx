import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

import IntegrationsSection from "../IntegrationsSection";
import { isConnected } from "../catalog-model";
import { ACCOUNT_TOOLS_QUERY_KEY } from "../hooks/useAccountTools";
import { CATALOG_QUERY_KEY } from "../hooks/useConnectorCatalog";
import { listOf, connected } from "../__fixtures__/my-connections";
import {
  SLATE,
  slateAccount,
  slateApp,
  slateProvider,
  slateServer,
} from "../__fixtures__/sign-in";

const CATALOG = "/agentcc/connectors/catalog/";
const ACCOUNTS = "/agentcc/mcp/connect/";
const TOOLS = `${ACCOUNTS}${SLATE}/tools/`;
const CONFIGURE = `/agentcc/connectors/apps/${SLATE}/oauth/`;
const FLAG = "VITE_CONNECTORS_READINESS_CUTOVER";
const ACCOUNT_SAVED = "Account saved";
const UNCHECKED = "We haven't checked whether agents can use this account.";
const { api, runtime, toast } = vi.hoisted(() => ({
  api: {},
  runtime: {},
  toast: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => api.get(...args),
    post: (...args) => api.post(...args),
    delete: (...args) => api.remove(...args),
  },
  endpoints: {
    gateway: {
      connectorCatalog: "/agentcc/connectors/catalog/",
      connectorAdd: (id) => `/agentcc/connectors/apps/${id}/add/`,
      mcpConnections: "/agentcc/mcp/connect/",
      mcpConnectionTools: (id) => `/agentcc/mcp/connect/${id}/tools/`,
    },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "viewer-readiness" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: runtime.level,
    currentOrganizationId: "org-readiness",
  }),
}));
vi.mock("src/sections/gateway/context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-readiness" }),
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
        connector_oauth_callback_v2: runtime.b5Minimum,
      },
    },
  }),
  useMCPTools: () => ({ data: [] }),
  useTestMCPTool: () => ({ mutate: api.post }),
}));
vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({ data: runtime.gateway, isSuccess: true }),
  }),
);
vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
// B5 live evidence is optional and is not yet produced by the Console's
// reads. Supply a scoped report here, leaving the method predicate intact.
vi.mock("../readiness-cutover", async (importOriginal) => {
  const original = await importOriginal();
  return {
    ...original,
    catalogReadiness(app, inputs) {
      const { orgId, gatewayId, viewerId, evidenceFor } = inputs;
      return original.catalogReadiness(app, {
        ...inputs,
        evidenceFor: (server) => {
          const evidence = evidenceFor(server);
          if (!runtime.liveState || server.server_id !== SLATE) return evidence;
          const scope = {
            accountId: "slate-account",
            grantRevision: "slate-grant-1",
            routeId: "slate-route-1",
          };
          return {
            ...evidence,
            scope,
            live: {
              ...scope,
              orgId,
              gatewayId,
              viewerId,
              serverId: SLATE,
              providerId: server.provider,
              method: "personal_oauth",
              state: runtime.liveState,
              validUntil: Date.now() + 60_000,
            },
          };
        },
      });
    },
  };
});
vi.mock("../signin-result", async (importOriginal) => {
  const original = await importOriginal();
  return {
    ...original,
    signInBlock: (...args) =>
      runtime.optimisticBlock
        ? { state: "signed_in", text: "Signed in to Slate Mail." }
        : original.signInBlock(...args),
  };
});
vi.mock("notistack", () => ({ enqueueSnackbar: (...args) => toast(...args) }));

const card = (server = {}, app = {}) => ({
  ...slateApp({
    providers: [slateProvider({ connect: { configure_oauth: true } })],
    servers: [slateServer(server)],
  }),
  ...app,
});
const account = () => connected(SLATE, { start: { state: "ready" } });
const delayed = () => {
  let release;
  const promise = new Promise((resolve) => {
    release = resolve;
  });
  return { promise, release };
};

function mount() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const tree = () => (
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>
  );
  const view = render(tree());
  return { client, redraw: () => view.rerender(tree()) };
}

const row = () => screen.findByTestId(`row-${SLATE}`);
const strip = () => screen.findByTestId(`my-connection-${SLATE}`);
const count = (number) =>
  screen.getByRole("button", { name: `Connected (${number})` });
const open = async () => {
  fireEvent.click(await row());
  return screen.findByRole("dialog");
};
const close = async (drawer) => {
  fireEvent.keyDown(drawer.querySelector("[role='dialog']") || drawer, {
    key: "Escape",
  });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
};
const noPositive = (root) => {
  expect(
    within(root).queryByText(/^Connected$|^Ready$|^Signed in\b/i),
  ).not.toBeInTheDocument();
};
const noWrites = () => {
  expect(api.post).not.toHaveBeenCalled();
  expect(api.remove).not.toHaveBeenCalled();
};

beforeEach(() => {
  vi.unstubAllEnvs();
  runtime.level = 8;
  runtime.b5Minimum = true;
  runtime.optimisticBlock = false;
  runtime.liveState = null;
  runtime.gateway = { version: 10, mcp: { enabled: true } };
  api.apps = [card({ connected: true, accounts: [slateAccount()] })];
  api.readAccounts = async () => listOf([account()]);
  api.configure = { configured: true, mode: "per_user", gateway_synced: true };
  api.post = vi.fn();
  api.remove = vi.fn();
  toast.mockClear();
  api.get = vi.fn(async (url) => {
    if (url === CATALOG)
      return { data: { results: api.apps, count: api.apps.length } };
    if (url === ACCOUNTS) return { data: await api.readAccounts() };
    if (url === CONFIGURE) return { data: { result: api.configure } };
    if (url === TOOLS)
      return {
        data: {
          result: { tools: [{ name: "search_notes", title: "Search notes" }] },
        },
      };
    throw new Error(`Unexpected read: ${url}`);
  });
});

afterEach(() => {
  vi.unstubAllEnvs();
  window.history.replaceState({}, "", "/");
});

describe.each([
  ["Admin", 8],
  ["Member", 1],
])("readiness release for %s", (_role, level) => {
  it("AT-L-182-r2c keeps one unchecked grant out of Connected through release and rollback", async () => {
    runtime.level = level;
    const { client, redraw } = mount();
    expect(await within(await strip()).findByText(ACCOUNT_SAVED)).toBeVisible();
    for (const flag of [undefined, "false", undefined]) {
      vi.stubEnv(FLAG, flag);
      const later = delayed();
      api.readAccounts = () => later.promise;
      const refresh = client.invalidateQueries({
        queryKey: ["gateway-mcp-my-connections"],
      });
      redraw();
      noPositive(await row());
      noPositive(await strip());
      fireEvent.click(count(0));
      expect(await screen.findByText("No confirmed connections")).toBeVisible();
      expect(screen.queryByTestId(`row-${SLATE}`)).not.toBeInTheDocument();
      fireEvent.click(
        within(screen.getByRole("group", { name: "Show" })).getByRole(
          "button",
          { name: "All" },
        ),
      );
      let drawer = await open();
      noPositive(drawer);
      await act(async () => {
        later.release(listOf([account()]));
        await refresh;
      });
      expect(
        await within(drawer).findAllByText(ACCOUNT_SAVED),
      ).not.toHaveLength(0);
      expect(within(drawer).getAllByText(UNCHECKED).length).toBeGreaterThan(0);
      const accounts = within(drawer).getByRole("region", { name: "Accounts" });
      expect(within(accounts).getByText(ACCOUNT_SAVED)).toBeVisible();
      noPositive(accounts);
      noPositive(drawer);
      await close(drawer);
      expect(within(await row()).getByText(ACCOUNT_SAVED)).toBeVisible();
      expect(count(0)).toBeVisible();
      drawer = await open();
      noPositive(drawer);
      await close(drawer);
    }
    noWrites();
  }, 60000);

  it("AT-L-182 keeps a positive catalog decorator and pasted return separate from storage", async () => {
    runtime.level = level;
    window.history.replaceState(
      {},
      "",
      `/?app=${SLATE}&signin=connected&view=all`,
    );
    const later = delayed();
    api.readAccounts = () => later.promise;
    mount();
    const drawer = await screen.findByRole("dialog");
    noPositive(drawer);
    await waitFor(() =>
      expect(window.location.search).toBe(`?app=${SLATE}&view=all`),
    );
    expect(
      await within(drawer).findByRole("status", {
        name: "Checking connection",
      }),
    ).toBeVisible();
    const unknown = "We couldn't check whether your sign-in was saved.";
    expect(within(drawer).queryByText(unknown)).toBeNull();
    expect(toast).not.toHaveBeenCalled();
    await act(async () => {
      later.release(listOf([account()]));
    });
    expect(await within(drawer).findByText(unknown)).toBeVisible();
    expect(await within(drawer).findAllByText(ACCOUNT_SAVED)).not.toHaveLength(
      0,
    );
    noPositive(drawer);
    expect(
      within(drawer).queryByRole("button", { name: /Try a tool/ }),
    ).not.toBeInTheDocument();
    noWrites();
  });
});

it("uses the default checking status in every surface and rolls back together", async () => {
  vi.stubEnv(FLAG, undefined);
  runtime.liveState = "checking";
  window.history.replaceState({}, "", `/?signin=connected&app=${SLATE}`);
  const { redraw } = mount();
  let drawer = await screen.findByRole("dialog");
  const unknown = "We couldn't check whether your sign-in was saved.";
  // A pasted return is not positive proof, even after the scoped read settles.
  expect(await within(drawer).findByText(unknown)).toBeVisible();
  for (const [flag, label] of [
    [undefined, "Checking connection"],
    ["false", ACCOUNT_SAVED],
  ]) {
    vi.stubEnv(FLAG, flag);
    redraw();
    const accounts = within(drawer).getByRole("region", { name: "Accounts" });
    expect(within(accounts).getByText(label)).toBeVisible();
    expect(within(drawer).getAllByText(label)).toHaveLength(2);
    noPositive(drawer);
    await close(drawer);
    for (const surface of [await row(), await strip()]) {
      expect(within(surface).getByText(label)).toBeVisible();
      noPositive(surface);
    }
    fireEvent.click(count(0));
    expect(await screen.findByText("No confirmed connections")).toBeVisible();
    expect(screen.queryByTestId(`row-${SLATE}`)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Browse all apps" }));
    if (!flag) drawer = await open();
  }
  noWrites();
});

it("withdraws the saved sign-in server receipt after a failed catalog refresh", async () => {
  api.configure = { configured: false };
  api.readAccounts = async () => listOf([]);
  const { client } = mount();
  const drawer = within(await open());
  expect(await drawer.findByText("Sign-in server saved")).toBeVisible();

  const read = api.get.getMockImplementation();
  api.get.mockImplementation(async (url) => {
    if (url === CATALOG) throw new Error("Catalog refresh unavailable");
    return read(url);
  });
  await act(() => client.invalidateQueries({ queryKey: CATALOG_QUERY_KEY }));

  expect(await drawer.findByText("Sign-in setup not checked")).toBeVisible();
  expect(drawer.queryByText("Sign-in server saved")).not.toBeInTheDocument();
  expect(drawer.queryByText("OAuth app configured")).not.toBeInTheDocument();
  noWrites();
});

it("reports Connected in the OAuth receipt, row and count when current live proof confirms", async () => {
  runtime.liveState = "ready";
  mount();
  expect(await within(await row()).findByText("Connected")).toBeVisible();
  expect(count(1)).toBeVisible();
  const drawer = within(await open());
  expect(await drawer.findByText("Your sign-in: Connected")).toBeVisible();
  expect(
    drawer.queryByText("Your sign-in: Sign-in not checked"),
  ).not.toBeInTheDocument();
  noWrites();
});

it("cannot use scoped live evidence while the B5 sign-in gate is withheld", async () => {
  runtime.b5Minimum = false;
  runtime.liveState = "ready";
  window.history.replaceState({}, "", `/?signin=connected&app=${SLATE}`);
  mount();
  const drawer = await screen.findByRole("dialog");
  await within(drawer).findByText("OAuth app configured");
  noPositive(drawer);
  expect(within(drawer).queryByTestId("drawer-notice")).not.toBeInTheDocument();
  expect(within(drawer).queryByRole("button", { name: /^Sign in/ })).toBeNull();
  await close(drawer);
  expect(count(0)).toBeVisible();
  expect(within(await row()).getByText(ACCOUNT_SAVED)).toBeVisible();
  expect(within(await strip()).getByText(ACCOUNT_SAVED)).toBeVisible();
  noWrites();
});

it.each([
  ["legacy app flag", { connected: false }, { connected: true }],
  ["legacy isConnected", { connected: true }, {}],
  ["configured setup", { connected: false }, { configured: true }],
])(
  "G-007 does not confirm an OAuth method from %s",
  async (_case, server, app) => {
    api.apps = [card(server, app)];
    expect(isConnected(api.apps[0])).toBe(_case === "legacy isConnected");
    api.readAccounts = async () => listOf([]);
    mount();
    noPositive(await row());
    expect(count(0)).toBeVisible();
    const drawer = await open();
    noPositive(drawer);
    expect(within(drawer).queryByText(ACCOUNT_SAVED)).not.toBeInTheDocument();
    await close(drawer);
    fireEvent.click(count(0));
    expect(await screen.findByText("No confirmed connections")).toBeVisible();
    noWrites();
  },
);

it("G-007 rejects an independently optimistic legacy sign-in block", async () => {
  runtime.optimisticBlock = true;
  api.apps = [card({ connected: false })];
  api.readAccounts = async () => listOf([]);
  expect(isConnected(api.apps[0])).toBe(false);
  mount();
  noPositive(await row());
  expect(count(0)).toBeVisible();
  noPositive(await open());
  noWrites();
});

it("G-007 permits listing stored account tools without confirming gateway access", async () => {
  mount();
  expect(await within(await strip()).findByText(ACCOUNT_SAVED)).toBeVisible();
  const drawer = await open();
  fireEvent.click(
    await within(drawer).findByRole("button", {
      name: "View your account's tools",
    }),
  );
  expect(await within(drawer).findByText("Search notes")).toBeVisible();
  expect(api.get.mock.calls.map(([path]) => path)).toContain(TOOLS);
  noPositive(drawer);
  await close(drawer);
  expect(count(0)).toBeVisible();
  fireEvent.click(count(0));
  expect(await screen.findByText("No confirmed connections")).toBeVisible();
  fireEvent.click(
    within(screen.getByRole("group", { name: "Show" })).getByRole("button", {
      name: "All",
    }),
  );
  noPositive(await open());
  noWrites();
});

it.each([8, 3])(
  "G-168 lists an existing grant without offering OAuth recovery while unreleased for role %s",
  async (level) => {
    runtime.level = level;
    runtime.b5Minimum = false;
    api.apps = [card({ start_url: `${ACCOUNTS}${SLATE}/start/` })];
    const { client } = mount();
    const drawer = within(await open());
    fireEvent.click(
      await drawer.findByRole("button", { name: "View your account's tools" }),
    );
    expect(await drawer.findByText("Search notes")).toBeVisible();
    expect(drawer.getAllByText(ACCOUNT_SAVED)[0]).toBeVisible();
    expect(drawer.queryByText(/personal gateway key/i)).not.toBeInTheDocument();
    expect(
      drawer.queryByRole("button", { name: /^Run/i }),
    ).not.toBeInTheDocument();
    noPositive(drawer.getByRole("region", { name: "Your account's tools" }));

    const original = api.get.getMockImplementation();
    api.get.mockImplementation(async (url) => {
      if (url !== TOOLS) return original(url);
      throw Object.assign(new Error("Account tools refused"), {
        response: { status: 409, data: { code: "signin_needed" } },
      });
    });
    await act(() =>
      client.invalidateQueries({ queryKey: [ACCOUNT_TOOLS_QUERY_KEY] }),
    );
    expect(
      await drawer.findByText("Your Slate Mail account needs a new sign-in."),
    ).toBeVisible();
    expect(drawer.queryByText("Search notes")).not.toBeInTheDocument();
    expect(drawer.getByRole("button", { name: "Hide tools" })).toBeEnabled();
    expect(
      drawer.queryByRole("button", { name: /^(Sign in|Retry)/i }),
    ).not.toBeInTheDocument();
    const reads = api.get.mock.calls.map(([path]) => path);
    expect(reads.filter((path) => path === TOOLS)).toHaveLength(2);
    expect(reads).not.toContain(`${ACCOUNTS}${SLATE}/start/`);
    noWrites();
  },
);

it("G-230 and G-267 ignore delayed decorators without current live or matching own evidence", async () => {
  const positiveDecorator = {
    gateway_readiness: {
      state: "ready",
      org_id: "org-other",
      grant_revision: "first",
      route: "old",
    },
    connected: true,
  };
  api.apps = [card(positiveDecorator)];
  const later = delayed();
  api.readAccounts = () => later.promise;
  const { client } = mount();
  const drawer = await open();
  noPositive(drawer);
  await act(async () => {
    later.release(listOf([connected("wrong-server")]));
  });
  noPositive(drawer);
  expect(within(drawer).queryByText(ACCOUNT_SAVED)).not.toBeInTheDocument();
  api.readAccounts = async () => {
    throw new Error("Account read unavailable");
  };
  await act(async () => {
    await client.invalidateQueries({
      queryKey: ["gateway-mcp-my-connections"],
    });
  });
  noPositive(drawer);
  api.readAccounts = async () =>
    listOf([connected(SLATE, { connected: false })]);
  await act(async () => {
    await client.invalidateQueries({
      queryKey: ["gateway-mcp-my-connections"],
    });
  });
  expect(await within(drawer).findByText(UNCHECKED)).toBeVisible();
  noPositive(drawer);
  await close(drawer);
  noPositive(await row());
  expect(count(0)).toBeVisible();
  noWrites();
});

it("G-264 does not let a saved shared method borrow personal grant evidence", async () => {
  api.apps = [
    card({
      credential_mode: "shared",
      connected: true,
      accounts: [slateAccount({ mine: false, scope: "shared" })],
    }),
  ];
  api.configure = { configured: true, mode: "shared", gateway_synced: true };
  mount();
  expect(await within(await row()).findByText(ACCOUNT_SAVED)).toBeVisible();
  expect(count(0)).toBeVisible();
  const drawer = await open();
  noPositive(drawer);
  expect(within(drawer).getAllByText(UNCHECKED).length).toBeGreaterThan(0);
  expect(
    within(drawer).queryByRole("button", { name: /Try a tool/ }),
  ).not.toBeInTheDocument();
  noWrites();
});

it.each(["key", "no_key"])(
  "AT-L-182-r2c releases an independently applied %s with OAuth sign-in withheld",
  async (method) => {
    runtime.b5Minimum = false;
    const key = method === "key";
    const provider = {
      id: "notes-provider",
      credential: key
        ? { mode: "shared", kind: "api_key", label: "API key" }
        : { mode: "none", kind: "none" },
    };
    const notes = {
      id: "notes",
      name: "Notes",
      providers: [provider],
      default_provider: provider.id,
      servers: [],
    };
    const persisted = {
      server_id: notes.id,
      provider: provider.id,
      catalog_ref: `${notes.id}/${provider.id}@1`,
      enabled: true,
      connected: true,
      credential_mode: provider.credential.mode,
    };
    api.apps.push(notes);
    api.post.mockImplementation(async (url) => {
      expect(url).toBe(`/agentcc/connectors/apps/${notes.id}/add/`);
      api.apps = [api.apps[0], { ...notes, servers: [persisted] }];
      return {
        data: {
          result: {
            app: notes.id,
            provider: provider.id,
            catalog_ref: persisted.catalog_ref,
            server_id: persisted.server_id,
            credential: provider.credential,
            gateway_synced: true,
            mcp_enabled: true,
            version: 10,
          },
        },
      };
    });
    const { redraw } = mount();
    fireEvent.click(await screen.findByTestId("row-notes"));
    let drawer = await screen.findByRole("dialog");
    fireEvent.click(
      within(drawer).getByRole("button", {
        name: key ? "Continue with API key" : "Continue without a key",
      }),
    );
    if (key)
      fireEvent.change(within(drawer).getByLabelText("API key"), {
        target: { value: "sk-test-synthetic-0001" },
      });
    fireEvent.click(
      within(drawer).getByRole("button", { name: "Connect", exact: true }),
    );
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    await within(drawer).findByText("Notes is connected.");
    await close(drawer);
    api.post.mockClear();

    for (const flag of [undefined, "false", undefined]) {
      vi.stubEnv(FLAG, flag);
      redraw();
      const total = flag === "false" ? 0 : 1;
      const label = total ? "Connected" : "Saved connection";
      noPositive(await row());
      const notesRow = screen.getByTestId("row-notes");
      expect(within(notesRow).getByText(label)).toBeVisible();
      fireEvent.click(notesRow);
      const notesDrawer = await screen.findByRole("dialog");
      expect(within(notesDrawer).getByText(label)).toBeVisible();
      await close(notesDrawer);
      fireEvent.click(count(total));
      expect(screen.queryByTestId(`row-${SLATE}`)).not.toBeInTheDocument();
      if (total) expect(screen.getByTestId("row-notes")).toBeVisible();
      else expect(screen.queryByTestId("row-notes")).not.toBeInTheDocument();
      fireEvent.click(
        within(screen.getByRole("group", { name: "Show" })).getByRole(
          "button",
          { name: "All" },
        ),
      );
      drawer = await open();
      expect(
        within(drawer).queryByRole("button", {
          name: /^(Sign in|Register|Save OAuth|Try a tool)/i,
        }),
      ).not.toBeInTheDocument();
      await within(drawer).findByText("OAuth app configured");
      noPositive(drawer);
      await close(drawer);
    }
    // An applied receipt for the previous gateway revision is no longer proof.
    runtime.gateway = { ...runtime.gateway, version: 11 };
    redraw();
    expect(count(0)).toBeVisible();
    expect(
      within(screen.getByTestId("row-notes")).getByText("Saved connection"),
    ).toBeVisible();
    noWrites();
  },
  60000,
);

it("AT-L-182-r2a retains only saved custody when an old readiness decorator has expired", async () => {
  api.apps = [
    card({
      connected: true,
      gateway_readiness: {
        state: "ready",
        valid_until: "2025-01-01T00:00:00Z",
      },
    }),
  ];
  mount();
  const drawer = await open();
  await within(drawer).findByText(UNCHECKED);
  noPositive(drawer);
  expect(
    within(drawer).queryByRole("button", { name: "Try a tool" }),
  ).not.toBeInTheDocument();
  await close(drawer);
  noPositive(await strip());
  expect(count(0)).toBeVisible();
  noWrites();
});

it("AT-L-182-r2b does not re-promote a delayed old grant decorator after the current grant is revoked", async () => {
  const pending = delayed();
  api.readAccounts = () => pending.promise;
  api.apps = [
    card({
      connected: true,
      gateway_readiness: {
        state: "ready",
        grant_revision: "old",
        route: "old",
      },
    }),
  ];
  mount();
  const drawer = await open();
  await act(async () => {
    pending.release(
      listOf([connected(SLATE, { status: "revoked", connected: false })]),
    );
  });
  noPositive(drawer);
  expect(within(drawer).queryByText(ACCOUNT_SAVED)).not.toBeInTheDocument();
  await close(drawer);
  expect(count(0)).toBeVisible();
  noPositive(await row());
  noWrites();
});
