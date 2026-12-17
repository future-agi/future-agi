import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";
import { NOT_IN_RELEASE } from "src/components/NotInRelease/notInRelease";

import noneAdded from "../__fixtures__/catalog-none-added.json";
import mixed from "../__fixtures__/catalog-acme-connected.json";
import { APP_LOGOS } from "../app-logos.generated";
import IntegrationsSection from "../IntegrationsSection";

// The Integrations grid: each app's logo, a Connect action on every app an
// Owner or Admin can add (No connection shown for everyone else), connected apps first,
// the columns App, Category, Auth, Tier and Status (an app's tools show in
// its drawer, not in a column), a Tier badge that says what it means, an Auth
// filter that names itself, an access-control block only where there is something
// to control, and a no-match state that points to Custom MCP. Same harness
// as IntegrationsSection.browse.test.jsx.
const { api, org, mcp, grid } = vi.hoisted(() => ({
  api: { catalog: null, get: null },
  org: { level: 8 },
  mcp: { features: null },
  grid: { props: null },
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
    data: { enabled: true, features: mcp.features },
    isPending: false,
    isError: false,
  }),
}));
// The table stand-in (ag-grid-mock.jsx), keeping the props the page last
// passed, so a test can read what the stand-in does not draw (the sort).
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
  useOrganization: () => ({ orgLevel: org.level }),
}));

const clone = (value) => JSON.parse(JSON.stringify(value));
const V1_KEY = "gateway-grid:gateway-integrations-grid";
const V2_KEY = "gateway-grid:gateway-integrations-grid-v2";

function renderPage() {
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
}

const rowIds = () =>
  screen
    .queryAllByTestId(/^row-/)
    .map((row) => row.getAttribute("data-testid").replace("row-", ""));

async function rowsLoaded() {
  await screen.findAllByTestId(/^row-/);
}

const row = (id) => screen.getByTestId(`row-${id}`);
const headers = () =>
  screen.getAllByRole("columnheader").map((th) => th.textContent);
const rowConnect = (element) =>
  within(element).queryByRole("button", { name: /^Connect\b/ });
const toolsCell = (id) => row(id).querySelector('[data-col="tools"]');
const ALL_HEADERS = ["App", "Category", "Auth", "Tier", "Status", "Actions"];
const NOT_REVIEWED =
  "Future AGI has not reviewed how this app works with agents. This label does not stop you from connecting. Check what its tools can do before you connect.";

const heldApp = (name) => ({
  ...clone(noneAdded.results[0]),
  id: `microsoft-${name.toLowerCase()}`,
  name: `Microsoft ${name}`,
  group: "microsoft",
  status: "coming_soon",
  default_provider: null,
  providers: [],
  servers: [],
  connected: false,
});

const withoutTools = (catalog) => {
  for (const app of catalog.results) {
    for (const provider of app.providers) provider.tools = [];
  }
  return catalog;
};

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

describe("logos", () => {
  it("shows an app's bundled logo in its row and its drawer", async () => {
    const app = api.catalog.results[0];
    app.id = "airtable";
    app.name = "Airtable";
    renderPage();
    await rowsLoaded();
    const logo = row("airtable").querySelector('[data-col="app"] img');
    expect(logo.getAttribute("src")).toBe(APP_LOGOS.airtable.light);
    expect(within(row("airtable")).queryByText("AI")).toBeNull();
    await userEvent.click(row("airtable"));
    const drawer = await screen.findByRole("dialog");
    const heading = within(drawer).getByRole("heading", {
      level: 2,
      name: "Airtable",
    });
    expect(heading.querySelector("img").getAttribute("src")).toBe(
      APP_LOGOS.airtable.light,
    );
  });

  it("keeps initials for an app with no bundled logo", async () => {
    renderPage();
    await rowsLoaded();
    expect(row("acme-docs").querySelector("img")).toBeNull();
    expect(within(row("acme-docs")).getByText("AD")).toBeTruthy();
  });
});

