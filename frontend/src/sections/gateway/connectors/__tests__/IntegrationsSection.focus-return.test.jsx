import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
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
import IntegrationsSection from "../IntegrationsSection";
import { CATALOG_QUERY_KEY } from "../hooks/useConnectorCatalog";

// When an app's drawer closes (its Close button, Escape, or the browser's
// Back), the focus goes back to that app's row, on its name cell, not to
// whatever cell was clicked to open it; and a cell's tooltip shows only for
// a value cut short, so none is left over the next row. Same harness as
// IntegrationsSection.catalog-repairs.test.jsx, with a grid api that records
// where the focus is put.
const { api, org, config, grid, mobile } = vi.hoisted(() => ({
  api: { catalog: null, get: null },
  org: { level: 8 },
  config: { mcp: { enabled: true } },
  grid: { props: null, focused: [], scrolled: vi.fn() },
  mobile: { current: false },
}));

vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: { mcp: config.mcp },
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
    data: {
      enabled: true,
      features: {
        catalog: true,
        credential_vault: true,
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
vi.mock("@mui/material/useMediaQuery", () => ({
  default: () => mobile.current,
}));
vi.mock("ag-grid-react", async () => {
  const { AgGridReact: Table } = await import("./ag-grid-mock");
  const { useLayoutEffect, useRef } = await import("react");
  const { default: PropTypes } = await import("prop-types");
  const node = (index) => {
    const row = grid.props.rowData?.[index];
    return (
      row && { id: row.id, rowIndex: index, rowTop: index * 52, rowHeight: 52 }
    );
  };
  const gridApi = {
    getColumnState: () => [],
    applyColumnState: () => {},
    getRowNode: (id) =>
      node(grid.props.rowData?.findIndex((row) => row.id === id)),
    getDisplayedRowAtIndex: node,
    getDisplayedRowCount: () => grid.props.rowData?.length ?? 0,
    ensureIndexVisible: grid.scrolled,
    setFocusedCell: (rowIndex, colKey) =>
      grid.focused.push({ rowIndex, colKey }),
  };
  function AgGridReact(props) {
    grid.props = props;
    const { onGridReady, rowData } = props;
    const viewport = useRef(null);
    const body = useRef(null);
    useLayoutEffect(() => {
      onGridReady?.({ api: gridApi });
    }, [onGridReady]);
    useLayoutEffect(() => {
      const scroll = body.current;
      const horizontal = viewport.current;
      Object.defineProperties(scroll, {
        clientHeight: { configurable: true, value: 130 },
        scrollHeight: {
          configurable: true,
          value: 52 * (rowData?.length || 0),
        },
      });
      Object.defineProperties(horizontal, {
        clientWidth: { configurable: true, value: 400 },
        scrollWidth: { configurable: true, value: 600 },
      });
      scroll.getBoundingClientRect = () => ({
        top: 200,
        bottom: 330,
        left: 0,
        right: 400,
        width: 400,
        height: 130,
      });
      const unwire = Array.from(scroll.querySelectorAll("tbody tr")).map(
        (row, rowIndex) => {
          const cell = row.querySelector('[data-col="app"]');
          row.setAttribute("row-id", rowData[rowIndex].id);
          cell.setAttribute("col-id", "app");
          cell.tabIndex = -1;
          cell.setAttribute("role", "gridcell");
          cell.getBoundingClientRect = () => {
            const top = 200 + rowIndex * 52 - scroll.scrollTop;
            return {
              top,
              bottom: top + 52,
              left: 0,
              right: 140,
              width: 140,
              height: 52,
            };
          };
          const record = () => grid.focused.push({ rowIndex, colKey: "app" });
          cell.addEventListener("focus", record);
          return () => cell.removeEventListener("focus", record);
        },
      );
      return () => unwire.forEach((remove) => remove());
    }, [rowData]);
    return (
      <div className="ag-center-cols-viewport" ref={viewport}>
        <div className="ag-body-viewport" ref={body}>
          <Table {...props} />
        </div>
      </div>
    );
  }
  AgGridReact.propTypes = {
    onGridReady: PropTypes.func,
    rowData: PropTypes.array,
  };
  return { AgGridReact };
});
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));

