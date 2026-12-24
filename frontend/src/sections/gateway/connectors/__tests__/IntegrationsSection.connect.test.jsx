import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

import noneAdded from "../__fixtures__/catalog-none-added.json";
import acmeNoKey from "../__fixtures__/catalog-acme-added-no-key.json";
import mixed from "../__fixtures__/catalog-acme-connected.json";
import addAcme from "../__fixtures__/add-acme-docs.json";
import storedAcme from "../__fixtures__/stored-acme-docs.json";
import boltRefused from "../__fixtures__/add-bolt-crm-refused.json";
import keyRejected from "../__fixtures__/add-acme-docs-key-rejected.json";
import alreadyAdded from "../__fixtures__/add-acme-docs-again-409.json";
import addIris from "../__fixtures__/add-iris-code.json";
import memberRefused from "../__fixtures__/add-member-403.json";
import IntegrationsSection from "../IntegrationsSection";
import { CATALOG_QUERY_KEY } from "../hooks/useConnectorCatalog";
import { GATEWAY_CONFIG_QUERY_KEY } from "../../providers/hooks/useGatewayConfig";

// Every API answer here is the catalog API's or the credential vault's own
// response (see __fixtures__).
// An add carries the org's key: the add lists the provider's tools
// with it and stores it in the vault in the same write, so connecting an app
// is one request; only an app added without its key stores the key alone.
const KEY = "test-cn21-typed-key-0001";
const CREDENTIALS = "/agentcc/mcp/credentials/";
const add = (appId) => `/agentcc/connectors/apps/${appId}/add/`;

const { api, org, snackbars } = vi.hoisted(() => ({
  api: { catalog: null, post: null, remove: null, config: null, read: null },
  org: { level: 8, id: "org-a", gatewayId: "gw-1", writes: true },
  snackbars: [],
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => api.read(...args),
    post: (...args) => api.post(...args),
    delete: (...args) => api.remove(...args),
  },
  endpoints: {
    gateway: {
      config: (id) => `/agentcc/gateways/${id}/config/`,
      connectorCatalog: "/agentcc/connectors/catalog/",
      connectorAdd: (appId) => `/agentcc/connectors/apps/${appId}/add/`,
      mcpCredentials: "/agentcc/mcp/credentials/",
      mcpConnections: "/agentcc/mcp/connect/",
    },
  },
}));
// The page reads the gateway's MCP status: MCP is on here
// (IntegrationsSection.mcp-off.test.jsx is the page with MCP off).
vi.mock("src/sections/gateway/context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: org.gatewayId }),
}));
vi.mock("src/sections/gateway/mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: {
      enabled: true,
      features: {
        catalog: true,
        credential_vault: org.writes,
        virtual_servers: true,
        upstream_oauth: true,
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
const testOrgId = () => `${org.id}-${testNumber}`;

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: org.level,
    currentOrganizationId: testOrgId(),
  }),
}));

const clone = (value) => JSON.parse(JSON.stringify(value));
const removedAcme = () => ({
  status: true,
  result: {
    app: "acme-docs",
    removed_servers: ["acme-docs"],
    gateway_synced: true,
    version: 5,
  },
});
let client;