describe("Connect on the row", () => {
  it("gives an Owner or Admin a Connect button on every app not added yet", async () => {
    renderPage();
    await rowsLoaded();
    for (const app of noneAdded.results) {
      const button = within(row(app.id)).getByRole("button", {
        name: `Connect ${app.name}`,
      });
      expect(button.textContent).toBe("Connect");
    }
  });

  it("opens the app's drawer once from its Connect button", async () => {
    renderPage();
    await rowsLoaded();
    await userEvent.click(
      within(row("acme-docs")).getByRole("button", {
        name: "Connect Acme Docs",
      }),
    );
    const drawer = await screen.findByRole("dialog");
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
    expect(
      within(drawer).getByRole("heading", { level: 2, name: "Acme Docs" }),
    ).toBeTruthy();
    expect(
      within(drawer).getByRole("button", { name: "Continue with API key" }),
    ).toBeTruthy();
  });

  it("shows saved setup and key repair, with no Connect, on added apps", async () => {
    api.catalog = clone(mixed);
    renderPage();
    await rowsLoaded();
    expect(within(row("acme-docs")).getByText("Saved connection")).toBeTruthy();
    expect(rowConnect(row("acme-docs"))).toBeNull();
    expect(within(row("iris-code")).getByText("Needs key")).toBeTruthy();
    expect(rowConnect(row("iris-code"))).toBeNull();
    expect(
      within(row("bolt-crm")).getByRole("button", { name: "Connect Bolt CRM" }),
    ).toBeTruthy();
  });

  it("never offers Connect on a not-available app", async () => {
    api.catalog.results.push(heldApp("Excel"));
    renderPage();
    await rowsLoaded();
    const held = row("microsoft-excel");
    // A held app reads the full release hold as a status, not an action.
    expect(
      within(held.querySelector('[data-col="status"]')).getByText(
        NOT_IN_RELEASE,
      ),
    ).toBeTruthy();
    expect(within(held).queryByText("Coming soon")).toBeNull();
    expect(
      within(held).queryByRole("button", { name: /^Connect\b/ }),
    ).toBeNull();
  });

  it("gives a Member no Connect button; a row click still opens the app", async () => {
    org.level = 3;
    renderPage();
    await rowsLoaded();
    for (const id of rowIds()) expect(rowConnect(row(id))).toBeNull();
    await userEvent.click(row("acme-docs"));
    const drawer = await screen.findByRole("dialog");
    expect(
      within(drawer).getByRole("heading", { level: 2, name: "Acme Docs" }),
    ).toBeTruthy();
  });

  it("gives no Connect button where this deployment cannot connect apps", async () => {
    mcp.features = { ...mcp.features, virtual_servers: false };
    renderPage();
    await rowsLoaded();
    for (const id of rowIds()) expect(rowConnect(row(id))).toBeNull();
  });

  it("gives the row a real Connect button: a small outlined one, a contained setup action in the drawer", async () => {
    renderPage();
    await rowsLoaded();
    const button = within(row("acme-docs")).getByRole("button", {
      name: "Connect Acme Docs",
    });
    expect(button.textContent).toBe("Connect");
    expect(button.classList.contains("MuiButton-outlined")).toBe(true);
    expect(button.classList.contains("MuiButton-sizeSmall")).toBe(true);
    expect(button.classList.contains("MuiButton-text")).toBe(false);
    expect(button.classList.contains("MuiButton-contained")).toBe(false);
    await userEvent.click(button);
    const drawer = await screen.findByRole("dialog");
    const primary = within(drawer).getByRole("button", {
      name: "Continue with API key",
    });
    expect(primary.classList.contains("MuiButton-contained")).toBe(true);
  });

  it("tells a Member an app is No connection shown, with no Connect", async () => {
    org.level = 3;
    renderPage();
    await rowsLoaded();
    for (const app of noneAdded.results) {
      const status = row(app.id).querySelector('[data-col="status"]');
      expect(within(status).getByText("No connection shown")).toBeTruthy();
      expect(rowConnect(row(app.id))).toBeNull();
    }
  });

  it("tells everyone an app is No connection shown where this deployment cannot connect apps", async () => {
    mcp.features = { ...mcp.features, virtual_servers: false };
    renderPage();
    await rowsLoaded();
    for (const app of noneAdded.results) {
      const status = row(app.id).querySelector('[data-col="status"]');
      expect(within(status).getByText("No connection shown")).toBeTruthy();
      expect(rowConnect(row(app.id))).toBeNull();
    }
  });

  it("says No connection shown only on apps with no reported relationship", async () => {
    org.level = 3;
    api.catalog = clone(mixed);
    api.catalog.results.unshift(heldApp("Teams"));
    renderPage();
    await rowsLoaded();
    expect(within(row("acme-docs")).getByText("Saved connection")).toBeTruthy();
    expect(
      within(row("acme-docs")).queryByText("No connection shown"),
    ).toBeNull();
    expect(within(row("iris-code")).getByText("Needs key")).toBeTruthy();
    expect(
      within(row("iris-code")).queryByText("No connection shown"),
    ).toBeNull();
    const held = row("microsoft-teams");
    expect(
      within(held.querySelector('[data-col="status"]')).getByText(
        NOT_IN_RELEASE,
      ),
    ).toBeTruthy();
    expect(within(held).queryByText("Coming soon")).toBeNull();
    expect(within(held).queryByText("No connection shown")).toBeNull();
    expect(
      within(row("bolt-crm")).getByText("No connection shown"),
    ).toBeTruthy();
    // Still the available status underneath: it sorts as Connect did.
    const status = grid.props.columnDefs.find((c) => c.colId === "status");
    const bolt = grid.props.rowData.find((data) => data.id === "bolt-crm");
    expect(status.valueGetter({ data: bolt })).toBe("available");
  });

  it("keeps the outlined Connect action distinct from the chip for an Admin", async () => {
    renderPage();
    await rowsLoaded();
    for (const app of noneAdded.results) {
      const card = within(row(app.id));
      expect(card.getByText("No connection shown")).toBeVisible();
      expect(
        card.getByRole("button", { name: `Connect ${app.name}` }),
      ).toBeVisible();
    }
  });

  it("uses name order without a synthetic default sort or Status sort indicator", async () => {
    api.catalog = clone(mixed);
    api.catalog.results.unshift(heldApp("Teams"));
    renderPage();
    await rowsLoaded();
    expect(grid.props.columnDefs.every((column) => !column.initialSort)).toBe(
      true,
    );
    expect(
      screen.getByRole("columnheader", { name: "Status" }),
    ).not.toHaveAttribute("aria-sort");
    expect(rowIds()).toEqual(
      [...api.catalog.results]
        .sort((a, b) => a.name.localeCompare(b.name))
        .map(({ id }) => id),
    );
  });
});

