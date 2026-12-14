import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";

import noneAdded from "../__fixtures__/catalog-none-added.json";
import connectedCatalog from "../__fixtures__/catalog-acme-connected.json";
import { slateApp, slateServer } from "../__fixtures__/sign-in";
import { recordAppliedCatalogAdd } from "../hooks/useAppliedCatalogReadiness";
import { MY_CONNECTIONS_QUERY_KEY } from "../hooks/useMyConnections";
import IntegrationsSection from "../IntegrationsSection";

// The list scrolls inside the window, so a short window showed a few rows
// with nothing saying how many apps there are, or how many a search or
// filter matched. A polite live line by the filter bar says it: "6 apps"
// unfiltered, "Showing 1 of 6 apps" while a search or filter is on, and
// "Showing 0 of 6 apps" beside the empty search. Same harness as
// IntegrationsSection.readable-1024.test.jsx.
const { api, org, mcp, grid } = vi.hoisted(() => ({
  api: { catalog: null, get: null },
  org: { level: 8 },
  mcp: { features: null, reason: null },
  grid: { props: null },
}));

// MCP is on for the organization here, so connecting never turns it on
// (IntegrationsSection.mcp-turn-on.test.jsx covers MCP off).
vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: { version: 7, mcp: { enabled: true } },
      isError: false,
      isPending: false,
    }),
  }),
);
vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => api.get(...args),
    post: vi.fn(),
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
vi.mock("src/sections/gateway/context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));
vi.mock("src/sections/gateway/mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: { enabled: true, features: mcp.features, reason: mcp.reason },
    isPending: false,
    isError: false,
  }),
}));
// The table stand-in (ag-grid-mock.jsx), keeping the props the page last
// passed, so a test can read what the stand-in does not draw (tooltips).
vi.mock("ag-grid-react", async () => {
  const { AgGridReact: Mock } = await import("./ag-grid-mock");
  return {
    AgGridReact: function CapturingGrid(props) {
      grid.props = props;
      return <Mock {...props} />;
    },
  };
});
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: org.level,
    currentOrganizationId: "org-count",
  }),
}));

const clone = (value) => JSON.parse(JSON.stringify(value));

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const page = () => (
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>
  );
  const rendered = render(page());
  return { client, refresh: () => rendered.rerender(page()) };
}

async function rowsLoaded() {
  await screen.findAllByTestId(/^row-/);
}

const TOTAL = noneAdded.results.length;
const count = () => screen.getByTestId("integrations-count");
const search = () => screen.getByRole("textbox", { name: "Search apps" });

beforeEach(() => {
  window.history.replaceState({}, "", "/integrations");
  org.level = 8;
  mcp.features = {
    catalog: true,
    credential_vault: true,
    virtual_servers: true,
    upstream_oauth: true,
    client_oauth: true,
    k2_apps: true,
  };
  mcp.reason = null;
  grid.props = null;
  window.localStorage.clear();
  // These checks read the comparison table (the List layout).
  window.localStorage.setItem("gateway-integrations-layout-v1", "list");
  api.catalog = clone(noneAdded);
  api.get = vi.fn(async (url, { params } = {}) => {
    expect(url).toBe("/agentcc/connectors/catalog/");
    expect(params).toEqual({ limit: 200, page: 1 });
    return { data: api.catalog };
  });
});

afterEach(() => vi.unstubAllEnvs());

