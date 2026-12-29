/* eslint-disable react/prop-types */
// Settings > API keys on a phone: at 390 px the six table columns cut every
// value to two letters ("Ke...", "e2..."), so below 640 px each key is one
// card with its name, masked hints, creator, created and expiry dates, and a
// labelled actions menu. At desktop width the table stays, with its headers in
// sentence case. The grid is replaced by a stand-in that asks the page's data
// source for the first page and renders each column's own cell renderer.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

import ApiKeysLandingPage from "../ApiKeysLandingPage";

const state = vi.hoisted(() => ({
  get: vi.fn(),
  table: [],
  grid: null,
}));

vi.mock("ag-grid-react", () => ({
  AgGridReact: React.forwardRef(function AgGridReact(props, _ref) {
    const { columnDefs, serverSideDatasource } = props;
    const [rows, setRows] = React.useState([]);
    state.grid = props;
    React.useEffect(() => {
      let live = true;
      serverSideDatasource.getRows({
        request: { startRow: 0, endRow: 10 },
        success: ({ rowData }) => {
          if (live) setRows(rowData);
        },
        fail: () => {},
      });
      return () => {
        live = false;
      };
    }, [serverSideDatasource]);
    return (
      <div role="grid" aria-label="API keys">
        {rows.map((row) => (
          <div role="row" key={row.id} data-id={row.id}>
            {columnDefs.map((colDef) => {
              const Cell = colDef.cellRenderer;
              return (
                <div
                  role="gridcell"
                  key={colDef.colId || colDef.field}
                  data-field={colDef.field}
                >
                  <Cell
                    {...(colDef.cellRendererParams ?? {})}
                    value={row[colDef.field]}
                    data={row}
                    colDef={colDef}
                    column={{ colDef }}
                    api={{ refreshServerSide: () => {} }}
                  />
                </div>
              );
            })}
          </div>
        ))}
      </div>
    );
  }),
}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/theme/ag-theme", () => ({
  AG_THEME_OVERRIDES: { withColumnBorder: {} },
}));
vi.mock("src/utils/axios", () => ({
  default: { get: state.get, post: vi.fn(), delete: vi.fn() },
  endpoints: {
    keys: {
      getKeys: "/accounts/key/get_secret_keys/",
      disablekey: "/accounts/key/disable_key/",
      deleteKey: "/accounts/key/delete_secret_key/",
      enableKey: "/accounts/key/enable_key/",
    },
  },
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { id: "fixture-owner" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "fixture-org" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "fixture-workspace" }),
}));
vi.mock("../CreateApiKey", () => ({ default: () => null }));
vi.mock("src/sections/common/CellMarkdown", () => ({
  default: ({ text }) => <span>{text}</span>,
}));
vi.mock("src/components/image", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));

// matchMedia answers for a viewport width, so a phone and a desktop render.
function setViewport(width) {
  window.matchMedia = vi.fn().mockImplementation((query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const matches =
      (max ? width <= Number(max[1]) : true) &&
      (min ? width >= Number(min[1]) : true);
    return {
      matches,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    };
  });
}

// Every key value below is a visibly synthetic fixture.
const keyRow = (id, name, api_key, secret_key, extra = {}) => ({
  id,
  type: "user",
  key_name: name,
  api_key,
  secret_key,
  enabled: true,
  created_by: "Fixture Owner",
  created_at: "2026-11-10T12:00:00Z",
  expires_at: null,
  ...extra,
});

const TWO_KEYS = [
  keyRow("key-1", "Fixture key one", "abcd**********wxyz", "****wxyz"),
  keyRow("key-2", "Fixture key two", "efgh**********stuv", "****stuv", {
    enabled: false,
    expires_at: "2027-01-15T12:00:00Z",
    is_expired: false,
  }),
];

beforeEach(() => {
  state.table = TWO_KEYS;
  state.grid = null;
  state.get.mockReset().mockImplementation(async () => ({
    data: {
      status: true,
      result: {
        table: state.table,
        metadata: { total_rows: state.table.length },
      },
    },
  }));
});

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ApiKeysLandingPage />
    </QueryClientProvider>,
  );
}

async function renderKeys() {
  renderPage();
  await screen.findByText("Fixture key one");
}