describe("columns", () => {
  it("keeps the Tier column, Not reviewed included, with no badge by the name", async () => {
    api.catalog.results.find(
      (app) => app.id === "iris-code",
    ).providers[0].tier = "optimized";
    renderPage();
    await rowsLoaded();
    expect(headers()).toContain("Tier");
    const tier = (id) => row(id).querySelector('[data-col="tier"]');
    expect(within(tier("acme-docs")).getByText("Not reviewed")).toBeTruthy();
    expect(within(tier("cobalt-search")).getByText("Verified")).toBeTruthy();
    expect(within(tier("iris-code")).getByText("Optimized")).toBeTruthy();
    // The Tier column says it once: no second badge in the App cell.
    for (const id of rowIds()) {
      expect(
        row(id).querySelector('[data-col="app"] .MuiChip-root'),
      ).toBeNull();
    }
  });

  it("says what Not reviewed means on the Tier badge of every row", async () => {
    renderPage();
    await rowsLoaded();
    const badge = within(
      row("acme-docs").querySelector('[data-col="tier"]'),
    ).getByText("Not reviewed");
    const chip = badge.closest(".MuiChip-root");
    expect(chip).toHaveAccessibleDescription(NOT_REVIEWED);
    await userEvent.hover(chip);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(NOT_REVIEWED);
  });

  it("opens the review explanation from the keyboard in the Tier column", async () => {
    renderPage();
    await rowsLoaded();
    const cell = row("acme-docs").querySelector('[data-col="tier"]');
    const chip = within(cell)
      .getByText("Not reviewed")
      .closest(".MuiChip-root");
    const tier = grid.props.columnDefs.find(
      (column) => column.colId === "tier",
    );
    // AG Grid focuses the cell, not the contents of a custom renderer.
    cell.setAttribute("role", "gridcell");
    cell.tabIndex = -1;
    cell.focus();
    const handled = [];
    cell.addEventListener("keydown", (event) => {
      const suppressed = tier.suppressKeyboardEvent?.({ event }) ?? false;
      handled.push({ suppressed, prevented: event.defaultPrevented });
    });
    await userEvent.tab();
    expect(handled).toEqual([{ suppressed: true, prevented: true }]);
    expect(chip).toHaveFocus();
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      "This label does not stop you from connecting.",
    );
    expect(chip).toHaveAccessibleDescription(tooltip.textContent);
    // Let AG Grid handle Tab after the chip rather than trapping focus here.
    await userEvent.tab();
    expect(handled.at(-1)).toEqual({ suppressed: false, prevented: false });
    expect(chip).not.toHaveFocus();
  });

  it("has no Tools allowed column when no app reports tools", async () => {
    api.catalog = withoutTools(clone(noneAdded));
    renderPage();
    await rowsLoaded();
    expect(headers()).toEqual(ALL_HEADERS);
    for (const id of rowIds()) expect(toolsCell(id)).toBeNull();
  });

  it("has no Tools allowed column when an app reports tools: its drawer lists them", async () => {
    api.catalog = withoutTools(clone(noneAdded));
    api.catalog.results.find(
      (app) => app.id === "iris-code",
    ).providers[0].tools = [
      { name: "read_repo", gateway_posture: "allow" },
      { name: "list_issues", gateway_posture: "allow" },
      {
        name: "delete_repo",
        gateway_posture: "deny",
        reason: "destructive_tool",
      },
    ];
    renderPage();
    await rowsLoaded();
    expect(headers()).toEqual(ALL_HEADERS);
    expect(toolsCell("iris-code")).toBeNull();
    expect(toolsCell("acme-docs")).toBeNull();
    await userEvent.click(row("iris-code"));
    const drawer = await screen.findByRole("dialog");
    expect(
      within(drawer).getByText(
        "Catalog policy: 2 allowed without approval, 1 blocked",
      ),
    ).toBeTruthy();
    expect(within(drawer).getByText("read_repo")).toBeTruthy();
  });

  it("carries a layout saved before this change over, Tier included, with no saved sort", async () => {
    // As AG Grid saves it: every column carries sort and sortIndex.
    window.localStorage.setItem(
      V1_KEY,
      JSON.stringify([
        { colId: "app", width: 320, sort: null, sortIndex: null },
        { colId: "tier", hide: false, sort: null, sortIndex: null },
        { colId: "tools", hide: false, sort: null, sortIndex: null },
        { colId: "category", hide: true, sort: "asc", sortIndex: 1 },
        { colId: "status", sort: "desc", sortIndex: 0 },
      ]),
    );
    renderPage();
    await rowsLoaded();
    expect(window.localStorage.getItem(V1_KEY)).toBeNull();
    const carried = JSON.parse(window.localStorage.getItem(V2_KEY));
    expect(carried).toEqual([
      { colId: "app", width: 320 },
      { colId: "tier", hide: false },
      { colId: "tools", hide: false },
      { colId: "category", hide: true },
      { colId: "status" },
    ]);
    for (const column of carried) {
      expect(column).not.toHaveProperty("sort");
      expect(column).not.toHaveProperty("sortIndex");
    }
    // Layout migration does not turn a saved sort into a default sort.
    const status = grid.props.columnDefs.find((c) => c.colId === "status");
    expect(status.initialSort).toBeUndefined();
  });

  it("keeps the same columns while a search narrows a catalog where no app reports tools", async () => {
    api.catalog = withoutTools(clone(noneAdded));
    renderPage();
    await rowsLoaded();
    await userEvent.type(
      screen.getByRole("textbox", { name: "Search apps" }),
      "wiki",
    );
    expect(rowIds()).toEqual(["acme-docs"]);
    expect(headers()).toEqual(ALL_HEADERS);
  });
});

