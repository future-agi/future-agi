import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "src/utils/test-utils";

// The opt-in Observe auto refresh sends a list event every 10 s
// (ObserveHeader). While the span list answers 503, the span grid lets those
// ticks pass with a growing wait (20 s, 40 s, 80 s, 160 s, capped at 5 min)
// from the second consecutive 503. A manual reload, a Continue search and a
// new query always start over; a successful read restores the 10 s cadence.
// Any other failure never slows the ticks down and never ends a run of 503s.
// Same mocked AG Grid and transport as TraceSpanGrid.source-confirmation.

const {
  getMock,
  gridState,
  resetMetricIds,
  traceGridSetState,
  spanGridSetState,
  drawerStore,
  annotationColumnsMock,
} = vi.hoisted(() => ({
  annotationColumnsMock: vi.fn(() => []),
  getMock: vi.fn(),
  gridState: { api: null, props: null },
  resetMetricIds: vi.fn(),
  traceGridSetState: vi.fn(),
  spanGridSetState: vi.fn(),
  drawerStore: {
    traceDetailDrawerOpen: null,
    setTraceDetailDrawerOpen: vi.fn(),
    setSpanDetailDrawerOpen: vi.fn(),
    setVisibleTraces: vi.fn(),
    setVisibleSpanTraces: vi.fn(),
  },
}));

vi.mock("ag-grid-react", async () => {
  const ReactModule = await import("react");
  const AgGridReact = ReactModule.forwardRef(
    function MockAgGridReact(props, ref) {
      gridState.props = props;
      ReactModule.useImperativeHandle(
        ref,
        () => ({
          get api() {
            return gridState.api;
          },
        }),
        [],
      );
      return <div data-testid="list-grid" />;
    },
  );
  return { AgGridReact };
});
vi.mock("src/styles/clean-data-table.css", () => ({}));
vi.mock("src/hooks/use-ag-theme", () => ({
  useAgThemeWith: () => ({}),
}));
vi.mock("src/utils/axios", () => ({
  readQuery: (...args) => getMock(...args),
  default: { get: (...args) => getMock(...args) },
  endpoints: {
    project: {
      getTracesForObserveProject: () => "/traces/list/",
      getSpansForObserveProject: () => "/spans/list/",
    },
  },
}));
vi.mock("src/utils/utils", () => ({
  getRandomId: () => "column",
  safeParse: (value) => value,
}));
vi.mock("src/routes/hooks", () => ({
  useParams: () => ({ observeId: "project-1" }),
}));
vi.mock("src/routes/hooks/use-url-state", () => ({
  useUrlState: () => ["day", vi.fn(), vi.fn()],
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "viewer" }),
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  PERMISSIONS: { CREATE_EDIT_PROJECT: "edit" },
  RolePermission: { OBSERVABILITY: { edit: { viewer: false } } },
}));
vi.mock("src/utils/constants", () => ({
  APP_CONSTANTS: { AG_GRID_SELECTION_COLUMN: "ag-Grid-SelectionColumn" },
}));
vi.mock(
  "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover",
  () => ({
    default: () => null,
  }),
);
vi.mock("src/sections/project-detail/CompareDrawer/NoRowsOverlay", () => ({
  default: (content) => content,
}));
vi.mock("src/components/run-insights/traces-tab/common", () => ({
  statusBar: {},
}));
vi.mock("src/components/table/utils", () => ({
  isCellValueEmpty: (value) => value == null || value === "",
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: { observeSpanidClicked: "span" },
  trackEvent: vi.fn(),
}));
vi.mock("../../UsersView/common", () => ({
  userTraceRowHeightMapping: { Short: { height: 40 } },
}));
vi.mock("../../../agents/store", () => ({
  useShallowToggleAnnotationsStore: (selector) =>
    selector({ showMetricsIds: [], reset: resetMetricIds }),
}));
vi.mock("../states", () => ({
  useLLMTracingStoreShallow: (selector) => selector(drawerStore),
  useTraceGridStore: { setState: traceGridSetState },
  useSpanGridStore: { setState: spanGridSetState },
}));
vi.mock("../common", () => ({
  AllowedGroups: [],
  FILTER_FOR_HAS_EVAL: {},
  SPAN_DEFAULT_COLUMNS: [],
  TRACE_DEFAULT_COLUMNS: [],
  applyQuickFilters: () => vi.fn(),
  generateAnnotationColumnsForTracing: (...args) =>
    annotationColumnsMock(...args),
  getTraceListColumnDefs: (column) => ({ field: column.id }),
  mergeCellStyle: () => ({}),
  normalizeConfigKeys: (config) => config || [],
  toBackendFilters: (filters) => filters,
}));
vi.mock("../Renderers/common", () => ({
  RENDERER_CONFIG: { nameColumns: [], tagColumns: [] },
}));
vi.mock("../Renderers", () => ({ NameCell: () => null }));
vi.mock("../Renderers/CustomTraceRenderer", () => ({
  default: () => null,
}));
vi.mock("../Renderers/CustomTraceHeaderRenderer", () => ({
  default: () => null,
}));
vi.mock("../Renderers/IPOPTooltipComponent", () => ({
  default: () => null,
}));
vi.mock("../Renderers/IPOPCell", () => ({ default: () => null }));
vi.mock("../LLMTracingTraceDetailDrawer", () => ({ default: () => null }));
vi.mock("../LLMTracingSpanDetailDrawer", () => ({ default: () => null }));