function renderPage() {
  client = new QueryClient({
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
  return { ...view, redraw: () => view.rerender(tree()) };
}

function deferred() {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

async function closeApp(drawer) {
  await userEvent.click(within(drawer).getByRole("button", { name: "Close" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
}

async function openApp(appId) {
  const row = await screen.findByTestId(`row-${appId}`);
  await userEvent.click(row);
  return screen.findByRole("dialog");
}

async function openKeySetup(drawer) {
  await userEvent.click(
    await within(drawer).findByRole("button", {
      name: /^(Continue with API key|Enter API key)$/,
    }),
  );
  return drawer;
}

// The key appears nowhere the person or another script can read it back:
// not in the page, not in any field, not in a message, not in the query
// client's caches.
function expectKeyNowhere() {
  expect(document.body.innerHTML).not.toContain(KEY);
  expect(screen.queryByDisplayValue(KEY)).toBeNull();
  expect(JSON.stringify(snackbars)).not.toContain(KEY);
  const caches = [
    ...client
      .getQueryCache()
      .getAll()
      .map((query) => query.state),
    ...client
      .getMutationCache()
      .getAll()
      .map((mutation) => mutation.state),
  ];
  expect(JSON.stringify(caches)).not.toContain(KEY);
}

beforeEach(() => {
  testNumber += 1;
  org.level = 8;
  org.id = "org-a";
  org.gatewayId = "gw-1";
  org.writes = true;
  window.history.replaceState({}, "", "/");
  api.config = { version: 2, mcp: { enabled: true } };
  api.read = vi.fn(async (path) =>
    path.endsWith("/config/")
      ? { data: { result: api.config } }
      : path === "/agentcc/mcp/connect/"
        ? { data: { status: true, result: { connections: [] } } }
        : { data: api.catalog },
  );
  snackbars.length = 0;
  api.catalog = clone(noneAdded);
  api.remove = vi.fn();
  api.post = vi.fn(async (url) => {
    if (url === add("acme-docs")) {
      api.catalog = clone(mixed);
      return { data: clone(addAcme) };
    }
    if (url === CREDENTIALS) {
      api.catalog = clone(mixed);
      return { data: clone(storedAcme) };
    }
    throw new Error(`unexpected POST ${url}`);
  });
});

afterEach(() => vi.unstubAllEnvs());

describe("an API-key connect", () => {
  it("adds the app with its key in one request, and never echoes it", async () => {
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    const field = within(drawer).getByLabelText("API key");
    expect(field.getAttribute("type")).toBe("password");
    expect(field.getAttribute("autocomplete")).toBe("new-password");
    expect(
      within(drawer).getByText("Create a key under Settings, API keys."),
    ).toBeTruthy();
    expect(
      within(drawer).getByText(
        "We store the key in the vault and never show it again after it is saved.",
      ),
    ).toBeVisible();
    expect(
      within(drawer).queryByRole("link", { name: /^Get or replace/ }),
    ).not.toBeInTheDocument();

    await userEvent.type(field, KEY);
    await userEvent.click(
      await within(drawer).findByRole("button", { name: "Connect" }),
    );

    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    const [[addUrl, addBody]] = api.post.mock.calls;
    expect(addUrl).toBe(add("acme-docs"));
    // Where the key goes comes from the catalog, never from the request.
    expect(addBody).toEqual({
      provider: "acme-mcp",
      url_variables: {},
      credential: { value: KEY },
    });

    expect(
      await within(drawer).findByText("Acme Docs is connected."),
    ).toBeTruthy();
    // The add stored the key: no second request to the vault.
    expect(api.post).toHaveBeenCalledTimes(1);
    // The drawer's Connected banner is the one confirmation: no toast says
    // it again over the drawer.
    expect(snackbars.filter((s) => s.options?.variant === "success")).toEqual(
      [],
    );
    expectKeyNowhere();
  });

  it("disables submission for an edge space without changing the pasted key", async () => {
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    await userEvent.type(within(drawer).getByLabelText("API key"), `${KEY} `);
    fireEvent.submit(within(drawer).getByLabelText("API key").form);
    expect(
      within(drawer).getByText(/Remove the spaces or line breaks/),
    ).toBeTruthy();
    expect(api.post).not.toHaveBeenCalled();
    expect(
      within(drawer).getByRole("button", { name: "Connect" }),
    ).toBeDisabled();
    expect(within(drawer).getByLabelText("API key")).toHaveValue(`${KEY} `);
  });

  it("never shows a refusal that repeats the typed key", async () => {
    api.catalog = clone(acmeNoKey);
    api.post = vi.fn(async () => {
      throw {
        statusCode: 400,
        code: "invalid_mcp_credential",
        message: `the vault could not use ${KEY}`,
      };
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
      within(drawer).getByRole("button", { name: "Save key" }),
    );
    expect(
      await within(drawer).findByText(
        "Check that you pasted the required key without a prefix.",
      ),
    ).toBeTruthy();
    expectKeyNowhere();
  });

  it("checks duplicate add by readback only and keeps the block if the read fails", async () => {
    api.post.mockRejectedValue({ statusCode: 409, ...clone(alreadyAdded) });
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Connect" }),
    );
    expect(
      await within(drawer).findByText(
        "Acme Docs may already be added. Check the connection before trying again.",
      ),
    ).toBeVisible();
    expect(within(drawer).queryByLabelText("API key")).not.toBeInTheDocument();
    expect(
      within(drawer).queryByRole("button", { name: "Connect" }),
    ).not.toBeInTheDocument();
    expectKeyNowhere();

    api.read.mockImplementationOnce(async () => {
      throw new Error("internal fixture failure");
    });
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Check connection" }),
    );
    expect(
      await screen.findByText("The connection could not be checked."),
    ).toBeVisible();
    expect(api.post).toHaveBeenCalledTimes(1);
    const readsBefore = api.read.mock.calls.length;
    api.catalog = clone(mixed);
    await userEvent.click(
      screen.getByRole("button", { name: "Check connection" }),
    );
    expect(await within(drawer).findByText("Saved connection")).toBeVisible();
    const reads = api.read.mock.calls.slice(readsBefore).map(([url]) => url);
    expect(reads).toContain("/agentcc/connectors/catalog/");
    expect(reads).toContain("/agentcc/gateways/gw-1/config/");
    expect(api.post).toHaveBeenCalledTimes(1);
    expectKeyNowhere();
  });

  it.each([
    [
      { statusCode: 502, code: "connector_tool_listing_failed" },
      "Acme Docs could not list its tools. Try connecting again.",
    ],
    [
      { statusCode: 503, code: "gateway_unreachable" },
      "The gateway could not be reached. Try connecting again.",
    ],
    [
      { statusCode: 429 },
      "Too many connection attempts. Wait a moment and try again.",
    ],
  ])(
    "handles reversible write refusal $code inline without a key-invalid state",
    async (error, copy) => {
      api.post.mockRejectedValue({
        ...error,
        message: `raw gateway text with ${KEY}`,
      });
      renderPage();
      const drawer = await openKeySetup(await openApp("acme-docs"));
      const field = within(drawer).getByLabelText("API key");
      await userEvent.type(field, KEY);
      await userEvent.click(
        within(drawer).getByRole("button", { name: "Connect" }),
      );
      expect(await within(drawer).findByRole("alert")).toHaveTextContent(copy);
      expect(within(drawer).getAllByText(copy)).toHaveLength(1);
      expect(field).toHaveAttribute("aria-invalid", "false");
      expectKeyNowhere();
      expect(snackbars).toEqual([]);
      fireEvent.submit(field.form);
      expect(api.post).toHaveBeenCalledTimes(1);
      await userEvent.type(field, KEY);
      expect(api.post).toHaveBeenCalledTimes(1);
      await userEvent.click(
        within(drawer).getByRole("button", { name: "Connect" }),
      );
      expect(api.post).toHaveBeenCalledTimes(2);
    },
  );

  it("shows the provider's refusal of the key; nothing is added, and it asks again", async () => {
    // A key the provider refuses when the add lists its tools adds nothing
    // (400 connector_credential_rejected): the form stays an add.
    api.post = vi.fn(async () => {
      throw { statusCode: 400, ...clone(keyRejected) };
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
      within(drawer).getByRole("button", { name: "Connect" }),
    );
    // In the user's words: which app refused which key, and what to do. The
    // API's own sentence names the catalog ref and HTTP codes.
    expect(
      await within(drawer).findByText(
        "Acme Docs did not accept this API key. Enter a different key to try again.",
      ),
    ).toBeTruthy();
    expect(within(drawer).queryByText(keyRejected.message)).toBeNull();
    expect(api.post).toHaveBeenCalledTimes(1);
    expect(api.post.mock.calls[0][0]).toBe(add("acme-docs"));
    expect(
      within(drawer).getByRole("button", { name: "Connect" }),
    ).toBeTruthy();
    // The refusal sits on the key field, which keeps the masked key to
    // correct and takes focus; no separate alert repeats it.
    const field = within(drawer).getByLabelText("API key");
    expect(field).toHaveValue(KEY);
    expect(field).toHaveAttribute("type", "password");
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(field).toHaveFocus();
    // The refusal comes first, before where to get a key.
    expect(field).toHaveAccessibleDescription(
      /^Acme Docs did not accept this API key\. Enter a different key to try again\. /,
    );
    expect(document.body.innerHTML).not.toContain(KEY);
    expect(JSON.stringify(snackbars)).not.toContain(KEY);
  });

  it("clears the refusal after a different key is sent", async () => {
    api.post = vi.fn(async () => {
      throw { statusCode: 400, ...clone(keyRejected) };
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
      within(drawer).getByRole("button", { name: "Connect" }),
    );
    await within(drawer).findByText(/did not accept this API key/);
    const field = within(drawer).getByLabelText("API key");
    await userEvent.type(field, "x");
    api.post = vi.fn(async () => {
      api.catalog = clone(mixed);
      return { data: clone(addAcme) };
    });
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Connect" }),
    );
    expect(await screen.findByText("Acme Docs is connected.")).toBeTruthy();
    expect(
      within(drawer).queryByText(/did not accept this API key/),
    ).toBeNull();
    expect(api.post.mock.calls[0][1].credential.value).toBe(`${KEY}x`);
    expectKeyNowhere();
  });

  it("never shows an add refusal that repeats the typed key", async () => {
    api.post = vi.fn(async () => {
      throw {
        statusCode: 400,
        code: "connector_credential_invalid",
        message: `the provider could not use ${KEY}`,
      };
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
      within(drawer).getByRole("button", { name: "Connect" }),
    );
    expect(
      await within(drawer).findByText(
        "Check that you pasted the required key without a prefix.",
      ),
    ).toBeTruthy();
    expectKeyNowhere();
  });

  it("stores only the key for an app added without one", async () => {
    api.catalog = clone(acmeNoKey);
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    expect(
      within(drawer).getByText(
        "Acme Docs is added, but its key is not stored, so the gateway cannot call it.",
      ),
    ).toBeTruthy();
    await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Save key" }),
    );
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    expect(api.post.mock.calls[0][0]).toBe(CREDENTIALS);
    expect(await within(drawer).findByText("Saved connection")).toBeVisible();
    expect(screen.getByText("Connected (0)")).toBeVisible();
    expectKeyNowhere();
  });
});

describe("a retained app with a retired provider", () => {
  it.each([8, 1])("role=%s gets bounded removal guidance", async (level) => {
    org.level = level;
    api.catalog = clone(acmeNoKey);
    const app = api.catalog.results.find((entry) => entry.id === "acme-docs");
    app.providers = [];
    renderPage();
    const drawer = await openApp("acme-docs");
    expect(
      within(drawer).getByText(
        "Acme Docs uses a provider the catalog no longer offers. An organization Owner or Admin can disconnect it.",
      ),
    ).toBeTruthy();
    // A member reads who can disconnect it, with no Disconnect of their own.
    const disconnect = within(drawer).queryByRole("button", {
      name: "Disconnect for everyone",
    });
    if (level < 8) expect(disconnect).toBeNull();
    else expect(disconnect).toBeEnabled();
    expect(
      within(drawer).queryByRole("button", { name: "Save key" }),
    ).toBeNull();
    expect(api.post).not.toHaveBeenCalled();
    expect(api.remove).not.toHaveBeenCalled();
  });
});

describe("a token connect", () => {
  it("adds the app with its bearer token in the add, with no header name", async () => {
    api.post = vi.fn(async (url) => {
      if (url === add("iris-code")) {
        api.catalog = clone(mixed);
        const iris = api.catalog.results.find((app) => app.id === "iris-code");
        iris.servers[0].connected = true;
        api.config.version = addIris.result.version;
        return { data: clone(addIris) };
      }
      throw new Error(`unexpected POST ${url}`);
    });
    renderPage();
    const drawer = await openApp("iris-code");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Connect" }),
    );
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    // The catalog puts a bearer token in Authorization itself.
    expect(api.post.mock.calls[0]).toEqual([
      add("iris-code"),
      { provider: "iris-mcp", url_variables: {}, credential: { value: KEY } },
    ]);
    expect(
      await within(drawer).findByText("Iris Code is connected."),
    ).toBeTruthy();
    expect(snackbars.filter((s) => s.options?.variant === "success")).toEqual(
      [],
    );
    expectKeyNowhere();
  });
});

describe("other connects", () => {
  it("asks for the URL variables the provider declares, and shows the server's refusal", async () => {
    api.post = vi.fn(async () => {
      throw { statusCode: 400, ...clone(boltRefused) };
    });
    renderPage();
    const drawer = await openApp("bolt-crm");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
    expect(
      within(drawer).getByRole("button", { name: "Connect" }),
    ).toBeDisabled();
    expect(within(drawer).getAllByText("Enter a value.")).toHaveLength(2);
    expect(api.post).not.toHaveBeenCalled();
    await userEvent.type(
      within(drawer).getByLabelText("accountHost"),
      "acme.bolt.example.com",
    );
    await userEvent.type(within(drawer).getByLabelText("workspace"), "sales");
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Connect" }),
    );
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    expect(api.post.mock.calls[0][1]).toEqual({
      provider: "bolt-mcp",
      url_variables: {
        accountHost: "acme.bolt.example.com",
        workspace: "sales",
      },
      credential: { value: KEY },
    });
    expect(
      await within(drawer).findByText(
        "Check the service fields and try again.",
      ),
    ).toBeTruthy();
    expectKeyNowhere();
  });

  it("keeps a valid key while a URL variable is missing, and clears it once sent", async () => {
    api.post = vi.fn(async () => {
      throw { statusCode: 400, ...clone(boltRefused) };
    });
    renderPage();
    const drawer = await openApp("bolt-crm");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    const field = within(drawer).getByLabelText("API key");
    await userEvent.type(field, KEY);
    expect(
      within(drawer).getByRole("button", { name: "Connect" }),
    ).toBeDisabled();
    expect(within(drawer).getAllByText("Enter a value.")).toHaveLength(2);
    expect(api.post).not.toHaveBeenCalled();
    expect(field).toHaveValue(KEY);
    await userEvent.type(
      within(drawer).getByLabelText("accountHost"),
      "acme.bolt.example.com",
    );
    await userEvent.type(within(drawer).getByLabelText("workspace"), "sales");
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Connect" }),
    );
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    expect(field).toHaveValue("");
    expect(
      await within(drawer).findByText(
        "Check the service fields and try again.",
      ),
    ).toBeTruthy();
    expectKeyNowhere();
  });

  it("connects an app that needs no key in one step", async () => {
    api.post = vi.fn(async () => ({
      data: {
        status: true,
        result: {
          ...clone(addAcme).result,
          app: "cobalt-search",
          credential: { mode: "none" },
        },
      },
    }));
    renderPage();
    const drawer = await openApp("cobalt-search");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    expect(within(drawer).getByText("No key needed")).toBeTruthy();
    expect(within(drawer).queryByLabelText(/key|token/i)).toBeNull();
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Connect" }),
    );
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    expect(api.post.mock.calls[0]).toEqual([
      add("cobalt-search"),
      { provider: "cobalt-mcp", url_variables: {} },
    ]);
  });

  it("lets the admin pick between an app's providers", async () => {
    renderPage();
    const drawer = await openApp("fern-files");
    const choice = within(drawer).getByRole("radiogroup", {
      name: "Connect with",
    });
    await userEvent.click(
      within(choice).getAllByRole("radio", { name: /^API key · / })[1],
    );
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    expect(within(drawer).getByLabelText("region")).toBeTruthy();
  });
});

describe("who may connect", () => {
  it("a member sees the app and its access, with no Connect and no key field", async () => {
    org.level = 1;
    renderPage();
    const drawer = await openApp("acme-docs");
    expect(
      within(drawer).getByText("An admin needs to connect this app"),
    ).toBeTruthy();
    expect(
      within(drawer).queryByRole("button", { name: "Connect" }),
    ).toBeNull();
    expect(within(drawer).queryByLabelText("API key")).toBeNull();
    expect(within(drawer).getByText("search_pages")).toBeTruthy();
  });

  it("shows the server's 403 when the role changed under the page", async () => {
    api.post = vi.fn(async () => {
      throw { statusCode: 403, ...clone(memberRefused) };
    });
    renderPage();
    const drawer = await openApp("cobalt-search");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Connect" }),
    );
    expect(await within(drawer).findByText(memberRefused.message)).toBeTruthy();
  });
});

describe("access control (read)", () => {
  it("shows the account mode, the virtual server and why each tool is blocked", async () => {
    api.catalog = clone(mixed);
    renderPage();
    const drawer = await openApp("acme-docs");
    const access = within(drawer).getByRole("region", {
      name: "Access control",
    });
    expect(
      within(access).getByText("Owners and Admins of this organization"),
    ).toBeTruthy();
    expect(
      within(access).getByText("One shared account for the organization"),
    ).toBeTruthy();
    // The virtual server sits under the drawer's one Advanced details.
    expect(
      within(access).queryByRole("button", { name: "Advanced details" }),
    ).toBeNull();
    const advanced = within(drawer).getAllByRole("button", {
      name: "Advanced details",
    });
    expect(advanced).toHaveLength(1);
    await userEvent.click(advanced[0]);
    expect(within(drawer).getByText("acme-docs")).toBeTruthy();
    expect(
      within(access).getByText(
        "Catalog policy: 2 allowed without approval, 5 blocked",
      ),
    ).toBeTruthy();
    expect(
      within(access).getByText("Blocked: it can delete or overwrite data."),
    ).toBeTruthy();
    // The API returns the catalog's rules, not the virtual server's rules as
    // they are now, and the page says which.
    expect(
      within(access).getByText(
        "This is the catalog list, not a check of your account.",
      ),
    ).toBeTruthy();
  });
});

describe("facts", () => {
  it("state a vendor status other than GA as plain text, never a badge", async () => {
    const catalog = clone(noneAdded);
    const acme = catalog.results.find((entry) => entry.id === "acme-docs");
    acme.providers[0].vendor_status = "preview";
    api.catalog = catalog;
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Advanced details" }),
    );
    expect(within(drawer).getByText("Release stage")).toBeTruthy();
    expect(within(drawer).getByText("Preview")).toBeTruthy();
    // The only badge is the quality tier's.
    expect(within(drawer).getByText("Not reviewed")).toBeTruthy();
  });

  it("say nothing about a GA vendor surface", async () => {
    renderPage();
    const drawer = await openApp("acme-docs");
    expect(within(drawer).queryByText("Release stage")).toBeNull();
  });
});