describe("Auth filter", () => {
  it("names itself in the field, filters, and clears with the other filters", async () => {
    renderPage();
    await rowsLoaded();
    expect(screen.queryByText("Auth", { selector: "label" })).toBeNull();
    const auth = screen.getByRole("combobox", { name: "Auth" });
    expect(auth).toHaveTextContent("Auth: Any");
    await userEvent.click(auth);
    await userEvent.click(
      await screen.findByRole("option", { name: "API key" }),
    );
    expect(
      await screen.findByRole("combobox", { name: "Auth" }),
    ).toHaveTextContent("Auth: API key");
    expect(rowIds()).toEqual([
      "acme-docs",
      "bolt-crm",
      "echo-chat",
      "fern-files",
      "iris-code",
    ]);
    await userEvent.type(
      screen.getByRole("textbox", { name: "Search apps" }),
      "no-such-app",
    );
    expect(screen.getByText("No apps match")).toBeTruthy();
    await userEvent.click(
      screen.getByRole("button", { name: "Clear search and filters" }),
    );
    expect(screen.getByRole("combobox", { name: "Auth" })).toHaveTextContent(
      "Auth: Any",
    );
    expect(rowIds()).toHaveLength(noneAdded.results.length);
  });
});

describe("access control in the drawer", () => {
  it("is left out for a not-available app with nothing added", async () => {
    api.catalog.results = [heldApp("Excel")];
    api.catalog.count = 1;
    renderPage();
    await userEvent.click(await screen.findByTestId("row-microsoft-excel"));
    const drawer = await screen.findByRole("dialog");
    expect(
      within(drawer).queryByRole("heading", { name: "Access control" }),
    ).toBeNull();
    expect(
      within(drawer).queryByText(
        "What this app's tools may do (from the catalog)",
      ),
    ).toBeNull();
  });

  it("stays for a not-available app the organization already added", async () => {
    const app = heldApp("Excel");
    app.providers = clone(noneAdded.results[0].providers);
    app.servers = [
      {
        server_id: "existing-excel",
        catalog_ref: "microsoft-excel/futureagi-rest@1.0.0",
        provider: "futureagi-rest",
        credential_mode: "per_user",
        start_url: "/agentcc/mcp/connect/existing-excel/start/",
        enabled: true,
        connected: false,
        virtual_server: null,
      },
    ];
    api.catalog.results = [app];
    api.catalog.count = 1;
    renderPage();
    await userEvent.click(await screen.findByTestId("row-microsoft-excel"));
    const drawer = await screen.findByRole("dialog");
    expect(
      within(drawer).getByRole("heading", { name: "Access control" }),
    ).toBeTruthy();
    expect(
      within(drawer).getByRole("button", {
        name: /Disconnect (app|for everyone)/,
      }),
    ).toBeTruthy();
  });

  it("stays for an app that can be connected", async () => {
    renderPage();
    await rowsLoaded();
    await userEvent.click(row("acme-docs"));
    const drawer = await screen.findByRole("dialog");
    expect(
      within(drawer).getByRole("heading", { name: "Access control" }),
    ).toBeTruthy();
    expect(
      within(drawer).getByText("Tools listed in the catalog"),
    ).toBeTruthy();
  });

  it("keeps Not reviewed a quiet chip in the drawer: its meaning shows on hover, not as a line", async () => {
    renderPage();
    await rowsLoaded();
    await userEvent.click(row("acme-docs"));
    const drawer = await screen.findByRole("dialog");
    const badge = within(drawer).getByText("Not reviewed");
    expect(badge).toBeVisible();
    expect(within(drawer).queryByText(NOT_REVIEWED)).toBeNull();
    await userEvent.hover(badge);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(NOT_REVIEWED);
  });

  it("explains on drawer badge focus that review is not a requirement to connect", async () => {
    renderPage();
    await rowsLoaded();
    await userEvent.click(row("acme-docs"));
    const drawer = await screen.findByRole("dialog");
    const chip = within(drawer)
      .getByText("Not reviewed")
      .closest('[tabindex="0"]');
    within(drawer).getByRole("button", { name: "Close" }).focus();
    await userEvent.tab();
    expect(chip).toHaveFocus();
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      "This label does not stop you from connecting.",
    );
    expect(chip).toHaveAccessibleDescription(tooltip.textContent);
  });

  it("does not explain a tier that was reviewed", async () => {
    renderPage();
    await rowsLoaded();
    await userEvent.click(row("cobalt-search"));
    const drawer = await screen.findByRole("dialog");
    expect(within(drawer).getByText("Verified")).toBeVisible();
    expect(within(drawer).queryByText(NOT_REVIEWED)).toBeNull();
  });
});

describe("no match", () => {
  it("offers clearing filters, requesting the app, or adding a custom MCP server", async () => {
    renderPage();
    await rowsLoaded();
    await userEvent.type(
      screen.getByRole("textbox", { name: "Search apps" }),
      "slack",
    );
    expect(screen.getByText("No apps match")).toBeTruthy();
    expect(
      screen.getByText("Try another search or change a filter."),
    ).toBeTruthy();
    expect(
      screen.getByText("Clear search", { selector: "button" }),
    ).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Request this app" })
        .getAttribute("href"),
    ).toMatch(/^mailto:support@futureagi\.com/);
    expect(
      screen.getByRole("link", { name: "Add a custom MCP server" }),
    ).toBeTruthy();
  });
});