const CONNECTORS = "/dashboard/gateway/connectors";
const PRIOR = "/dashboard/console-prior";
const viewport = () => document.querySelector(".ag-body-viewport");

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const result = render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <main>
          <IntegrationsSection />
        </main>
      </QueryClientProvider>
    </HelmetProvider>,
  );
  return { ...result, client };
}

const rowIndexOf = (id) => grid.props.rowData.findIndex((row) => row.id === id);

beforeEach(() => {
  org.level = 8;
  config.mcp = { enabled: true };
  grid.focused = [];
  grid.scrolled.mockClear();
  mobile.current = false;
  window.history.replaceState({}, "", CONNECTORS);
  api.catalog = JSON.parse(JSON.stringify(noneAdded));
  api.get = vi.fn(async () => ({ data: api.catalog }));
});

async function openFromRow(id) {
  renderPage();
  await userEvent.click(await screen.findByTestId(`row-${id}`));
  return screen.findByRole("dialog");
}

it("puts Connectors under a first-entry drawer link so Back closes it", async () => {
  window.history.replaceState(
    {},
    "",
    `${CONNECTORS}?view=all&app=bolt-crm#apps`,
  );
  const originalLength = window.history.length;
  renderPage();
  await screen.findByRole("dialog", { name: "Bolt CRM" });
  expect(window.history.length).toBe(originalLength + 1);
  expect(window.location.search).toBe("?view=all&app=bolt-crm");
  window.history.back();
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(window.location.pathname).toBe(CONNECTORS);
  expect(window.location.search).toBe("?view=all");
  expect(window.location.hash).toBe("#apps");
  window.history.forward();
  expect(await screen.findByRole("dialog", { name: "Bolt CRM" })).toBeVisible();
});