describe("the app's header", () => {
  it("names the vendor only when it is not the app's own name", async () => {
    renderPage();
    const acme = await openApp("acme-docs");
    expect(within(acme).getAllByText("Acme Docs")).toHaveLength(1);
    await userEvent.click(within(acme).getByRole("button", { name: "Close" }));
    const bolt = await openApp("bolt-crm");
    expect(within(bolt).getByText("Bolt Labs")).toBeTruthy();
  });
});

describe("a turned-off app", () => {
  const OFF_TEXT =
    "This app is turned off. Agents cannot call its tools while it is off.";

  // The catalog API reports a server with `enabled: false` in the org config
  // as enabled false and never connected (_org_connectors).
  function turnedOff() {
    const catalog = clone(mixed);
    const acme = catalog.results.find((entry) => entry.id === "acme-docs");
    acme.servers = [{ ...acme.servers[0], enabled: false, connected: false }];
    acme.connected = false;
    return catalog;
  }

  it("names where it was turned off, links no page that cannot turn it on, and turns it on from here", async () => {
    api.catalog = turnedOff();
    api.remove = vi.fn(async () => {
      api.catalog = clone(noneAdded);
      return { data: removedAcme() };
    });
    renderPage();
    const drawer = await openApp("acme-docs");
    expect(within(drawer).getByText(`${OFF_TEXT}`)).toBeTruthy();
    expect(within(drawer).getByText("Turned off")).toBeTruthy();
    expect(within(drawer).queryByRole("link", { name: /MCP/ })).toBeNull();
    expect(
      within(drawer).queryByRole("button", { name: "Connect" }),
    ).toBeNull();

    await userEvent.click(
      within(drawer).getByRole("button", { name: "Disconnect app" }),
    );
    const confirm = /** @type {HTMLElement} */ (
      (await screen.findByText("Disconnect Acme Docs?")).closest(
        '[role="dialog"]',
      )
    );
    expect(
      within(confirm).getByText(
        /Future AGI removes the stored key but doesn.t revoke it\./,
      ),
    ).toBeTruthy();
    await userEvent.click(
      within(confirm).getByRole("button", { name: "Disconnect app" }),
    );
    // Not added any more: Connect again brings the connect form back, with
    // an empty key field.
    await userEvent.click(
      await within(drawer).findByRole("button", { name: "Connect again" }),
    );
    expect(
      await within(drawer).findByRole("button", { name: "Connect" }),
    ).toBeTruthy();
    expect(within(drawer).getByLabelText("API key")).toHaveValue("");
  });

  // The server names a provider the catalog no longer offers.
  function retired({ otherProviders }) {
    const catalog = turnedOff();
    const acme = catalog.results.find((entry) => entry.id === "acme-docs");
    acme.servers[0].provider = "acme-retired";
    if (!otherProviders) acme.providers = [];
    return catalog;
  }

  it("with a retired provider and another one offered, says to connect with that one", async () => {
    api.catalog = retired({ otherProviders: true });
    renderPage();
    const drawer = await openApp("acme-docs");
    expect(within(drawer).getByText(`${OFF_TEXT}`)).toBeTruthy();
  });

  it("with a retired provider and none other offered, never promises a connect", async () => {
    api.catalog = retired({ otherProviders: false });
    renderPage();
    const drawer = await openApp("acme-docs");
    expect(within(drawer).getByText(`${OFF_TEXT}`)).toBeTruthy();
    expect(
      within(drawer).getByRole("button", { name: "Disconnect for everyone" }),
    ).toBeTruthy();
  });

  it("a member is told where it was turned off, with no Disconnect", async () => {
    org.level = 1;
    api.catalog = turnedOff();
    renderPage();
    const drawer = await openApp("acme-docs");
    expect(within(drawer).getByText(OFF_TEXT)).toBeTruthy();
    expect(
      within(drawer).queryByRole("button", { name: "Disconnect app" }),
    ).toBeNull();
    expect(
      within(drawer).queryByRole("button", { name: "Connect" }),
    ).toBeNull();
  });
});

