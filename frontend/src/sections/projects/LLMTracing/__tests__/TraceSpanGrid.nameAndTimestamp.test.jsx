import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { createGrid } from "ag-grid-community";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import { readQuery } from "src/utils/axios";
import SpanGrid from "../SpanGrid";
import TraceGrid from "../TraceGrid";
import NameCell from "../Renderers/NameCell";
import {
  createInitialTracingColumns,
  pinObserveNameColumn,
} from "../defaultColumns";
import { applySavedColumns, omitSavedNamePinning } from "../savedViewColumns";

const { mockGrid } = vi.hoisted(() => ({ mockGrid: vi.fn() }));
mockGrid.mockImplementation(() => <div role="grid" />);

vi.mock("ag-grid-react", async (importOriginal) => {
  const { forwardRef } = await import("react");
  return {
    ...(await importOriginal()),
    AgGridReact: forwardRef((props, ref) => mockGrid(props, ref)),
  };
});
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  readQuery: vi.fn(),
}));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "viewer" }),
}));
vi.mock("../LLMTracingSpanDetailDrawer", () => ({ default: () => null }));
vi.mock("../LLMTracingTraceDetailDrawer", () => ({ default: () => null }));
vi.mock(
  "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover",
  () => ({ default: () => null }),
);

afterEach(() => vi.unstubAllGlobals());

const lists = [
  { list: "span", Grid: SpanGrid, slot: "primary-spans", field: "span_name" },
  {
    list: "trace",
    Grid: TraceGrid,
    slot: "primary-trace",
    field: "trace_name",
  },
];

const renderGrid = (Grid, columns, width, cellHeight) => {
  vi.stubGlobal("matchMedia", (query) => ({
    matches: query === "(max-width:599.95px)" && width <= 599.95,
    media: query,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
  }));
  render(
    <Grid
      ref={React.createRef()}
      columns={columns}
      filters={[]}
      hideDetailDrawer
      cellHeight={cellHeight}
      setColumns={vi.fn()}
      setLoading={vi.fn()}
    />,
  );
  return mockGrid.mock.lastCall[0];
};

// A phone opens the trace list on cards; these rules are for its table.
const renderPhoneTable = (Grid, columns, width, cellHeight) => {
  const props = renderGrid(Grid, columns, width, cellHeight);
  if (Grid !== TraceGrid) return props;
  fireEvent.click(screen.getByRole("button", { name: "Trace cards" }));
  return mockGrid.mock.lastCall[0];
};

it.each(lists)(
  "pins the $list name at a resizable desktop width",
  ({ Grid, slot, field }) => {
    const { columnDefs } = renderGrid(
      Grid,
      createInitialTracingColumns()[slot],
      1440,
    );
    expect(columnDefs.find((column) => column.field === field)).toMatchObject({
      pinned: "left",
      lockPinned: true,
      initialWidth: 280,
      minWidth: 280,
      maxWidth: 360,
      resizable: true,
    });
  },
);

it.each(lists)(
  "pins the $list name at a fixed phone width",
  ({ Grid, slot, field }) => {
    const { columnDefs } = renderGrid(
      Grid,
      createInitialTracingColumns()[slot],
      390,
    );
    const name = columnDefs.find((column) => column.field === field);
    expect(name.pinned).toBe("left");
    expect(name.lockPinned).toBe(true);
    expect(name.initialWidth).toBe(160);
    expect(name.minWidth).toBe(160);
    expect(name.maxWidth).toBe(160);
    expect(name.resizable).toBe(false);
  },
);