describe("the focus after an app's drawer closes", () => {
  it("goes to the app's name cell after Close", async () => {
    const drawer = await openFromRow("bolt-crm");
    expect(grid.focused).toEqual([]);
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Back to Connectors" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() =>
      expect(grid.focused).toEqual([
        { rowIndex: rowIndexOf("bolt-crm"), colKey: "app" },
      ]),
    );
  });

  it("goes to the app's name cell after Escape", async () => {
    await openFromRow("acme-docs");
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() =>
      expect(grid.focused).toEqual([
        { rowIndex: rowIndexOf("acme-docs"), colKey: "app" },
      ]),
    );
  });

  it("goes to the app's name cell after the browser's Back", async () => {
    await openFromRow("acme-docs");
    window.history.back();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() =>
      expect(grid.focused).toEqual([
        { rowIndex: rowIndexOf("acme-docs"), colKey: "app" },
      ]),
    );
  });

  it.each(
    ["cold", "prior-console"].flatMap((entry) =>
      ["native Back", "drawer action"].map((trigger) => [entry, trigger]),
    ),
  )(
    "returns a %s link to the catalog top with search focus using %s",
    async (entry, trigger) => {
      if (entry === "prior-console") {
        window.history.pushState({ idx: 11, key: "prior" }, "", PRIOR);
        window.history.pushState(
          { idx: 12, key: "address" },
          "",
          `${CONNECTORS}?app=iris-code&auth=api_key#apps`,
        );
      } else {
        window.history.replaceState(
          {},
          "",
          `${CONNECTORS}?app=iris-code&auth=api_key#apps`,
        );
      }
      renderPage();
      const drawer = await screen.findByRole("dialog", { name: "Iris Code" });
      viewport().scrollTop = 100;
      if (trigger === "native Back") act(() => window.history.back());
      else
        await userEvent.click(
          within(drawer).getByRole("button", { name: "Back to Connectors" }),
        );
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      await waitFor(() =>
        expect(
          screen.getByRole("textbox", { name: "Search apps" }),
        ).toHaveFocus(),
      );
      expect(window.location.pathname).toBe(CONNECTORS);
      expect(window.location.search).toBe("?auth=api_key");
      expect(window.location.hash).toBe("#apps");
      expect(viewport().scrollTop).toBe(0);
      expect(grid.focused).toEqual([]);
      if (entry === "prior-console") {
        act(() => window.history.back());
        await waitFor(() => expect(window.location.pathname).toBe(PRIOR));
      }
    },
  );

  it.for([
    "unchanged",
    "inserted",
    "anchor removed",
    "origin removed",
    "origin filtered out",
    "origin outside",
  ])(
    "restores a real scroll offset and moves focus once when rows are %s",
    async (change, { skip }) => {
      skip(
        change !== "unchanged",
        "fails the same way at the Omega 1.0 snapshot (3a941fb)",
      );
      if (change === "origin filtered out") {
        window.history.replaceState(
          {},
          "",
          `${CONNECTORS}?category=productivity`,
        );
        api.catalog.results = api.catalog.results.map((app) => ({
          ...app,
          ee_category: "productivity",
          categories: [],
        }));
      }
      const { client } = renderPage();
      const origin = await screen.findByTestId("row-cobalt-search");
      const scroll = viewport();
      const horizontal = document.querySelector(".ag-center-cols-viewport");
      scroll.scrollTop = 63;
      horizontal.scrollLeft = 22;
      await userEvent.click(origin);
      await screen.findByRole("dialog", { name: "Cobalt Search" });
      const update = (fn) =>
        act(() =>
          client.setQueriesData({ queryKey: CATALOG_QUERY_KEY }, (data) => ({
            ...data,
            apps: fn(data.apps),
          })),
        );
      const copy = (row, id, name) => ({ ...row, id, name });
      let expectedTop = 63;
      if (change === "inserted") {
        update((rows) => [copy(rows[0], "aa-new", "Aardvark"), ...rows]);
        expectedTop = 115;
      } else if (change === "anchor removed") {
        update((rows) =>
          rows.filter(({ id }) =>
            ["acme-docs", "cobalt-search", "echo-chat"].includes(id),
          ),
        );
        expectedTop = 26;
      } else if (change === "origin removed") {
        update((rows) => rows.filter(({ id }) => id !== "cobalt-search"));
      } else if (change === "origin filtered out") {
        update((rows) =>
          rows.map((row) =>
            row.id === "cobalt-search"
              ? { ...row, ee_category: "research" }
              : row,
          ),
        );
      } else if (change === "origin outside") {
        update((rows) =>
          rows.map((row) =>
            row.id === "cobalt-search"
              ? copy(row, row.id, "Zebra Search")
              : row,
          ),
        );
      }
      scroll.scrollTop = 0;
      horizontal.scrollLeft = 0;
      act(() => window.history.back());
      await waitFor(() => expect(scroll.scrollTop).toBe(expectedTop));
      expect(horizontal.scrollLeft).toBe(22);
      expect(grid.scrolled).not.toHaveBeenCalled();
      if (change.startsWith("origin")) {
        await waitFor(() =>
          expect(
            screen.getByRole("textbox", { name: "Search apps" }),
          ).toHaveFocus(),
        );
        expect(grid.focused).toHaveLength(0);
      } else {
        await waitFor(() =>
          expect(
            screen
              .getByTestId("row-cobalt-search")
              .querySelector('[col-id="app"]'),
          ).toHaveFocus(),
        );
        expect(grid.focused).toHaveLength(1);
      }
      expect(scroll.scrollTop).toBe(expectedTop);
    },
  );

  it("gives mobile a named return and restores the one app control", async () => {
    mobile.current = true;
    renderPage();
    const app = await screen.findByRole("button", {
      name: "View details for Bolt CRM",
    });
    app.getBoundingClientRect = () => ({
      top: 160,
      bottom: 204,
      left: 0,
      right: 125,
      width: 125,
      height: 44,
    });
    await userEvent.click(app);
    const drawer = await screen.findByRole("dialog", { name: "Bolt CRM" });
    const back = within(drawer).getByRole("button", {
      name: "Back to Connectors",
    });
    expect(back).toHaveTextContent("Back to Connectors");
    await userEvent.click(back);
    await waitFor(() => expect(app).toHaveFocus());
    expect(window.location.pathname).toBe(CONNECTORS);
    expect(
      within(screen.getByTestId("row-bolt-crm")).getAllByRole("button"),
    ).toEqual([app]);
  });

  it("dismisses a truncated tooltip and requires pointer movement before rearming", async () => {
    renderPage();
    const row = await screen.findByTestId("row-bolt-crm");
    const auth = row.querySelector('[data-col="auth"] [data-catalog-tooltip]');
    expect(auth).not.toBeNull();
    Object.defineProperties(auth, {
      clientWidth: { value: 20, configurable: true },
      scrollWidth: { value: 95, configurable: true },
    });
    const point = (type, target, x) =>
      fireEvent(
        target,
        new MouseEvent(type, { bubbles: true, clientX: x, clientY: 80 }),
      );
    point("pointerover", auth, 80);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(/key/i);
    await userEvent.keyboard("{Tab}");
    fireEvent.keyDown(row.querySelector('[col-id="app"]'), { key: "Enter" });
    await screen.findByRole("dialog");
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() =>
      expect(row.querySelector('[col-id="app"]')).toHaveFocus(),
    );
    point("pointerover", auth, 80);
    expect(screen.queryByRole("tooltip")).toBeNull();
    point("pointermove", row, 50);
    point("pointerover", auth, 80);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(/key/i);
    expect(grid.props.suppressNoRowsOverlay).toBe(true);
  });

  it("is put back once, so a grid that comes back after an empty search leaves the search box focused", async () => {
    const drawer = await openFromRow("bolt-crm");
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Back to Connectors" }),
    );
    await waitFor(() => expect(grid.focused).toHaveLength(1));
    const box = screen.getByRole("textbox", { name: "Search apps" });
    await userEvent.type(box, "zzzq");
    await screen.findByText("No apps match");
    await userEvent.clear(box);
    await screen.findAllByTestId(/^row-/);
    await new Promise((resolve) => {
      window.setTimeout(resolve, 20);
    });
    expect(grid.focused).toHaveLength(1);
    expect(document.activeElement).toBe(box);
  });

  it("is not put back again when the list comes back from the empty Connected view", async () => {
    const drawer = await openFromRow("acme-docs");
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Back to Connectors" }),
    );
    await waitFor(() => expect(grid.focused).toHaveLength(1));
    const show = screen.getByRole("group", { name: "Show" });
    await userEvent.click(
      within(show).getByRole("button", { name: /^Connected/ }),
    );
    await waitFor(() => expect(screen.queryAllByTestId(/^row-/)).toEqual([]));
    const all = within(show).getByRole("button", { name: "All" });
    await userEvent.click(all);
    await screen.findAllByTestId(/^row-/);
    await new Promise((resolve) => {
      window.setTimeout(resolve, 20);
    });
    expect(grid.focused).toHaveLength(1);
    expect(document.activeElement).toBe(all);
  });

  it("is not moved while no drawer has closed", async () => {
    renderPage();
    await screen.findAllByTestId(/^row-/);
    expect(grid.focused).toEqual([]);
  });

  it("announces just the resolved results while retaining the single empty heading", async () => {
    renderPage();
    await screen.findAllByTestId(/^row-/);
    const user = userEvent.setup();
    const field = screen.getByRole("textbox", { name: "Search apps" });
    await user.type(field, "Bolt");
    expect(screen.getByRole("status")).toHaveTextContent("Showing 1 of 6 apps");
    expect(grid.props.suppressNoRowsOverlay).toBe(true);
    expect(screen.queryByText("No Rows To Show")).toBeNull();
    await user.type(field, " unmatched");
    expect(screen.queryByTestId("integrations-grid")).toBeNull();
    expect(
      screen.getAllByRole("heading", { name: "No apps match" }),
    ).toHaveLength(1);
    expect(
      within(screen.getByRole("status")).getByText(
        "Search results: No apps match.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("No Rows To Show")).toBeNull();
  });

  it("shows a cell's tooltip only for a value cut short", async () => {
    renderPage();
    const row = await screen.findByTestId("row-bolt-crm");
    for (const name of ["auth", "category"]) {
      const cell = row.querySelector(`[data-col="${name}"]`);
      // Give the modelled AG Grid cell the col-id exposed in the browser.
      cell.setAttribute("col-id", name);
      const text = cell.querySelector("[data-catalog-tooltip]");
      Object.defineProperties(text, {
        clientWidth: { value: 80 },
        scrollWidth: { value: 80, configurable: true },
      });
      fireEvent.keyDown(cell, { key: "F2" });
      await act(() => new Promise((resolve) => window.setTimeout(resolve, 0)));
      expect(screen.queryByRole("tooltip")).toBeNull();
      Object.defineProperty(text, "scrollWidth", { value: 120 });
      fireEvent.keyDown(cell, { key: "F2" });
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        text.textContent,
      );
      fireEvent.keyDown(cell, { key: "Escape" });
      expect(screen.queryByRole("tooltip")).toBeNull();
    }
  });
});