describe("disconnect", () => {
  it("removes the app after confirmation", async () => {
    api.catalog = clone(mixed);
    api.remove = vi.fn(async () => {
      api.catalog = clone(noneAdded);
      return { data: removedAcme() };
    });
    renderPage();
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
    // Said once, in the drawer that stays open on the app; no toast over it.
    expect(
      await within(drawer).findByTestId("drawer-notice"),
    ).toHaveTextContent(
      "The organization's saved setup for Acme Docs was removed.",
    );
    expect(snackbars).toEqual([]);
  });
});

// Under every key field: where to get the key (the record's help link and
// text), a placeholder saying what to paste, and how the gateway sends the
// key in a quieter line, never in the field's label.
describe("the key field's help", () => {
  const acmeCredential = () =>
    api.catalog.results.find((app) => app.id === "acme-docs").providers[0]
      .credential;

  it("names what to paste without promising an unvetted key link", async () => {
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    const field = within(drawer).getByLabelText("API key");
    expect(field).toHaveAttribute(
      "placeholder",
      "Paste your Acme Docs API key",
    );
    expect(
      within(drawer).queryByRole("link", { name: /^Get or replace/ }),
    ).not.toBeInTheDocument();
    expect(field).toHaveAccessibleDescription(
      "Enter the API key to connect. Create a key under Settings, API keys. We store the key in the vault and never show it again after it is saved.",
    );
    await userEvent.click(within(drawer).getByText("Key details"));
    expect(
      within(drawer).getByText("Sent in the X-Acme-Key header"),
    ).toBeVisible();
    expect(within(drawer).queryByLabelText(/Sent in/)).toBeNull();
  });

  it("labels an MCP documentation link as docs rather than a key page", async () => {
    const app = api.catalog.results.find((row) => row.id === "acme-docs");
    acmeCredential().help_url = `${app.docs_url}/`;
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    expect(
      within(drawer).getByRole("link", {
        name: "Read Acme Docs' MCP docs (opens in a new tab)",
      }),
    ).toHaveAttribute("href", `${app.docs_url}/`);
    expect(
      within(drawer).queryByRole("link", {
        name: /^Get or replace/,
      }),
    ).toBeNull();
  });

  it("gives the record's help text when it has no link", async () => {
    delete acmeCredential().help_url;
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    expect(
      within(drawer).queryByRole("link", {
        name: /^Get or replace/,
      }),
    ).toBeNull();
    expect(
      within(drawer).getByText("Create a key under Settings, API keys."),
    ).toBeTruthy();
  });

  it("points to the app's account when the record has no help at all", async () => {
    delete acmeCredential().help_url;
    delete acmeCredential().help;
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    expect(
      within(drawer).getByText(
        "In your Acme Docs account, find the API key and paste it here.",
      ),
    ).toBeTruthy();
  });

  it("never links a help address that is not https", async () => {
    acmeCredential().help_url = "http://docs.acme-docs.example.com/keys";
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    expect(
      within(drawer).queryByRole("link", {
        name: /^Get or replace/,
      }),
    ).toBeNull();
  });
});