it.each(
  [
    { viewport: 1440, width: 90, expected: 280 },
    { viewport: 1440, width: 500, expected: 360 },
    { viewport: 1440, width: 315, expected: 315 },
    { viewport: 390, width: 90, expected: 160 },
  ].flatMap((widthCase) => lists.map((list) => ({ ...list, ...widthCase }))),
)(
  "restores saved $list name width $width as $expected at $viewport px",
  ({ Grid, slot, field, viewport, width, expected }) => {
    const { columnDefs } = renderGrid(
      Grid,
      createInitialTracingColumns()[slot],
      viewport,
    );
    const name = columnDefs.find((column) => column.field === field);
    const host = document.createElement("div");
    document.body.appendChild(host);
    const api = createGrid(host, {
      // Widths use the production definition, but this is a vanilla grid.
      columnDefs: [{ ...name, headerComponent: undefined }],
      rowData: [],
      loading: false,
      suppressNoRowsOverlay: true,
    });
    try {
      // Simulate switching from another view, not just restoring from the default
      // width. AG Grid otherwise ignores a state width below the column minimum.
      api.applyColumnState({ state: [{ colId: field, width: 340 }] });
      api.applyColumnState({
        state: omitSavedNamePinning([
          { colId: field, width, pinned: null, flex: 1 },
        ]),
      });
      expect(api.getColumnState()[0].width).toBe(expected);
      expect(api.getColumnState()[0].pinned).toBe("left");
    } finally {
      api.destroy();
      host.remove();
    }
  },
);

it.each([
  { isPhone: false, width: 90, expected: 280 },
  { isPhone: false, width: 500, expected: 360 },
  { isPhone: true, width: 500, expected: 160 },
])(
  "bounds an explicit $width px name width to $expected px",
  ({ isPhone, width, expected }) => {
    const field = "span_name";
    expect(pinObserveNameColumn({ field, width }, field, isPhone).width).toBe(
      expected,
    );
  },
);

it.each(lists)(
  "fits the default $list Timestamp on desktop",
  ({ Grid, slot }) => {
    const { columnDefs, defaultColDef } = renderGrid(
      Grid,
      createInitialTracingColumns()[slot],
      1440,
    );
    const visible = columnDefs.filter((column) => !column.hide);
    const timestamp = visible.findIndex(
      (column) => column.field === "start_time",
    );
    expect(timestamp).toBeGreaterThanOrEqual(0);
    // 48px for the AG Grid row selector; 340px of the 1440px viewport
    // reserved for dashboard navigation, page gutters, and the scrollbar.
    const occupied = visible
      .slice(0, timestamp + 1)
      .reduce(
        (width, column) =>
          width +
          (column.width ??
            column.initialWidth ??
            column.minWidth ??
            defaultColDef.minWidth),
        48,
      );
    expect(occupied).toBeLessThanOrEqual(1100);
  },
);

it("keeps a saved span Timestamp position instead of applying the default order", () => {
  const saved = applySavedColumns(createInitialTracingColumns(), [
    { colId: "span_name" },
    { colId: "output" },
    { colId: "start_time" },
  ]);
  const { columnDefs } = renderGrid(SpanGrid, saved["primary-spans"], 1440);
  expect(columnDefs.slice(0, 3).map((column) => column.field)).toEqual([
    "span_name",
    "output",
    "start_time",
  ]);
});

it.each(lists)(
  "grows only the phone $list name cell while preserving the row height choice",
  ({ Grid, slot, field }) => {
    const columns = createInitialTracingColumns()[slot];
    const phone = renderPhoneTable(Grid, columns, 390, "Medium");
    const desktop = renderGrid(Grid, columns, 1440, "Medium");
    const name = phone.columnDefs.find((column) => column.field === field);
    expect(name.autoHeight).toBe(true);
    expect(name.cellStyle).toEqual({ paddingLeft: 0, paddingRight: 0 });
    expect(phone.columnDefs.filter((column) => column.autoHeight)).toEqual([
      name,
    ]);
    expect(desktop.columnDefs.some((column) => column.autoHeight)).toBe(false);
    const desktopName = desktop.columnDefs.find(
      (column) => column.field === field,
    );
    expect(desktopName.cellStyle).not.toEqual(name.cellStyle);
    expect(phone.rowHeight).toBe(80);
    expect(desktop.rowHeight).toBe(80);
  },
);