describe("Settings > API keys below 640 px", () => {
  it("shows one card per key in a single column with no header row", async () => {
    setViewport(390);
    await renderKeys();
    expect(state.grid.columnDefs).toHaveLength(1);
    expect(state.grid.headerHeight).toBe(0);
    expect(state.grid.rowHeight).toBeGreaterThanOrEqual(150);
    expect(screen.getAllByTestId("api-key-card")).toHaveLength(2);
  });

  it("puts the name, masked hints, creator, created and expiry dates on each card", async () => {
    setViewport(390);
    await renderKeys();
    const [first, second] = screen.getAllByTestId("api-key-card");
    const one = within(first);
    expect(one.getByText("Fixture key one")).toBeTruthy();
    expect(one.getByText("API key")).toBeTruthy();
    expect(one.getByText("abcd**********wxyz")).toBeTruthy();
    expect(one.getByText("Secret key")).toBeTruthy();
    expect(one.getByText("****wxyz")).toBeTruthy();
    expect(one.getByText("Created by")).toBeTruthy();
    expect(one.getByText("Fixture Owner")).toBeTruthy();
    expect(one.getByText("Created")).toBeTruthy();
    expect(one.queryByText("No creation date recorded")).toBeNull();
    expect(one.getByText("Expires")).toBeTruthy();
    expect(one.getByText("No expiry")).toBeTruthy();
    expect(first.textContent).not.toMatch(/never/i);

    const two = within(second);
    expect(two.getByText("Fixture key two")).toBeTruthy();
    expect(two.getByText("Disabled")).toBeTruthy();
    expect(two.getByText(/15 Jan 2027/)).toBeTruthy();
  });

  it("offers each key's actions behind a labelled button on its card", async () => {
    setViewport(390);
    await renderKeys();
    const second = screen.getAllByTestId("api-key-card")[1];
    const button = within(second).getByRole("button", {
      name: "Actions for Fixture key two",
    });
    expect(button.textContent).toBe("Actions");
    fireEvent.click(button);
    const menu = await screen.findByRole("menu", {
      name: "Actions for Fixture key two",
    });
    expect(within(menu).getByText("Re-enable key")).toBeTruthy();
    expect(within(menu).getByText("Delete Key")).toBeTruthy();
  });
});