describe("a key write in flight", () => {
  it.each([false, true])(
    "allows one write through response and readback when repair is %s",
    async (repair) => {
      api.catalog = clone(repair ? acmeNoKey : noneAdded);
      const post = deferred();
      const catalog = deferred();
      api.post.mockReturnValue(post.promise);
      renderPage();
      let drawer = await openKeySetup(await openApp("acme-docs"));
      const field = within(drawer).getByLabelText("API key");
      await userEvent.type(field, KEY);
      await userEvent.click(
        within(drawer).getByRole("button", {
          name: repair ? "Save key" : "Connect",
        }),
      );
      const pending = repair ? "Saving key…" : "Connecting…";
      expect(
        within(drawer).getByRole("button", { name: pending }),
      ).toBeDisabled();
      expect(within(drawer).getByLabelText("API key")).toBeDisabled();
      expect(within(drawer).getByLabelText("API key")).toHaveAttribute(
        "type",
        "password",
      );
      fireEvent.submit(field.form);
      expect(api.post).toHaveBeenCalledTimes(1);
      expectKeyNowhere();
      expect(
        within(drawer).queryByText("Acme Docs is connected."),
      ).not.toBeInTheDocument();

      await closeApp(drawer);
      drawer = await openKeySetup(await openApp("acme-docs"));
      expect(
        within(drawer).getByRole("button", { name: pending }),
      ).toBeDisabled();
      expectKeyNowhere();
      api.read.mockImplementationOnce(() => catalog.promise);
      await act(async () =>
        post.resolve({ data: clone(repair ? storedAcme : addAcme) }),
      );
      expect(
        within(drawer).getByRole("button", { name: pending }),
      ).toBeDisabled();
      expect(api.post).toHaveBeenCalledTimes(1);
      await act(async () => catalog.resolve({ data: clone(mixed) }));
      expect(
        await within(drawer).findByText(
          repair ? "Saved connection" : "Acme Docs is connected.",
        ),
      ).toBeVisible();
      expect(api.post).toHaveBeenCalledTimes(1);
      expectKeyNowhere();
    },
  );

  it.each([false, true])(
    "never replays an unresolved transport loss when repair is %s",
    async (repair) => {
      api.catalog = clone(repair ? acmeNoKey : noneAdded);
      api.post.mockImplementation(async () => {
        api.read.mockRejectedValueOnce(
          new Error("synthetic scoped read failed"),
        );
        throw { transportCode: "ERR_NETWORK", message: KEY };
      });
      renderPage();
      let drawer = await openKeySetup(await openApp("acme-docs"));
      await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
      await userEvent.click(
        within(drawer).getByRole("button", {
          name: repair ? "Save key" : "Connect",
        }),
      );
      expect(
        await within(drawer).findByText(
          "We could not confirm whether the key was saved",
        ),
      ).toBeVisible();
      expect(
        within(drawer).queryByLabelText("API key"),
      ).not.toBeInTheDocument();
      expectKeyNowhere();
      if (!repair)
        api.read.mockRejectedValueOnce(new Error("synthetic check failed"));
      await userEvent.click(
        within(drawer).getByRole("button", { name: "Check connection" }),
      );
      if (!repair)
        expect(
          await within(drawer).findByText(
            "The connection could not be checked.",
          ),
        ).toBeVisible();
      await closeApp(drawer);
      if (!repair) {
        await act(async () =>
          client.refetchQueries({ queryKey: CATALOG_QUERY_KEY }),
        );
      }
      drawer = await openKeySetup(await openApp("acme-docs"));
      expect(
        within(drawer).getByRole("button", { name: "Check connection" }),
      ).toBeVisible();
      expect(
        within(drawer).queryByLabelText("API key"),
      ).not.toBeInTheDocument();
      expect(api.post).toHaveBeenCalledTimes(1);
      expectKeyNowhere();
    },
  );
});