import SpanGrid from "../SpanGrid";
import { LIST_CURSOR_CONTINUATION_LIMIT_ERROR_CODE } from "src/utils/listCursorPagination";
import { OBSERVE_LIST_REFRESH_EVENT } from "../../observeEvents";

// ObserveHeader's auto-refresh period.
const TICK_MS = 10_000;

const SPAN_ROW = {
  span_id: "span-1",
  trace_id: "trace-1",
  project_id: "project-1",
  start_time: "2026-08-08T00:00:00Z",
};

const listResponse = () => ({
  data: {
    status: true,
    result: {
      config: [{ id: "span_name", name: "span_name", is_visible: true }],
      table: [SPAN_ROW],
      metadata: {
        has_more: false,
        next_cursor: null,
        total_rows: 1,
        total_rows_is_lower_bound: false,
        skill_links_exist: true,
      },
      query_complete: true,
      query_status: "complete",
    },
  },
});

// Each rejection is a new object, as the app's axios builds one per response.
const unavailable = () => ({ statusCode: 503 });

// A read that stopped at the cursor continuation limit: a bounded pause that
// shows the Continue search notice, not a failure.
const continuationLimit = () =>
  Object.assign(new Error("continuation limit"), {
    code: LIST_CURSOR_CONTINUATION_LIMIT_ERROR_CODE,
  });

const makeApi = () => ({
  deselectAll: vi.fn(),
  forEachNode: vi.fn(),
  getGui: vi.fn(() => ({ querySelectorAll: vi.fn(() => []) })),
  getRenderedNodes: vi.fn(() => []),
  hideOverlay: vi.fn(),
  paginationGetCurrentPage: vi.fn(() => 0),
  paginationGoToFirstPage: vi.fn(),
  paginationGoToPage: vi.fn(),
  refreshServerSide: vi.fn(),
  retryServerSideLoads: vi.fn(),
  setServerSideSelectionState: vi.fn(),
  showNoRowsOverlay: vi.fn(),
});

let api;
let ticker = null;
// Re-render the mounted grid with some props changed; set by mountGrid.
let rerenderGrid = null;

const makeParams = () => ({
  request: { startRow: 0, endRow: 25, sortModel: [] },
  api,
  success: vi.fn(),
  fail: vi.fn(),
});