describe("Settings > API keys at desktop width", () => {
  it("keeps the table, with every header in sentence case", async () => {
    setViewport(1440);
    await renderKeys();
    expect(screen.queryAllByTestId("api-key-card")).toHaveLength(0);
    expect(state.grid.columnDefs.map((c) => c.headerName)).toEqual([
      "Key name",
      "API key",
      "Secret key",
      "Created by",
      "Created at",
      "Expires",
      "Status",
      "Actions",
    ]);
  });

  it("reserves enough desktop column width for each full masked hint", async () => {
    setViewport(1440);
    await renderKeys();
    const firstRow = screen.getAllByRole("row")[0];
    for (const field of ["api_key", "secret_key"]) {
      const column = state.grid.columnDefs.find((c) => c.field === field);
      expect(column.minWidth).toBeGreaterThanOrEqual(150);
      const cell = firstRow.querySelector(`[data-field="${field}"]`);
      expect(cell.textContent).toBe(TWO_KEYS[0][field]);
    }
  });

  it("shows when each key expires, from the list answer's expires_at", async () => {
    setViewport(1440);
    await renderKeys();
    const rows = screen.getAllByRole("row");
    const expiresCell = (row) =>
      row.querySelector('[role="gridcell"][data-field="expires_at"]');
    expect(expiresCell(rows[0]).textContent).toBe("No expiry date");
    expect(expiresCell(rows[1]).textContent).toMatch(/15 Jan 2027/);
    expect(screen.getByRole("grid").textContent).not.toMatch(/never/i);
    const expires = state.grid.columnDefs.find(
      (c) => c.headerName === "Expires",
    );
    expect(expires).toEqual(expect.objectContaining({ sortable: false }));
  });

  it("names an expired key Expired in its Status cell, as its card does", async () => {
    state.table = [
      ...TWO_KEYS,
      keyRow("key-3", "Fixture key three", "ijkl**********opqr", "****opqr", {
        enabled: false,
        expires_at: "2026-01-15T12:00:00Z",
        is_expired: true,
      }),
    ];
    setViewport(1440);
    await renderKeys();
    // The Status column says it once; the name cell holds only the name.
    const cell = (id, field) =>
      document.querySelector(
        `[role="row"][data-id="${id}"] [data-field="${field}"]`,
      );
    expect(within(cell("key-3", "enabled")).getByText("Expired")).toBeTruthy();
    expect(within(cell("key-3", "enabled")).queryByText("Disabled")).toBeNull();
    expect(within(cell("key-2", "enabled")).getByText("Disabled")).toBeTruthy();
    expect(within(cell("key-1", "enabled")).getByText("Active")).toBeTruthy();
    expect(cell("key-3", "key_name").textContent).toBe("Fixture key three");
  });

  it("does not offer to re-enable an expired key", async () => {
    state.table = [{ ...TWO_KEYS[0], enabled: false, is_expired: true }];
    setViewport(1440);
    await renderKeys();
    fireEvent.click(
      screen.getByRole("button", { name: "Actions for Fixture key one" }),
    );
    const menu = await screen.findByRole("menu", {
      name: "Actions for Fixture key one",
    });
    expect(
      within(menu).queryByRole("menuitem", { name: "Re-enable key" }),
    ).toBeNull();
    expect(
      within(menu).getByRole("menuitem", { name: "Delete Key" }),
    ).toBeTruthy();
  });

  it("does not promise re-enabling when disabling a key that already expired", async () => {
    state.table = [{ ...TWO_KEYS[0], enabled: true, is_expired: true }];
    setViewport(1440);
    await renderKeys();
    fireEvent.click(
      screen.getByRole("button", { name: "Actions for Fixture key one" }),
    );
    const menu = await screen.findByRole("menu", {
      name: "Actions for Fixture key one",
    });
    fireEvent.click(
      within(menu).getByRole("menuitem", { name: "Disable Key" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    expect(
      dialog.getByText("The key has expired and can't be re-enabled."),
    ).toBeInTheDocument();
    expect(dialog.queryByText(/You can re-enable/)).not.toBeInTheDocument();
  });

  it("labels the actions column and does not offer to sort by it", async () => {
    setViewport(1440);
    await renderKeys();
    const actions = state.grid.columnDefs.find(
      (c) => c.headerName === "Actions",
    );
    expect(actions).toEqual(expect.objectContaining({ sortable: false }));
    expect(
      screen.getByRole("button", { name: "Actions for Fixture key two" }),
    ).toBeTruthy();
  });

  it("names the page and its add button in sentence case", async () => {
    setViewport(1440);
    await renderKeys();
    expect(screen.getByText("API keys (SDK)")).toBeTruthy();
    expect(screen.queryByText("API Keys")).toBeNull();
    expect(screen.getByRole("button", { name: "Add API key" })).toBeTruthy();
  });

  it("labels the actions button in a table row, named for its key", async () => {
    setViewport(1440);
    await renderKeys();
    const button = screen.getByRole("button", {
      name: "Actions for Fixture key one",
    });
    expect(button.textContent).toBe("Actions");
  });

  it("sends single-column sort params to the API and disables sort on masked key columns", async () => {
    setViewport(1440);
    await renderKeys();

    expect(state.grid.suppressMultiSort).toBe(true);

    // Default fetch without sortModel omits sort_field and sort_order.
    const initialParams = state.get.mock.calls[0][1].params;
    expect(initialParams).not.toHaveProperty("sort_field");
    expect(initialParams).not.toHaveProperty("sort_order");

    // Masked hint columns are non-sortable; backend-sortable columns stay sortable.
    for (const field of ["api_key", "secret_key"]) {
      const column = state.grid.columnDefs.find((c) => c.field === field);
      expect(column).toEqual(expect.objectContaining({ sortable: false }));
    }
    for (const field of ["key_name", "created_by", "created_at"]) {
      const column = state.grid.columnDefs.find((c) => c.field === field);
      expect(column.sortable).not.toBe(false);
    }

    // Active sortModel maps colId and sort to sort_field and sort_order.
    state.get.mockClear();
    await state.grid.serverSideDatasource.getRows({
      request: {
        startRow: 0,
        endRow: 10,
        sortModel: [{ colId: "key_name", sort: "asc" }],
      },
      success: () => {},
      fail: () => {},
    });
    expect(state.get).toHaveBeenCalledWith(
      "/accounts/key/get_secret_keys/",
      expect.objectContaining({
        params: expect.objectContaining({
          sort_field: "key_name",
          sort_order: "asc",
        }),
      }),
    );

    // Clearing the sortModel omits both keys again.
    state.get.mockClear();
    await state.grid.serverSideDatasource.getRows({
      request: { startRow: 0, endRow: 10, sortModel: [] },
      success: () => {},
      fail: () => {},
    });
    const clearedParams = state.get.mock.calls[0][1].params;
    expect(clearedParams).not.toHaveProperty("sort_field");
    expect(clearedParams).not.toHaveProperty("sort_order");
  });

  it("requests type=user and reports total_rows without dropping into empty state on later pages", async () => {
    setViewport(1440);
    await renderKeys();

    expect(state.get).toHaveBeenCalledWith(
      "/accounts/key/get_secret_keys/",
      expect.objectContaining({
        params: expect.objectContaining({
          type: "user",
          current_page_index: 0,
          page_size: 10,
        }),
      }),
    );

    const pageSuccess = vi.fn();
    state.get.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          table: [],
          metadata: { total_rows: 2 },
        },
      },
    });
    await state.grid.serverSideDatasource.getRows({
      request: { startRow: 10, endRow: 20 },
      success: pageSuccess,
      fail: vi.fn(),
    });

    expect(pageSuccess).toHaveBeenCalledWith({
      rowData: [],
      rowCount: 2,
    });
    expect(screen.getByRole("grid", { name: "API keys" })).toBeInTheDocument();
  });
});
