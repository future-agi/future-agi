import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { createGrid } from "ag-grid-community";
import { render, screen } from "src/utils/test-utils";
import { getDisplayTimeZone } from "src/utils/format-time";
import SpanGrid from "../SpanGrid";
import TraceGrid from "../TraceGrid";
import CustomTraceRenderer from "../Renderers/CustomTraceRenderer";
import { createInitialTracingColumns } from "../defaultColumns";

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
// Pin the viewer's zone so the text never depends on the runner's zone.
vi.mock("src/utils/format-time", async (importOriginal) => ({
  ...(await importOriginal()),
  getDisplayTimeZone: vi.fn(() => "UTC"),
}));

beforeEach(() => vi.mocked(getDisplayTimeZone).mockReturnValue("UTC"));
afterEach(() => vi.unstubAllGlobals());

const lists = [
  { list: "span", Grid: SpanGrid, slot: "primary-spans" },
  { list: "trace", Grid: TraceGrid, slot: "primary-trace" },
];

// The 160px name pin and the 16px page gutters on each side leave the rest of
// the phone for the scrolling columns: 198px at 390px and 168px at 360px.
const PHONE_NAME_PIN = 160;
const PHONE_GUTTERS = 32;
const centreWidth = (viewport) => viewport - PHONE_GUTTERS - PHONE_NAME_PIN;

const renderGrid = (Grid, columns, width) => {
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
      setColumns={vi.fn()}
      setLoading={vi.fn()}
    />,
  );
  return mockGrid.mock.lastCall[0];
};

const timestampOf = ({ columnDefs }) =>
  columnDefs.find((column) => column.field === "start_time");

const columnSets = [
  { source: "default", columns: () => [] },
  {
    source: "configured",
    columns: (slot) => createInitialTracingColumns()[slot],
  },
];

it.each(
  [390, 360].flatMap((viewport) =>
    lists.flatMap((list) =>
      columnSets.map((set) => ({ ...list, ...set, viewport })),
    ),
  ),
)(
  "keeps the $source $list Timestamp column inside the $viewport px phone centre",
  ({ Grid, slot, columns, viewport }) => {
    const timestamp = timestampOf(renderGrid(Grid, columns(slot), viewport));
    expect(timestamp).toBeDefined();
    expect(timestamp.flex).toBe(0);
    expect(timestamp.maxWidth).toBeLessThanOrEqual(centreWidth(viewport));
    expect(timestamp.minWidth).toBe(timestamp.maxWidth);
    expect(timestamp.initialWidth).toBe(timestamp.maxWidth);
    expect(timestamp.resizable).toBe(false);
  },
);

it.each(
  lists.flatMap((list) => columnSets.map((set) => ({ ...list, ...set }))),
)(
  "leaves the $source $list Timestamp column unchanged on desktop",
  ({ Grid, slot, columns }) => {
    const desktop = renderGrid(Grid, columns(slot), 1440);
    const timestamp = timestampOf(desktop);
    expect(timestamp.minWidth).toBe(272);
    expect(timestamp.maxWidth).toBeUndefined();
    expect(timestamp.flex ?? desktop.defaultColDef.flex).toBe(1);
    expect(timestamp.resizable).not.toBe(false);
  },
);

it.each(lists)(
  "restores a saved wide $list Timestamp at the phone width",
  ({ Grid, slot }) => {
    const timestamp = timestampOf(
      renderGrid(Grid, createInitialTracingColumns()[slot], 390),
    );
    const host = document.createElement("div");
    document.body.appendChild(host);
    const api = createGrid(host, {
      // Widths use the production definition, but this is a vanilla grid.
      columnDefs: [{ ...timestamp, headerComponent: undefined }],
      rowData: [],
      loading: false,
      suppressNoRowsOverlay: true,
    });
    try {
      // A width saved on desktop must not reopen the overflow on a phone.
      api.applyColumnState({ state: [{ colId: "start_time", width: 272 }] });
      expect(api.getColumnState()[0].width).toBeLessThanOrEqual(
        centreWidth(360),
      );
    } finally {
      api.destroy();
      host.remove();
    }
  },
);

it.each(lists)(
  "tells the $list cells whether they are on a phone",
  ({ Grid, slot }) => {
    const columns = createInitialTracingColumns()[slot];
    expect(renderGrid(Grid, columns, 390).context.isPhone).toBe(true);
    expect(renderGrid(Grid, columns, 1440).context.isPhone).toBeFalsy();
  },
);

const STARTED = "2026-11-28T19:41:53.000Z";

const renderTimestampCell = (context) =>
  render(
    <CustomTraceRenderer
      colDef={{ context: { sourceColumn: { id: "start_time" } } }}
      value={STARTED}
      data={{ trace_id: "trace-1", span_id: "span-1", project_id: "p-1" }}
      context={context}
    />,
  );

it.each([
  { list: "span", zone: "UTC", date: "Nov 28, 2026", time: "19:41:53 UTC" },
  { list: "trace", zone: "UTC", date: "Nov 28, 2026", time: "19:41:53 UTC" },
  {
    list: "span",
    zone: "Pacific/Chatham",
    date: "Nov 29, 2026",
    time: "09:26:53 GMT+13:45",
  },
  {
    list: "trace",
    zone: "Pacific/Chatham",
    date: "Nov 29, 2026",
    time: "09:26:53 GMT+13:45",
  },
])(
  "shows the whole $list phone time in $zone with the date on its own line",
  ({ list, zone, date, time }) => {
    vi.mocked(getDisplayTimeZone).mockReturnValue(zone);
    const { container } = renderTimestampCell({
      entityType: list,
      isPhone: true,
    });
    const stamp = container.querySelector("time");
    expect(stamp).toHaveAttribute("datetime", STARTED);
    const dateLine = screen.getByText(date);
    const timeLine = screen.getByText(time);
    expect(stamp).toContainElement(dateLine);
    expect(stamp).toContainElement(timeLine);
    expect(dateLine).not.toBe(timeLine);
    // Neither line is cut with an ellipsis; the zone stays readable.
    for (const line of [stamp, dateLine, timeLine]) {
      expect(getComputedStyle(line).textOverflow).not.toBe("ellipsis");
    }
  },
);

it.each(lists)("keeps the single-line $list desktop time", ({ list }) => {
  const { container } = renderTimestampCell({ entityType: list });
  const stamp = container.querySelector("time");
  expect(stamp).toHaveTextContent(/^Nov 28, 2026 19:41:53 UTC$/);
  expect(screen.getByText("Nov 28, 2026 19:41:53 UTC")).toBe(stamp);
});