const gridProps = () => ({
  columns: [],
  filters: [{ column_id: "created_at" }],
  extraFilters: [],
  metricFilters: [],
  hasEvalFilter: false,
  cellHeight: "Short",
  setColumns: vi.fn(),
  setExtraFilters: vi.fn(),
  setFilterOpen: vi.fn(),
  setFilters: vi.fn(),
  setLoading: vi.fn(),
  pendingCustomColumnsRef: { current: [] },
  canonicalOrderRef: { current: [] },
  canonicalColumnsRef: { current: [] },
});

const mountGrid = async () => {
  // One ref and one props object for the grid's whole life, so a re-render
  // changes only the props a test names.
  const ref = React.createRef();
  const props = gridProps();
  const grid = (overrides = {}) => (
    <SpanGrid ref={ref} {...props} compareType="primary" {...overrides} />
  );
  const { rerender } = render(grid());
  rerenderGrid = (overrides) => rerender(grid(overrides));
  await waitFor(() => expect(gridState.props).not.toBeNull());
  gridState.api = api;
};

// Stand-in for ObserveHeader with auto refresh switched on.
const startAutoRefresh = () => {
  ticker = setInterval(() => {
    window.dispatchEvent(
      new CustomEvent(OBSERVE_LIST_REFRESH_EVENT, {
        detail: { observeId: "project-1" },
      }),
    );
  }, TICK_MS);
};

// AG Grid's read of the first page. The mocked grid does not call getRows
// on refreshServerSide, so each test drives the read itself.
const read = async (outcome) => {
  getMock.mockImplementationOnce(() =>
    outcome === "ok"
      ? Promise.resolve(listResponse())
      : Promise.reject(outcome),
  );
  const params = makeParams();
  let pending;
  act(() => {
    pending = gridState.props.serverSideDatasource.getRows(params);
  });
  await act(async () => {
    await pending;
  });
  return params;
};

const refreshCount = () => api.refreshServerSide.mock.calls.length;

// Advance whole ticks until the grid sends its next refresh; the number of
// ticks that took (10 s each), or null if none went out within `limit`.
const ticksToNextRefresh = (limit = 40) => {
  const before = refreshCount();
  for (let ticks = 1; ticks <= limit; ticks += 1) {
    act(() => {
      vi.advanceTimersByTime(TICK_MS);
    });
    if (refreshCount() > before) return ticks;
  }
  return null;
};

const manualListReload = () =>
  window.dispatchEvent(
    new CustomEvent(OBSERVE_LIST_REFRESH_EVENT, {
      detail: { observeId: "project-1", manual: true },
    }),
  );

const fullReload = () =>
  window.dispatchEvent(
    new CustomEvent("observe-refresh", {
      detail: { observeId: "project-1" },
    }),
  );