describe("the app count by the filter bar", () => {
  it("says how many apps the catalogue lists, in a polite live region", async () => {
    renderPage();
    await rowsLoaded();
    expect(grid.props.rowData).toHaveLength(TOTAL);
    expect(count()).toHaveAttribute("aria-live", "polite");
    expect(count()).toHaveAttribute("role", "status");
    expect(count()).toHaveTextContent(`${TOTAL} apps`);
  });

  it.each([1, 2])(
    "uses the same count grammar with %s listed apps",
    async (total) => {
      api.catalog.results = api.catalog.results.slice(0, total);
      renderPage();
      await rowsLoaded();
      const noun = total === 1 ? "app" : "apps";
      expect(count()).toHaveTextContent(new RegExp(`^${total} ${noun}$`));
      await userEvent.type(search(), "wiki");
      expect(count()).toHaveTextContent(
        new RegExp(`^Showing 1 of ${total} ${noun}$`),
      );
    },
  );

  it("reports the unchanged full total when Auth narrows the catalog", async () => {
    api.catalog.results = api.catalog.results.slice(0, 2);
    api.catalog.results[1].providers[0].credential = {
      mode: "none",
      kind: "none",
    };
    renderPage();
    await rowsLoaded();
    expect(count()).toHaveTextContent("2 apps");
    await userEvent.click(screen.getByRole("combobox", { name: "Auth" }));
    await userEvent.click(screen.getByRole("option", { name: "API key" }));
    expect(count()).toHaveTextContent("Showing 1 of 2 apps");
    expect(search()).toHaveValue("");
    expect(screen.getAllByTestId(/^row-/)).toHaveLength(1);
  });

  it("says how many apps a search matches, out of the whole catalogue", async () => {
    renderPage();
    await rowsLoaded();
    await userEvent.type(search(), "wiki");
    await waitFor(() =>
      expect(count()).toHaveTextContent(`Showing 1 of ${TOTAL} apps`),
    );
    expect(screen.getAllByTestId(/^row-/)).toHaveLength(1);
  });

  it("counts a category's apps the same way", async () => {
    renderPage();
    await rowsLoaded();
    await userEvent.click(
      within(screen.getByRole("group", { name: "Category" })).getByRole(
        "button",
        { name: "Productivity" },
      ),
    );
    await waitFor(() =>
      expect(count()).toHaveTextContent(`Showing 2 of ${TOTAL} apps`),
    );
  });

  it("says none matched beside the empty search, and the whole count again once cleared", async () => {
    renderPage();
    await rowsLoaded();
    await userEvent.type(search(), "zz-no-app-has-this-word");
    await screen.findByText("No apps match");
    expect(count()).toHaveTextContent(`Showing 0 of ${TOTAL} apps`);
    await userEvent.click(
      screen.getByText("Clear search", { selector: "button" }),
    );
    await waitFor(() => expect(count()).toHaveTextContent(`${TOTAL} apps`));
    expect(count().textContent).not.toMatch(/Showing/);
  });
});

it.each([undefined, "false"])(
  "shares one method decision for count, membership and chips with readiness cutover %s",
  async (flag) => {
    vi.stubEnv("VITE_CONNECTORS_READINESS_CUTOVER", flag);
    const key = clone(
      connectedCatalog.results.find((app) => app.id === "acme-docs"),
    );
    const noKey = { ...clone(key), id: "no-key", name: "No-key Guide" };
    noKey.providers[0].credential = { kind: "none", mode: "none" };
    noKey.servers[0] = {
      ...noKey.servers[0],
      server_id: "no-key-server",
      credential_mode: "none",
    };
    const slate = slateApp({ servers: [slateServer({ connected: true })] });
    api.catalog.results = [key, noKey, slate];
    const { client, refresh } = renderPage();
    act(() => {
      client.setQueryData(
        [...MY_CONNECTIONS_QUERY_KEY, true, "org-count", undefined],
        [{ server_id: slate.id, status: "active" }],
      );
    });
    await rowsLoaded();
    const scope = () => within(screen.getByRole("group", { name: "Show" }));
    const viewButton = (total) =>
      scope().getByRole("button", { name: `Connected (${total})` });
    const chip = (app) =>
      within(screen.getByTestId(`row-${app.id}`)).queryByText("Connected", {
        exact: true,
      });
    const assertDecision = async (total) => {
      expect(chip(key) !== null).toBe(total > 0);
      expect(chip(noKey) !== null).toBe(total > 0);
      expect(chip(slate)).toBeNull();
      await userEvent.click(viewButton(total));
      expect(screen.queryAllByTestId(/^row-/)).toHaveLength(total);
      expect(screen.queryByTestId(`row-${slate.id}`)).toBeNull();
      await userEvent.click(scope().getByRole("button", { name: "All" }));
    };
    const apply = (app, providerId) =>
      recordAppliedCatalogAdd(
        client,
        { orgId: "org-count", gatewayId: "gw-1", appId: app.id, providerId },
        {
          gateway_synced: true,
          mcp_enabled: true,
          version: 7,
          app: app.id,
          provider: providerId,
          server_id: app.servers[0].server_id,
          catalog_ref: app.servers[0].catalog_ref,
          credential: app.providers[0].credential,
        },
      );
    await assertDecision(0);
    act(() => [key, noKey].forEach((app) => apply(app, "wrong-provider")));
    await assertDecision(0);
    act(() =>
      [key, noKey].forEach((app) => apply(app, app.servers[0].provider)),
    );
    const confirmedTotal = flag === "false" ? 0 : 2;
    await waitFor(() => expect(viewButton(confirmedTotal)).toBeVisible());
    await assertDecision(confirmedTotal);
    mcp.reason = "gateway_unreachable";
    refresh();
    await assertDecision(0);
  },
);
