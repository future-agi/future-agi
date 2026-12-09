import React from "react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as notistack from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import { rulesOf } from "src/utils/__tests__/styleRules";
import { ROW_HEIGHT } from "src/theme/sizes";
import AlertsListView from "../components/AlertsListView/AlertsListView";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import { resetAlertFilterStoreState } from "../store/useAlertFilterStore";

const mocks = vi.hoisted(() => ({ table: null, useRealGrid: false }));

// Observe the column inputs and render the real grid on phones. Desktop
// tests freeze the existing column settings independently of jsdom sizing.
vi.mock("src/components/data-table", async (importOriginal) => {
  const real = await importOriginal();
  return {
    ...real,
    DataTable: (props) => {
      mocks.table = props;
      return mocks.useRealGrid ? <real.DataTable {...props} /> : null;
    },
    DataTablePagination: () => null,
  };
});
vi.mock("../components/AlertsListView/Actions", () => ({
  default: () => null,
}));
vi.mock("../components/AlertsSheetView/AlertsSheetView", () => ({
  default: () => null,
}));

// The screen pass at 1024 measured "Count of errors" at 106 px of text in a
// 50 px cell; the grid cell adds 10 px of padding on each side.
const COUNT_OF_ERRORS_TEXT = 106;
const CELL_PADDING = 20;

let client;

const renderList = async () => {
  render(
    <QueryClientProvider client={client}>
      <AlertsListView />
    </QueryClientProvider>,
  );
  await waitFor(() => expect(mocks.table?.columns).toBeTruthy());
  return mocks.table.columns.find((col) => col.id === "metricType");
};

beforeEach(() => {
  mocks.table = null;
  mocks.useRealGrid = false;
  vi.spyOn(notistack, "enqueueSnackbar").mockImplementation(() => "test-key");
  resetAlertStoreState();
  resetAlertFilterStoreState();
  vi.spyOn(axios, "get").mockResolvedValue({
    data: {
      result: {
        table: [{ id: "alert-a", name: "Alpha alert" }],
        metadata: { total_rows: 1 },
        column_config: [],
      },
    },
  });
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: {
      queries: {
        staleTime: 5000,
        gcTime: 60000,
        retry: 1,
        refetchOnMount: true,
        refetchOnWindowFocus: true,
        refetchOnReconnect: true,
      },
    },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.matchMedia.mockReset();
  resetAlertStoreState();
  resetAlertFilterStoreState();
});

describe("alerts list Alert Type column at narrow widths", () => {
  it("keeps the column wide enough for 'Count of errors' and its header", async () => {
    const column = await renderList();

    expect(column.header).toBe("Alert Type");
    expect(mocks.table.columns.slice(0, 3).map(({ header }) => header)).toEqual(
      ["Issues", "Status", "Alert Type"],
    );
    // minSize only reaches the grid on a flex column.
    expect(column.meta?.flex).toBeTruthy();
    expect(column.minSize).toBeGreaterThanOrEqual(
      COUNT_OF_ERRORS_TEXT + CELL_PADDING,
    );
  });

  it("fits the whole row in the 792 px grid at 1024, so Updated at is not cut", async () => {
    await renderList();

    // The grid is 792 px wide at 1024. A flex column never shrinks below its
    // minSize (MUI's 50 px when it sets none), a fixed column keeps its size,
    // and the selection checkbox takes 50 px.
    const hidden = mocks.table.columnVisibility ?? {};
    const visible = mocks.table.columns.filter(
      (col) => hidden[col.id] !== false,
    );
    const row = visible.reduce(
      (sum, col) => sum + (col.meta?.flex ? col.minSize ?? 50 : col.size),
      50,
    );
    expect(row).toBeLessThanOrEqual(792);
  });

  it("ends a longer alert type with an ellipsis instead of cutting it mid-word", async () => {
    const column = await renderList();

    render(
      column.cell({
        getValue: () => "Error rates for function calling",
        row: { original: {} },
      }),
    );

    const value = screen.getByText("Error rates for function calling");
    expect(value).toHaveClass("MuiTypography-noWrap");
    expect(getComputedStyle(value).textOverflow).toBe("ellipsis");
  });
});