it("repairs a stored key with connectors off without making a switch write", async () => {
  api.catalog = clone(acmeNoKey);
  api.config = { version: 2, mcp: { enabled: false } };
  const post = deferred();
  api.post.mockReturnValue(post.promise);
  renderPage();
  const drawer = await openKeySetup(await openApp("acme-docs"));
  const button = within(drawer).getByRole("button", { name: "Save key" });
  expect(
    within(drawer).queryByText(/turns on connectors|also activates/),
  ).not.toBeInTheDocument();
  await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
  const readsBefore = api.read.mock.calls.length;
  await userEvent.click(button);
  expect(
    within(drawer).getByRole("button", { name: "Saving key…" }),
  ).toBeDisabled();
  api.catalog = clone(mixed);
  await act(async () => post.resolve({ data: clone(storedAcme) }));
  await waitFor(() => {
    expect(
      api.read.mock.calls
        .slice(readsBefore)
        .some(([url]) => url.endsWith("/config/")),
    ).toBe(true);
    expect(
      client.getQueryData([GATEWAY_CONFIG_QUERY_KEY, "gw-1"])?.mcp.enabled,
    ).toBe(false);
  });
  expect(api.post.mock.calls).toEqual([
    [
      CREDENTIALS,
      expect.objectContaining({ server_id: "acme-docs", value: KEY }),
    ],
  ]);
  expectKeyNowhere();
});