it.each(lists)(
  "keeps $list phone rows tall enough when a name is missing",
  ({ Grid, slot, field }) => {
    const columns = createInitialTracingColumns()[slot];
    const phone = renderPhoneTable(Grid, columns, 390, "Short");
    const name = phone.columnDefs.find((column) => column.field === field);
    for (const value of [null, ""]) {
      const params = { colDef: name, value };
      expect(name.cellRendererSelector(params)).toBeNull();
      expect(name.valueFormatter(params)).toBe("-");
    }
    expect(phone.rowHeight).toBe(44);
    expect(renderGrid(Grid, columns, 1440, "Short").rowHeight).toBe(36);
  },
);

it.each(lists)(
  "emits a keyboard focus outline scoped to the $list grid",
  ({ Grid, slot }) => {
    renderGrid(Grid, createInitialTracingColumns()[slot], 390, "Short");
    const wrapper = screen.getByRole("grid").parentElement;
    const styleClass = [...wrapper.classList].find((c) => c.startsWith("css-"));
    const css = [...document.querySelectorAll("style")]
      .map((style) => style.textContent)
      .join("\n");
    const selector = `.${styleClass} .ag-cell.ag-cell-focus:focus-within{`;
    const focusRule = css.split("}").find((rule) => rule.includes(selector));
    expect(focusRule).toBeDefined();
    expect(focusRule).toContain("outline:2px solid var(--ag-accent-color);");
    expect(focusRule).toContain("outline-offset:-2px;");
  },
);

it.each(lists)(
  "gives the $list phone name renderer string peers from the loaded page, including offscreen rows",
  async ({ Grid, slot, field }) => {
    const { columnDefs, serverSideDatasource } = renderGrid(
      Grid,
      createInitialTracingColumns()[slot],
      390,
    );
    const pageNames = [
      "agent-answer-with-a-shared-suffix",
      "agent-review-with-a-shared-suffix",
    ];
    const rows = [...pageNames, 42].map((name, index) => ({
      [field]: name,
      span_id: `span-${index}`,
      trace_id: `trace-${index}`,
      project_id: "project-1",
      start_time: "2026-11-28T08:00:00Z",
    }));
    readQuery.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          config: [],
          table: rows,
          metadata: { has_more: false, total_rows: rows.length },
        },
      },
    });
    const success = vi.fn();
    await act(async () => {
      await serverSideDatasource.getRows({
        request: { startRow: 0, endRow: 25, sortModel: [] },
        api: {
          forEachNode: vi.fn(),
          getRenderedNodes: () => [{ data: rows[0] }],
        },
        success,
        fail: vi.fn(),
      });
    });
    expect(success).toHaveBeenCalledWith({
      rowData: expect.any(Array),
      rowCount: rows.length,
    });
    const [{ rowData }] = success.mock.lastCall;
    const nameColumn = columnDefs.find((column) => column.field === field);
    expect(nameColumn.cellRendererParams).toBeTypeOf("function");
    for (const data of rowData) {
      expect(nameColumn.cellRendererParams({ data }).pageNames).toEqual(
        pageNames,
      );
    }
  },
);

it("left aligns eval results and missing values in both lists", () => {
  const id = "sample_eval";
  for (const { Grid } of lists) {
    const { columnDefs } = renderGrid(
      Grid,
      [
        {
          id,
          name: "Sample eval",
          groupBy: "Evaluation Metrics",
          isVisible: true,
        },
      ],
      1440,
    );
    const column = columnDefs
      .flatMap((col) => col.children ?? [col])
      .find((col) => col.field === id);
    for (const value of [{ fail: 1 }, null]) {
      const params = { colDef: column, value };
      const style =
        typeof column.cellStyle === "function"
          ? column.cellStyle(params)
          : column.cellStyle;
      expect(style).toMatchObject({
        display: "flex",
        justifyContent: "flex-start",
      });
      if (value === null) expect(column.valueFormatter(params)).toBe("-");
    }
  }
});

it("exposes the full name on an ellipsized cell", () => {
  const name = "Synthetic pipeline with an extended operation name";
  render(<NameCell value={name} />);
  expect(screen.getByText(name)).toHaveAttribute("title", name);
});