describe("span list auto refresh after 503 responses", () => {
  beforeEach(async () => {
    getMock.mockReset();
    gridState.api = null;
    gridState.props = null;
    spanGridSetState.mockReset();
    api = makeApi();
    // Mount on real timers; fake only the clock and the interval afterwards,
    // so the reads' own setTimeout-based deadlines keep running.
    await mountGrid();
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"] });
    vi.setSystemTime(new Date("2026-01-01T00:00:00Z"));
  });

  afterEach(() => {
    if (ticker !== null) clearInterval(ticker);
    ticker = null;
    vi.useRealTimers();
  });

  it("skips ticks from the second 503, then waits 20 s, 40 s, 80 s, 160 s, 5 min", async () => {
    startAutoRefresh();

    await read(unavailable());
    // One 503 keeps the 10 s cadence.
    expect(ticksToNextRefresh()).toBe(1);
    expect(api.refreshServerSide).toHaveBeenLastCalledWith({ purge: false });

    // Ticks of 10 s from each failed read to the next request: 20 s, 40 s,
    // 80 s, 160 s, then the 5 min cap (not 320 s) and the cap again.
    const expectedTicks = [2, 4, 8, 16, 30, 30];
    for (const ticks of expectedTicks) {
      await read(unavailable());
      expect(ticksToNextRefresh()).toBe(ticks);
    }
    expect(api.refreshServerSide).toHaveBeenLastCalledWith({ purge: false });
  });

  it.each([
    ["Reload rows", manualListReload],
    ["Reload data", fullReload],
  ])(
    "a manual %s goes out at once during the wait and restarts the cadence",
    async (_label, reload) => {
      startAutoRefresh();
      await read(unavailable());
      expect(ticksToNextRefresh()).toBe(1);
      await read(unavailable());

      // Inside the 20 s wait: the tick passes without a request.
      const held = refreshCount();
      act(() => {
        vi.advanceTimersByTime(TICK_MS);
      });
      expect(refreshCount()).toBe(held);

      act(() => {
        reload();
      });
      expect(refreshCount()).toBe(held + 1);
      expect(api.refreshServerSide).toHaveBeenLastCalledWith({ purge: false });

      // The reload's own read fails again. Without the reset this would be
      // the third 503 in a row (a 40 s wait); after it, it is the first.
      await read(unavailable());
      expect(ticksToNextRefresh()).toBe(1);
    },
  );

  it("returns to the 10 s cadence after the next successful read", async () => {
    startAutoRefresh();
    await read(unavailable());
    expect(ticksToNextRefresh()).toBe(1);
    await read(unavailable());
    expect(ticksToNextRefresh()).toBe(2);
    await read(unavailable());
    expect(ticksToNextRefresh()).toBe(4);

    const recovered = await read("ok");
    expect(recovered.success).toHaveBeenCalledOnce();
    expect(ticksToNextRefresh()).toBe(1);
    await read("ok");
    expect(ticksToNextRefresh()).toBe(1);

    // A single 503 after the recovery does not hold a tick.
    await read(unavailable());
    expect(ticksToNextRefresh()).toBe(1);
  });

  // Unchanged behaviour: only a 503 slows the timer. Other failures, and a
  // request that got no answer, keep every tick, as before this backoff.
  it.each([
    ["500", () => ({ statusCode: 500 })],
    ["502", () => ({ statusCode: 502 })],
    ["504", () => ({ statusCode: 504 })],
    ["raw 500", () => ({ response: { status: 500 } })],
    ["no answer", () => ({ transportCode: "ERR_NETWORK" })],
  ])(
    "keeps the 10 s cadence after repeated %s failures",
    async (_label, error) => {
      startAutoRefresh();
      for (let attempt = 0; attempt < 4; attempt += 1) {
        const params = await read(error());
        expect(params.fail).toHaveBeenCalled();
        expect(ticksToNextRefresh()).toBe(1);
      }
    },
  );

  it("lets a non-503 failure neither extend nor end a run of 503s", async () => {
    startAutoRefresh();
    await read(unavailable());
    expect(ticksToNextRefresh()).toBe(1);
    await read({ statusCode: 504 });
    expect(ticksToNextRefresh()).toBe(1);
    // Still the second 503 in a row: a 20 s wait.
    await read(unavailable());
    // A proxy error or a dropped connection during the wait keeps it.
    await read({ statusCode: 502 });
    await read({ transportCode: "ERR_NETWORK" });
    expect(ticksToNextRefresh()).toBe(2);
  });

  it("counts a 503 shared by duplicate block requests once", async () => {
    startAutoRefresh();
    let rejectTransport;
    getMock.mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          rejectTransport = reject;
        }),
    );
    const first = makeParams();
    const second = makeParams();
    let reads;
    act(() => {
      reads = [
        gridState.props.serverSideDatasource.getRows(first),
        gridState.props.serverSideDatasource.getRows(second),
      ];
    });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(getMock).toHaveBeenCalledOnce();

    await act(async () => {
      rejectTransport(unavailable());
      await Promise.all(reads);
    });
    expect(first.fail).toHaveBeenCalled();
    expect(second.fail).toHaveBeenCalled();

    // Counted twice, this would be two 503s in a row and a 20 s wait.
    expect(ticksToNextRefresh()).toBe(1);
  });

  // The grid has no timer of its own: every automatic tick is a list event
  // from the Observe header, which this test does not start. The first half
  // only guards against the grid starting to poll by itself; it says nothing
  // about the backoff, which the tests above drive through ticks.
  it("polls nothing by itself, and a manual reload is not held by 503s", async () => {
    act(() => {
      vi.advanceTimersByTime(10 * TICK_MS);
    });
    expect(api.refreshServerSide).not.toHaveBeenCalled();

    // Three 503s in a row: automatic ticks would now wait 40 s. A manual
    // reload with auto refresh off still goes out at once.
    await read(unavailable());
    await read(unavailable());
    await read(unavailable());
    act(() => {
      manualListReload();
    });
    expect(api.refreshServerSide).toHaveBeenCalledOnce();
  });

  it("a Continue search after a paused read starts the cadence over", async () => {
    startAutoRefresh();
    await read(unavailable());
    expect(ticksToNextRefresh()).toBe(1);
    await read(unavailable());
    expect(ticksToNextRefresh()).toBe(2);
    // The third 503 in a row: a 40 s wait is now running.
    await read(unavailable());

    // The next read pauses at the continuation limit, which leaves the
    // backoff alone and offers Continue search.
    const paused = await read(continuationLimit());
    expect(paused.fail).toHaveBeenCalled();
    act(() => {
      screen.getByRole("button", { name: "Continue search" }).click();
    });
    expect(api.retryServerSideLoads).toHaveBeenCalledOnce();

    // Without the reset this would be the fourth 503 in a row (an 80 s
    // wait); after it, it is the first.
    await read(unavailable());
    expect(ticksToNextRefresh()).toBe(1);
  });

  it.each([
    [
      "a filter change",
      () =>
        rerenderGrid({
          filters: [{ column_id: "created_at" }, { column_id: "status" }],
        }),
    ],
    [
      "the grid being disabled and enabled again",
      () => {
        rerenderGrid({ enabled: false });
        rerenderGrid({ enabled: true });
      },
    ],
  ])("starts the cadence over after %s", async (_label, changeQuery) => {
    startAutoRefresh();
    await read(unavailable());
    expect(ticksToNextRefresh()).toBe(1);
    await read(unavailable());
    expect(ticksToNextRefresh()).toBe(2);
    // The third 503 in a row: a 40 s wait is now running.
    await read(unavailable());

    changeQuery();

    // The first 503 for the new query is the first of its own run, not the
    // fourth of the old one (an 80 s wait).
    await read(unavailable());
    expect(ticksToNextRefresh()).toBe(1);
  });

  it("ignores passive observe-list-refresh events when polling is off", async () => {
    startAutoRefresh();
    const before = api.refreshServerSide.mock.calls.length;
    act(() => {
      window.dispatchEvent(
        new CustomEvent(OBSERVE_LIST_REFRESH_EVENT, {
          detail: { observeId: "project-1", passive: true, reason: "interval" },
        }),
      );
    });
    expect(api.refreshServerSide.mock.calls.length).toBe(before);
  });
});

// Span-list rows hold one bare value per annotation label, so the grid asks
// for the span-list column layout (the layout itself is covered in
// annotation-columns.test.js).
describe("span list annotation columns", () => {
  it("builds annotation columns in the span-list layout", async () => {
    annotationColumnsMock.mockClear();
    api = makeApi();
    await mountGrid();
    const label = {
      id: "label-text",
      name: "Reviewer note",
      groupBy: "Annotation Metrics",
      annotationLabelType: "text",
    };

    rerenderGrid({ columns: [label] });

    expect(annotationColumnsMock).toHaveBeenLastCalledWith([label], [], {
      perAnnotator: false,
    });
  });
});