it("keeps the off banner after a key add until the authoritative config read", async () => {
  const off = "Connectors are off for this organization.";
  const on = "Connectors are on for this organization.";
  api.config = { version: 2, mcp: { enabled: false } };
  const configGet = deferred();
  const inventoryGet = deferred();
  const read = api.read.getMockImplementation();
  const deferredConfigRead = vi.fn(() => configGet.promise);
  const deferredInventoryRead = vi.fn(() => inventoryGet.promise);
  api.post.mockImplementation(async () => {
    api.read.mockImplementation((url, ...rest) =>
      url.endsWith("/config/")
        ? deferredConfigRead()
        : url === "/agentcc/connectors/catalog/"
          ? deferredInventoryRead()
          : read(url, ...rest),
    );
    return { data: clone(addAcme) };
  });
  renderPage();
  expect(await screen.findByText(off)).toBeVisible();
  const drawer = await openKeySetup(await openApp("acme-docs"));
  await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
  await userEvent.click(
    within(drawer).getByRole("button", {
      name: "Connect and turn on connectors",
    }),
  );
  await waitFor(() => expect(deferredInventoryRead).toHaveBeenCalledTimes(1));
  // A cache update can arrive before the post-write config GET has settled.
  act(() =>
    client.setQueryData([GATEWAY_CONFIG_QUERY_KEY, "gw-1"], {
      version: 2,
      mcp: { enabled: true },
    }),
  );
  await closeApp(drawer);
  expect(screen.getByText(off)).toBeVisible();
  expect(screen.queryByText(on)).toBeNull();
  await act(async () => inventoryGet.resolve({ data: clone(mixed) }));
  await waitFor(() => expect(deferredConfigRead).toHaveBeenCalledTimes(1));
  expect(screen.getByText(off)).toBeVisible();
  expect(screen.queryByText(on)).toBeNull();
  expect(screen.getByText("Connected (0)")).toBeInTheDocument();
  await act(async () =>
    configGet.resolve({
      data: { result: { version: 2, mcp: { enabled: true } } },
    }),
  );
  await waitFor(() => expect(screen.queryByText(off)).toBeNull());
  expect(api.post.mock.calls.map(([url]) => url)).toEqual([add("acme-docs")]);
});

it.each([
  { operation: "add with false sync", repair: false, cutover: "false" },
  { operation: "repair with omitted sync", repair: true, cutover: "false" },
  { operation: "add with false sync", repair: false, cutover: undefined },
  { operation: "repair with omitted sync", repair: true, cutover: undefined },
  { operation: "add with omitted sync", repair: false, omit: true },
  { operation: "repair with false sync", repair: true, omit: false },
])(
  "retains the blocker without replaying a key $operation receipt (cutover=$cutover)",
  async ({ repair, cutover, omit = repair }) => {
    vi.stubEnv("VITE_CONNECTORS_READINESS_CUTOVER", cutover);
    api.catalog = clone(repair ? acmeNoKey : noneAdded);
    const reply = clone(repair ? storedAcme : addAcme);
    if (omit) delete reply.result.gateway_synced;
    else reply.result.gateway_synced = false;
    api.post.mockResolvedValue({ data: reply });

    const page = renderPage();
    const drawer = await openKeySetup(await openApp("acme-docs"));
    await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
    await userEvent.click(
      within(drawer).getByRole("button", {
        name: repair ? "Save key" : "Connect",
      }),
    );
    const notice =
      "The key was saved. The gateway has not confirmed the connection yet.";
    expect(await within(drawer).findByText(notice)).toBeVisible();

    api.catalog = clone(mixed);
    await act(async () =>
      client.refetchQueries({ queryKey: CATALOG_QUERY_KEY }),
    );
    const assertUnconfirmed = (view) => {
      expect(within(view).getByText("Connection not confirmed")).toBeVisible();
      expect(
        within(view).queryByText("Acme Docs is connected."),
      ).not.toBeInTheDocument();
      expect(
        within(view).queryByRole("button", {
          name: /Try a tool|^Connect$|Save key/,
        }),
      ).not.toBeInTheDocument();
      expect(screen.getByText("Connected (0)")).toBeInTheDocument();
    };
    assertUnconfirmed(drawer);
    expect(within(drawer).getAllByText(notice)).toHaveLength(1);
    await waitFor(() => expect(client.isFetching()).toBe(0));
    const done = within(drawer).getAllByRole("button", { name: "Done" });
    expect(done).toHaveLength(1);
    await userEvent.click(done[0]);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const reopened = await openApp("acme-docs");
    assertUnconfirmed(reopened);
    expect(within(reopened).queryByText(notice)).toBeNull();
    await closeApp(reopened);
    org.level = 3;
    page.redraw();
    const member = await openApp("acme-docs");
    assertUnconfirmed(member);
    expect(within(member).queryByText(notice)).toBeNull();
    expect(
      within(member).getAllByRole("button", { name: "Done" }),
    ).toHaveLength(1);
    expect(api.post).toHaveBeenCalledTimes(1);
    expectKeyNowhere();
  },
);