// SPEC §3 d "List [L-29]", §3(F1) L-61 and §6.0 K6: the phone grid's first
// viewport. The walked grid viewports are 358px at 390 and 328px at 360,
// less the 8px vertical gutter: 350px and 320px for the four columns.
const BUDGET = {
  390: { grid: 350, widths: [50, 102, 110, 88] },
  360: { grid: 320, widths: [50, 78, 104, 88] },
};
const FIRST = ["__check__", "name", "metricType", "status"];
const ISSUE = {
  id: "alert-span",
  name: "Checkout spans with a long name and a distinctive ending",
  metric_type: "Span response time",
  status: "Healthy",
  is_mute: true,
  threshold_type: "percentage_change",
  threshold_rule: "earlier",
};
const PLAIN = {
  id: "alert-plain",
  name: "Plain issue",
  metric_type: "Span response time",
  status: "Healthy",
};
const LONG_TYPE = {
  id: "alert-long-type",
  name: "Function calls",
  metric_type: "Error rates for function calling",
  status: "Healthy",
};
const CUE = "Scroll sideways for more columns.";
const RULE = "Uses the rule it was saved with";
const rowsReply = (rows) => ({
  data: {
    result: {
      table: rows,
      metadata: { total_rows: rows.length },
      column_config: [],
    },
  },
});

let innerWidth;
beforeEach(() => {
  innerWidth = window.innerWidth;
});
afterEach(() => {
  window.innerWidth = innerWidth;
});

// The real DataTable/MUI grid with the real QueryClient. jsdom has no
// layout, so the grid scroller's client and scroll widths are given here.
function renderPhone(width, rows = [ISSUE], grid = BUDGET[width].grid) {
  const measure = { width: grid, scroll: 850 };
  const observers = new Set();
  vi.stubGlobal(
    "ResizeObserver",
    class ResizeObserver {
      constructor(callback) {
        this.callback = callback;
      }
      observe(target) {
        this.target = target;
        observers.add(this);
      }
      unobserve() {}
      disconnect() {
        observers.delete(this);
      }
    },
  );
  for (const [name, dim] of [
    ["clientWidth", "width"],
    ["scrollWidth", "scroll"],
  ]) {
    const fallback = Object.getOwnPropertyDescriptor(
      Element.prototype,
      name,
    ).get;
    vi.spyOn(Element.prototype, name, "get").mockImplementation(
      function getSize() {
        return this.classList.contains("MuiDataGrid-virtualScroller")
          ? measure[dim]
          : fallback.call(this);
      },
    );
  }
  window.innerWidth = width;
  window.matchMedia.mockImplementation((query) => ({
    matches: /max-width:\s*599\.95px/.test(query),
    media: query,
    addEventListener() {},
    removeEventListener() {},
    addListener() {},
    removeListener() {},
  }));
  mocks.useRealGrid = true;
  if (rows) axios.get.mockResolvedValue(rowsReply(rows));
  render(
    <QueryClientProvider client={client}>
      <AlertsListView />
    </QueryClientProvider>,
  );
  return {
    measure,
    resize: () =>
      act(() =>
        observers.forEach(({ callback, target }) => callback([{ target }])),
      ),
  };
}

const leadingWidths = () => {
  const grid = screen.getByRole("grid", { name: "Alerts list" });
  const headers = within(grid).getAllByRole("columnheader").slice(0, 4);
  return {
    fields: headers.map((header) => header.dataset.field),
    widths: headers.map((header) => parseFloat(header.style.width)),
  };
};

describe("alerts list first phone viewport", () => {
  it.each([390, 360])(
    "shows selection, Issues, Alert Type and Status within the %i budget",
    async (width) => {
      const { grid: budget, widths } = BUDGET[width];
      renderPhone(width);
      const value = await screen.findByText("Span response time");
      const grid = screen.getByRole("grid", { name: "Alerts list" });

      const first = leadingWidths();
      expect(first.fields).toEqual(FIRST);
      expect(first.widths).toEqual(widths);
      expect(first.widths.reduce((a, b) => a + b)).toBeLessThanOrEqual(budget);
      const headers = within(grid).getAllByRole("columnheader");
      expect(headers[1]).toHaveAccessibleName("Issues");
      expect(headers[2]).toHaveAccessibleName("Alert Type");
      expect(headers[3]).toHaveAccessibleName("Status");

      // The whole type label wraps; nothing truncates it.
      expect(value).toHaveTextContent(/^Span response time$/);
      expect(value).not.toHaveClass("MuiTypography-noWrap");
      expect(rulesOf(value).base).toMatchObject({
        "white-space": "normal",
        "overflow-wrap": "anywhere",
      });
      expect(rulesOf(value).base["text-overflow"]).toBeUndefined();
      const row = value.closest('[role="row"]');
      expect(within(row).getByText("Healthy")).toBeInTheDocument();
      expect(within(row).getByTitle(ISSUE.name)).toHaveTextContent(ISSUE.name);
      expect(within(row).getByText(RULE)).not.toHaveClass(
        "MuiTypography-noWrap",
      );

      // Other columns stay in the same, contained grid scroller.
      expect(
        within(grid).getByRole("columnheader", { name: "Last Triggered" }),
      ).toBeInTheDocument();
      expect(mocks.table.showScrollbar).toBe(true);
      const scroller = grid.querySelector(".MuiDataGrid-virtualScroller");
      expect(scroller.scrollLeft).toBe(0);
      const cue = await screen.findByText(CUE);
      expect(grid).not.toContainElement(cue);

      // Selection is a 44px target that does not open the row; the row does.
      const checkbox = within(row).getByRole("checkbox");
      expect(checkbox.closest(".MuiCheckbox-root")).toHaveStyle({
        minWidth: "44px",
        minHeight: "44px",
      });
      fireEvent.click(checkbox);
      await waitFor(() =>
        expect(useAlertStore.getState().selectedRows).toHaveLength(1),
      );
      expect(useAlertStore.getState().openSheetView).toBeFalsy();
      fireEvent.click(value);
      expect(useAlertStore.getState().openSheetView).toBe(ISSUE.id);
      expect(axios.get).toHaveBeenCalledWith(
        endpoints.project.getMonitorList(),
        expect.objectContaining({
          params: expect.objectContaining({ page_number: 0, page_size: 25 }),
        }),
      );
    },
  );

  it("sizes the phone columns from the grid viewport, not the window", async () => {
    // A 390 window whose grid only has the 360 room (borders, bars).
    const { measure, resize } = renderPhone(390, [ISSUE], BUDGET[360].grid);
    await screen.findByText("Span response time");
    await waitFor(() =>
      expect(leadingWidths().widths).toEqual([50, 78, 104, 88]),
    );

    measure.width = BUDGET[390].grid;
    resize();
    await waitFor(() =>
      expect(leadingWidths().widths).toEqual([50, 102, 110, 88]),
    );
    expect(leadingWidths().fields).toEqual(FIRST);
  });

  it("fits the most Alert Type lines in the phone row height", async () => {
    renderPhone(360, [PLAIN]);
    await screen.findByText("Span response time");
    // "Span response time" takes two 18px lines: the two-line row fits it.
    expect(mocks.table.rowHeight).toBe(ROW_HEIGHT.twoLine);
    cleanup();
    client.clear();

    renderPhone(360, [PLAIN, LONG_TYPE]);
    const long = await screen.findByText(LONG_TYPE.metric_type);
    expect(long).not.toHaveClass("MuiTypography-noWrap");
    // "Error rates for function calling" needs three lines in 104px.
    expect(mocks.table.rowHeight).toBeGreaterThanOrEqual(3 * 18 + 8);
  });

  it("keeps two name lines and a separate budget for the wrapped earlier-rule note", async () => {
    renderPhone(390, [ISSUE, PLAIN]);
    await screen.findByText(RULE);
    // Two 18px name lines plus at least two 16px lines of the note,
    // which wraps in the 102px Issues column.
    expect(mocks.table.rowHeight).toBeGreaterThanOrEqual(2 * 18 + 2 * 16 + 8);
    const name = screen.getByTitle(ISSUE.name);
    expect(rulesOf(name).base).toMatchObject({ "-webkit-line-clamp": "2" });
  });
});