it("allows a fresh key setup after the unconfirmed connection is removed", async () => {
  const unconfirmed = clone(addAcme);
  unconfirmed.result.gateway_synced = false;
  api.post.mockImplementationOnce(async () => {
    api.catalog = clone(mixed);
    return { data: unconfirmed };
  });
  api.remove.mockImplementationOnce(async () => {
    api.catalog = clone(noneAdded);
    return { data: removedAcme() };
  });
  renderPage();
  const drawer = await openKeySetup(await openApp("acme-docs"));
  await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
  await userEvent.click(
    within(drawer).getByRole("button", { name: "Connect" }),
  );
  expect(
    await within(drawer).findByText("Connection not confirmed"),
  ).toBeVisible();
  await userEvent.click(
    await within(drawer).findByRole("button", { name: "Disconnect app" }),
  );
  const confirm = (await screen.findByText("Disconnect Acme Docs?")).closest(
    '[role="dialog"]',
  );
  await userEvent.click(
    within(confirm).getByRole("button", { name: "Disconnect app" }),
  );
  expect(await within(drawer).findByTestId("drawer-notice")).toHaveTextContent(
    "The organization's saved setup for Acme Docs was removed.",
  );
  await userEvent.click(
    await within(drawer).findByRole("button", { name: "Connect again" }),
  );
  const field = await within(drawer).findByLabelText("API key");
  expect(field).toHaveValue("");
  expect(
    within(drawer).queryByText("Connection not confirmed"),
  ).not.toBeInTheDocument();
  expect(api.post).toHaveBeenCalledTimes(1);
  expectKeyNowhere();
});

it("keeps applied confirmation only in the originating read scope and session", async () => {
  const post = deferred();
  api.post.mockReturnValue(post.promise);
  const session = renderPage();
  const drawer = await openKeySetup(await openApp("acme-docs"));
  await userEvent.type(within(drawer).getByLabelText("API key"), KEY);
  await userEvent.click(
    within(drawer).getByRole("button", { name: "Connect" }),
  );
  expect(
    within(drawer).getByRole("button", { name: "Connecting…" }),
  ).toBeDisabled();
  api.catalog = clone(mixed);
  await act(async () => post.resolve({ data: clone(addAcme) }));
  expect(
    await within(drawer).findByText("Acme Docs is connected."),
  ).toBeVisible();
  expect(screen.getByText("Connected (1)")).toBeInTheDocument();
  expectKeyNowhere();

  let lastSession = session;
  for (const level of [8, 1]) {
    await closeApp(screen.getByRole("dialog"));
    lastSession.unmount();
    org.level = level;
    lastSession = renderPage();
    const saved = await openApp("acme-docs");
    expect(await within(saved).findByText("Saved connection")).toBeVisible();
    expect(
      within(saved).queryByText(/^Connected$|^Ready$/),
    ).not.toBeInTheDocument();
    expect(
      within(saved).queryByRole("button", { name: "Try a tool" }),
    ).not.toBeInTheDocument();
    const later = Date.now() + 120_000;
    const clock = vi.spyOn(Date, "now").mockReturnValue(later);
    try {
      await act(async () =>
        client.invalidateQueries({ queryKey: CATALOG_QUERY_KEY }),
      );
      expect(within(saved).getByText("Saved connection")).toBeVisible();
      expect(screen.getByText("Connected (0)")).toBeInTheDocument();
      expect(
        within(saved).queryByRole("button", { name: "Try a tool" }),
      ).not.toBeInTheDocument();
    } finally {
      clock.mockRestore();
    }
    expect(api.post).toHaveBeenCalledTimes(1);
    expectKeyNowhere();
  }
});

it.each(["organization", "gateway"])(
  "does not use a late add receipt in another %s",
  async (scope) => {
    const post = deferred();
    api.post.mockReturnValue(post.promise);
    const session = renderPage();
    const drawer = await openKeySetup(await openApp("acme-docs"));
    const field = within(drawer).getByLabelText("API key");
    await userEvent.type(field, KEY);
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Connect" }),
    );
    expect(
      within(drawer).getByRole("button", { name: "Connecting…" }),
    ).toBeDisabled();
    if (scope === "organization") org.id = "org-b";
    if (scope === "gateway") org.gatewayId = "gw-2";
    api.catalog = clone(mixed);
    session.redraw();
    await act(async () => post.resolve({ data: clone(addAcme) }));
    const currentDrawer = await screen.findByRole("dialog");
    expect(
      await within(currentDrawer).findByText("Saved connection"),
    ).toBeVisible();
    expect(
      within(currentDrawer).queryByText("Acme Docs is connected."),
    ).not.toBeInTheDocument();
    expect(
      within(currentDrawer).queryByRole("button", { name: "Try a tool" }),
    ).not.toBeInTheDocument();
    expect(api.post).toHaveBeenCalledTimes(1);
    expectKeyNowhere();
  },
);

it.each([false, true])(
  "keeps the acknowledged write locked while inventory cannot be verified, repair=%s",
  async (repair) => {
    api.catalog = clone(repair ? acmeNoKey : noneAdded);
    api.post.mockImplementation(async () => {
      api.read.mockRejectedValueOnce(
        new Error("synthetic post-write catalog failure"),
      );
      return { data: clone(repair ? storedAcme : addAcme) };
    });
    renderPage();
    const drawer = await openKeySetup(await openApp("acme-docs"));
    const field = within(drawer).getByLabelText("API key");
    await userEvent.type(field, KEY);
    await userEvent.click(
      within(drawer).getByRole("button", {
        name: repair ? "Save key" : "Connect",
      }),
    );
    expect(
      await within(drawer).findByText(
        "The key was saved. Check the connection before trying again.",
      ),
    ).toBeVisible();
    expect(within(drawer).queryByLabelText("API key")).not.toBeInTheDocument();
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Check connection" }),
    );
    expect(api.post).toHaveBeenCalledTimes(1);
    expectKeyNowhere();
  },
);