describe("alerts list sideways cue", () => {
  it("tracks real overflow when columns hide, fit, and reappear", async () => {
    const { measure, resize } = renderPhone(360);
    expect(await screen.findByText(CUE)).toBeInTheDocument();
    measure.scroll = measure.width;
    act(() =>
      useAlertStore.setState({
        columns: [
          { id: "metric_type", isVisible: false },
          { id: "status", isVisible: false },
        ],
      }),
    );
    // A column the user hides stays hidden.
    await waitFor(() =>
      expect(
        screen.queryByRole("columnheader", { name: "Alert Type" }),
      ).not.toBeInTheDocument(),
    );
    expect(screen.queryByText(CUE)).not.toBeInTheDocument();
    measure.width -= 30;
    resize();
    expect(await screen.findByText(CUE)).toBeInTheDocument();
    measure.width = measure.scroll;
    resize();
    expect(screen.queryByText(CUE)).not.toBeInTheDocument();
  });

  it("omits the cue while loading and when empty, then shows it with the created row", async () => {
    let release;
    axios.get.mockImplementation(
      () =>
        new Promise((resolve) => {
          release = resolve;
        }),
    );
    renderPhone(390, null);
    await waitFor(() => expect(release).toBeTypeOf("function"));
    expect(screen.queryByText(CUE)).not.toBeInTheDocument();
    await act(async () => release(rowsReply([])));
    expect(await screen.findByText("No alerts found")).toBeInTheDocument();
    expect(screen.queryByText(CUE)).not.toBeInTheDocument();

    // After create the list refreshes and returns the new row.
    axios.get.mockResolvedValue(rowsReply([PLAIN]));
    await act(async () => useAlertStore.getState().refreshGrid());
    const value = await screen.findByText("Span response time");
    expect(await screen.findByText(CUE)).toBeInTheDocument();
    expect(leadingWidths().fields).toEqual(FIRST);
    expect(leadingWidths().widths).toEqual(BUDGET[390].widths);
    expect(
      within(value.closest('[role="row"]')).getByText("Healthy"),
    ).toBeInTheDocument();
  });
});

describe("alerts list at desktop width", () => {
  it("keeps the desktop order, widths and no phone cue in the real grid", async () => {
    window.matchMedia.mockImplementation((query) => ({
      matches: false,
      media: query,
      addEventListener() {},
      removeEventListener() {},
      addListener() {},
      removeListener() {},
    }));
    mocks.useRealGrid = true;
    axios.get.mockResolvedValue(rowsReply([PLAIN]));
    render(
      <QueryClientProvider client={client}>
        <AlertsListView />
      </QueryClientProvider>,
    );
    const value = await screen.findByText("Span response time");
    const grid = screen.getByRole("grid");
    const fields = within(grid)
      .getAllByRole("columnheader")
      .map((header) => header.dataset.field);
    expect(fields.slice(0, 4)).toEqual([
      "__check__",
      "name",
      "status",
      "metricType",
    ]);
    expect(value).toHaveClass("MuiTypography-noWrap");
    expect(mocks.table.showScrollbar).toBeFalsy();
    expect(mocks.table.rowHeight).toBe(ROW_HEIGHT.default);
    const byId = Object.fromEntries(
      mocks.table.columns.map((col) => [col.id, col]),
    );
    expect(byId.name).toMatchObject({ meta: { flex: 2 }, minSize: 120 });
    expect(byId.status.size).toBe(100);
    expect(byId.metricType).toMatchObject({ meta: { flex: 1 }, minSize: 130 });
    expect(screen.queryByText(CUE)).not.toBeInTheDocument();
  });
});
