import React from "react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import { setSkillTracesOverride } from "src/sections/skills/runtime/skillTracesFlag";

const {
  getMock,
  gridState,
  resetMetricIds,
  themeParamReferences,
  traceGridSetState,
  spanGridSetState,
  drawerStore,
} = vi.hoisted(() => ({
  getMock: vi.fn(),
  gridState: { api: null, props: null },
  resetMetricIds: vi.fn(),
  themeParamReferences: [],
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
  useAgThemeWith: (params) => {
    themeParamReferences.push(params);
    return {};
  },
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
vi.mock("../../SessionsView/ReplaySessions/store", () => ({
  useReplaySessionsStoreShallow: (selector) =>
    selector({
      openReplaySessionDrawer: {},
      currentStep: 0,
      validatedSteps: [],
    }),
}));
vi.mock("../../SessionsView/ReplaySessions/configurations", () => ({
  REPLAY_MODULES: { TRACES: "traces" },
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
  generateAnnotationColumnsForTracing: () => [],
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
import TraceGrid from "../TraceGrid";
import * as listCursorPagination from "src/utils/listCursorPagination";
import { paintedGridRowSignature } from "../useCursorGridPagination";
import {
  OBSERVE_LIST_REFRESH_EVENT,
  OBSERVE_PAGE_CHANGED_EVENT,
  resetPassiveListRefreshThrottle,
} from "../../observeEvents";

const listResponse = ({
  rows = [],
  hasMore = false,
  nextCursor = null,
  totalRows = rows.length,
  lowerBound = false,
} = {}) => ({
  data: {
    status: true,
    result: {
      config: [],
      table: rows,
      metadata: {
        has_more: hasMore,
        next_cursor: nextCursor,
        total_rows: totalRows,
        total_rows_is_lower_bound: lowerBound,
      },
      query_complete: !hasMore,
      query_status: hasMore ? "degraded" : "complete",
    },
  },
});

const makeParams = (startRow = 0, endRow = startRow + 25) => {
  let currentPage = Math.floor(startRow / (endRow - startRow));
  let renderedNodes = [];
  let paintedRows = true;
  let paintedSignature = `page-${currentPage + 1}`;
  const api = {
    deselectAll: vi.fn(),
    forEachNode: vi.fn(),
    getGui: vi.fn(() => ({
      querySelectorAll: vi.fn(() =>
        paintedRows
          ? [
              {
                getAttribute: vi.fn(() => "0"),
                textContent: paintedSignature,
              },
            ]
          : [],
      ),
    })),
    getRenderedNodes: vi.fn(() => renderedNodes),
    hideOverlay: vi.fn(),
    paginationGetCurrentPage: vi.fn(() => currentPage),
    paginationGoToFirstPage: vi.fn(),
    paginationGoToPage: vi.fn((nextPage) => {
      currentPage = nextPage;
    }),
    refreshServerSide: vi.fn(),
    retryServerSideLoads: vi.fn(),
    showNoRowsOverlay: vi.fn(),
    setPaintedRows: (nextPaintedRows) => {
      paintedRows = nextPaintedRows;
      if (nextPaintedRows) paintedSignature = `page-${currentPage + 1}`;
    },
    setPaintedText: (text) => {
      paintedRows = true;
      paintedSignature = text;
    },
  };
  return {
    request: { startRow, endRow, sortModel: [] },
    api,
    success: vi.fn(({ rowData = [] }) => {
      renderedNodes = rowData.map((data, index) => ({
        data,
        id: data.span_id ?? data.trace_id ?? String(startRow + index),
      }));
      paintedSignature = `page-${currentPage + 1}`;
    }),
    fail: vi.fn(),
  };
};

const baseProps = () => ({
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
});

const renderGrid = (kind) => {
  const ref = React.createRef();
  const props = baseProps();
  if (kind === "trace") {
    render(<TraceGrid ref={ref} {...props} projectId="project-1" />);
  } else {
    render(<SpanGrid ref={ref} {...props} />);
  }
  return props;
};

const getRows = async (params) => {
  gridState.api = params.api;
  await act(async () => {
    await gridState.props.serverSideDatasource.getRows(params);
  });
};

const selectionApi = () => ({
  deselectAll: vi.fn(),
  forEachNode: vi.fn(),
  getSelectedNodes: vi.fn(() => []),
  getServerSideSelectionState: vi.fn(() => ({
    selectAll: true,
    toggledNodes: ["excluded-row"],
  })),
  hideOverlay: vi.fn(),
  refreshServerSide: vi.fn(),
  retryServerSideLoads: vi.fn(),
  selectAll: vi.fn(),
  setServerSideSelectionState: vi.fn(),
  showNoRowsOverlay: vi.fn(),
});

const renderGridSubject = ({ kind, ref, props, filters }) =>
  kind === "trace" ? (
    <TraceGrid
      ref={ref}
      {...props}
      filters={filters}
      projectId="project-1"
      compareType="primary"
    />
  ) : (
    <SpanGrid ref={ref} {...props} filters={filters} compareType="primary" />
  );

// /dashboard/users/:userId renders LLMTracingView mode="user", which mounts
// these grids with no project (org scope): rows from every project, and the
// same trace id can be listed once per project. The drawers read detail by
// trace id, so the row's project must travel with the click.
const cellClick = (data, colId = "input") => ({
  node: { id: `${data.project_id}:${data.trace_id}` },
  column: { colId, getColId: () => colId },
  data,
});

describe("row click detail pin", () => {
  beforeEach(() => {
    drawerStore.setTraceDetailDrawerOpen.mockClear();
    drawerStore.setSpanDetailDrawerOpen.mockClear();
    drawerStore.setVisibleTraces.mockClear();
    drawerStore.setVisibleSpanTraces.mockClear();
  });

  it("opens trace detail pinned to the clicked row's project", () => {
    const props = baseProps();
    render(<TraceGrid {...props} projectId={null} />);

    act(() => {
      gridState.props.onCellClicked(
        cellClick({ trace_id: "trace-1", project_id: "project-b" }),
      );
    });

    expect(drawerStore.setTraceDetailDrawerOpen).toHaveBeenCalledWith({
      traceId: "trace-1",
      projectId: "project-b",
      filters: props.filters,
    });
  });

  it("asks once more for a trace page the server refused as unavailable", async () => {
    getMock.mockReset();
    render(<TraceGrid {...baseProps()} />);
    const rows = [{ trace_id: "trace-1", project_id: "project-1" }];
    getMock
      .mockRejectedValueOnce({ statusCode: 503 })
      .mockResolvedValueOnce(listResponse({ rows }));
    const params = makeParams();

    await getRows(params);

    expect(getMock).toHaveBeenCalledTimes(2);
    expect(params.success).toHaveBeenCalledWith(
      expect.objectContaining({
        rowData: [expect.objectContaining({ trace_id: "trace-1" })],
      }),
    );
    expect(params.fail).not.toHaveBeenCalled();
  });

  it.each([
    ["any other failure", [500]],
    ["a second refusal", [503, 503]],
  ])("says at once that %s left the page unread", async (_, answers) => {
    getMock.mockReset();
    render(<TraceGrid {...baseProps()} />);
    answers.forEach((statusCode) =>
      getMock.mockRejectedValueOnce({ statusCode }),
    );
    const params = makeParams();

    await getRows(params);

    expect(getMock).toHaveBeenCalledTimes(answers.length);
    expect(params.fail).toHaveBeenCalled();
    expect(params.success).not.toHaveBeenCalled();
  });

  it("publishes each visible trace row with its project for prev/next", async () => {
    render(<TraceGrid {...baseProps()} projectId={null} />);
    const rows = [
      { trace_id: "trace-1", project_id: "project-a" },
      { trace_id: "trace-1", project_id: "project-b" },
    ];
    getMock.mockResolvedValueOnce(listResponse({ rows }));
    const params = makeParams();
    params.api.forEachNode.mockImplementation((visit) =>
      rows.forEach((data) => visit({ data })),
    );

    await getRows(params);

    await waitFor(() =>
      expect(drawerStore.setVisibleTraces).toHaveBeenCalledWith([
        { traceId: "trace-1", projectId: "project-a" },
        { traceId: "trace-1", projectId: "project-b" },
      ]),
    );
  });

  it("opens span detail pinned to the clicked span's project", () => {
    const props = baseProps();
    render(<SpanGrid {...props} />);

    act(() => {
      gridState.props.onCellClicked(
        cellClick({
          trace_id: "trace-1",
          span_id: "span-1",
          project_id: "project-b",
        }),
      );
    });

    expect(drawerStore.setSpanDetailDrawerOpen).toHaveBeenCalledWith(
      expect.objectContaining({
        trace_id: "trace-1",
        span_id: "span-1",
        project_id: "project-b",
      }),
    );
  });

  it.each([
    ["trace", TraceGrid, drawerStore.setTraceDetailDrawerOpen],
    ["span", SpanGrid, drawerStore.setSpanDetailDrawerOpen],
  ])("opens %s detail from the Status cell", (_, Grid, openDrawer) => {
    render(<Grid {...baseProps()} />);

    act(() => {
      gridState.props.onCellClicked(
        cellClick(
          { trace_id: "trace-1", span_id: "span-1", project_id: "project-b" },
          "status",
        ),
      );
    });

    expect(openDrawer).toHaveBeenCalled();
  });
});

// QA F5-dup: on /dashboard/users/:userId the same trace id came back once per
// project (list 200, copies B and A); the trace grid showed one "ERR" row and
// AG Grid warning #205 (duplicate row ids). Drive each grid's own datasource,
// row-id and selection callbacks through a real server-side AG Grid.
describe("user page lists one id held by two projects (real AG Grid)", () => {
  const TRACE = "c3c582b0-627a-427d-832d-1f49655803fd";
  const traceCopies = [
    { trace_id: TRACE, project_id: "project-b", trace_name: "root-B" },
    { trace_id: TRACE, project_id: "project-a", trace_name: "root-A" },
  ];
  let mounted;
  let warn;

  beforeEach(() => {
    getMock.mockReset();
    traceGridSetState.mockClear();
    spanGridSetState.mockClear();
    drawerStore.setVisibleTraces.mockClear();
    drawerStore.setVisibleSpanTraces.mockClear();
    drawerStore.traceDetailDrawerOpen = null;
    warn = vi.spyOn(console, "warn").mockImplementation(() => {});
  });

  afterEach(() => {
    if (mounted) {
      act(() => mounted.api.destroy());
      mounted.host.remove();
      mounted = null;
    }
    warn.mockRestore();
    drawerStore.traceDetailDrawerOpen = null;
  });

  const mountRealGrid = async (subject, rows) => {
    const { createGrid, ModuleRegistry } = await import("ag-grid-community");
    const { AllEnterpriseModule } = await import("ag-grid-enterprise");
    ModuleRegistry.registerModules([AllEnterpriseModule]);
    getMock.mockResolvedValueOnce(listResponse({ rows }));
    render(subject);
    const { props } = gridState;
    const { setLoading } = subject.props;
    const host = document.createElement("div");
    document.body.appendChild(host);
    act(() => {
      const api = createGrid(host, {
        theme: "legacy",
        domLayout: "autoHeight",
        columnDefs: [{ field: "trace_name" }, { field: "span_name" }],
        rowModelType: "serverSide",
        cacheBlockSize: 25,
        maxConcurrentDatasourceRequests: 1,
        suppressServerSideFullWidthLoadingRow: true,
        rowSelection: props.rowSelection,
        getRowId: props.getRowId,
        onSelectionChanged: props.onSelectionChanged,
        serverSideDatasource: props.serverSideDatasource,
      });
      gridState.api = api;
      mounted = { api, host };
    });
    // The page read has settled (success or rejection) once loading drops.
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(setLoading).toHaveBeenLastCalledWith(false));
    return mounted.api;
  };
  const displayedRows = (api) =>
    Array.from(
      { length: api.getDisplayedRowCount() },
      (_, index) => api.getDisplayedRowAtIndex(index)?.data,
    );
  const duplicateRowIdWarnings = () =>
    warn.mock.calls
      .map((args) => args.join(" "))
      .filter((text) => /#205|duplicate row id/i.test(text));
  const lastToggledTraces = () =>
    traceGridSetState.mock.calls
      .map(([state]) => state)
      .filter((state) => "toggledNodes" in state)
      .at(-1);

  it("shows both project copies of a trace id and keeps each selectable", async () => {
    const api = await mountRealGrid(
      <TraceGrid {...baseProps()} projectId={null} />,
      traceCopies,
    );

    expect(duplicateRowIdWarnings()).toEqual([]);
    expect(displayedRows(api)).toEqual(traceCopies);
    expect(mounted.host.textContent).not.toContain("ERR");
    // Prev/next walks every copy with its own project.
    await waitFor(() =>
      expect(drawerStore.setVisibleTraces).toHaveBeenLastCalledWith([
        { traceId: TRACE, projectId: "project-b" },
        { traceId: TRACE, projectId: "project-a" },
      ]),
    );

    act(() => api.getDisplayedRowAtIndex(1).setSelected(true));
    await waitFor(() =>
      expect(lastToggledTraces()?.toggledNodes).toHaveLength(1),
    );
    expect(api.getDisplayedRowAtIndex(0).isSelected()).toBe(false);

    act(() => api.getDisplayedRowAtIndex(0).setSelected(true));
    await waitFor(() =>
      expect(lastToggledTraces()?.toggledNodes).toHaveLength(2),
    );
    const { toggledNodes } = lastToggledTraces();
    expect(new Set(toggledNodes).size).toBe(2);
  });

  it("keeps bare trace-id row ids on a project-pinned grid", async () => {
    const rows = [
      { trace_id: "trace-1", project_id: "project-1", trace_name: "one" },
      { trace_id: "trace-2", project_id: "project-1", trace_name: "two" },
    ];
    const api = await mountRealGrid(
      <TraceGrid {...baseProps()} projectId="project-1" />,
      rows,
    );

    expect(displayedRows(api)).toEqual(rows);
    act(() => {
      api.getDisplayedRowAtIndex(0).setSelected(true);
      api.getDisplayedRowAtIndex(1).setSelected(true);
    });
    await waitFor(() =>
      expect(lastToggledTraces()).toEqual({
        toggledNodes: ["trace-1", "trace-2"],
        selectAll: false,
      }),
    );
  });

  it("highlights only the copy whose project the open drawer is pinned to", () => {
    drawerStore.traceDetailDrawerOpen = {
      traceId: TRACE,
      projectId: "project-a",
    };
    render(<TraceGrid {...baseProps()} projectId={null} />);
    const style = (data) => gridState.props.getRowStyle({ data });

    expect(style(traceCopies[0])).toBeNull();
    expect(style(traceCopies[1])).toEqual({
      // Design system: the open row takes the theme's selected-row tint.
      backgroundColor: palette("light").action.selected,
    });
  });

  it("shows both project copies of a span (its row id already carries the project)", async () => {
    const span = {
      trace_id: TRACE,
      span_id: "864c01fe652964dd",
      start_time: "2026-09-25T07:00:00.000000Z",
    };
    const spanCopies = [
      { ...span, project_id: "project-b", span_name: "child-B" },
      { ...span, project_id: "project-a", span_name: "child-A" },
    ];
    const api = await mountRealGrid(<SpanGrid {...baseProps()} />, spanCopies);

    expect(displayedRows(api)).toEqual(spanCopies);
    expect(duplicateRowIdWarnings()).toEqual([]);
  });
});

describe.each(["trace", "span"])("%s grid theme retention", (kind) => {
  beforeEach(() => {
    themeParamReferences.length = 0;
  });

  it("reuses one AG Grid theme parameter object across rerenders", () => {
    const ref = React.createRef();
    const props = baseProps();
    const filters = [{ column_id: "created_at" }];
    const subject = renderGridSubject({ kind, ref, props, filters });
    const { rerender } = render(subject);
    const firstParams = themeParamReferences.at(-1);

    rerender(renderGridSubject({ kind, ref, props, filters }));

    expect(firstParams).toBeDefined();
    expect(themeParamReferences.at(-1)).toBe(firstParams);
  });

  const themedSubject = (subject, { color = "#123456", weight = 500, spacing = 8 } = {}) => (
    <ThemeProvider
      theme={createTheme({
        // Start from the app palette: the grids read palette.border.subtle.
        palette: {
          ...palette("light"),
          text: { ...palette("light").text, primary: color },
        },
        typography: { fontWeightMedium: weight },
        spacing,
      })}
    >
      {subject}
    </ThemeProvider>
  );

  it("retains parameter identity when only unrelated theme values change", () => {
    const subject = renderGridSubject({
      kind,
      ref: React.createRef(),
      props: baseProps(),
      filters: [],
    });
    const { rerender } = render(themedSubject(subject));
    const firstParams = themeParamReferences.at(-1);

    rerender(themedSubject(subject, { spacing: 10 }));

    expect(themeParamReferences.at(-1)).toBe(firstParams);
  });

  it("updates the parameter object when the header text color changes", () => {
    const subject = renderGridSubject({
      kind,
      ref: React.createRef(),
      props: baseProps(),
      filters: [],
    });
    const { rerender } = render(themedSubject(subject));
    const firstParams = themeParamReferences.at(-1);

    rerender(themedSubject(subject, { color: "#abcdef" }));

    expect(themeParamReferences.at(-1)).not.toBe(firstParams);
    expect(themeParamReferences.at(-1).headerTextColor).toBe("#abcdef");
  });

  it("tracks font weight only for the span grid's theme-derived header", () => {
    const subject = renderGridSubject({
      kind,
      ref: React.createRef(),
      props: baseProps(),
      filters: [],
    });
    const { rerender } = render(themedSubject(subject));
    const firstParams = themeParamReferences.at(-1);

    rerender(themedSubject(subject, { weight: 600 }));

    if (kind === "span") {
      expect(themeParamReferences.at(-1)).not.toBe(firstParams);
      expect(themeParamReferences.at(-1).headerFontWeight).toBe(600);
    } else {
      expect(themeParamReferences.at(-1)).toBe(firstParams);
      expect(themeParamReferences.at(-1).headerFontWeight).toBe(500);
    }
  });
});

describe("painted grid row detection", () => {
  it("uses the owning grid element when AG Grid does not expose getGui", () => {
    const gridElement = document.createElement("div");
    gridElement.innerHTML = `
      <div class="ag-center-cols-container">
        <div class="ag-row" row-index="0" row-id="trace-1">Trace one</div>
      </div>
    `;

    expect(paintedGridRowSignature({}, { current: gridElement })).toContain(
      "trace-1:Trace one",
    );

    gridElement.querySelector(".ag-row").textContent = "   ";
    expect(paintedGridRowSignature({}, { current: gridElement })).toBeNull();
  });

  it("prefers the visible owning grid over a stale AG Grid GUI", () => {
    const staleGridElement = document.createElement("div");
    staleGridElement.innerHTML = `
      <div class="ag-center-cols-container">
        <div class="ag-row" row-index="0" row-id="trace-old">Old page</div>
      </div>
    `;
    const visibleGridElement = document.createElement("div");
    visibleGridElement.innerHTML = `
      <div class="ag-center-cols-container">
        <div class="ag-row" row-index="0" row-id="trace-new">   </div>
      </div>
    `;
    const api = { getGui: vi.fn(() => staleGridElement) };

    expect(
      paintedGridRowSignature(api, { current: visibleGridElement }),
    ).toBeNull();
    expect(api.getGui).not.toHaveBeenCalled();

    visibleGridElement.querySelector(".ag-row").textContent = "New page";
    expect(
      paintedGridRowSignature(api, { current: visibleGridElement }),
    ).toContain("trace-new:New page");
  });
});

describe.each(["trace", "span"])("%s grid explicit pagination", (kind) => {
  beforeEach(() => {
    getMock.mockReset();
    gridState.api = null;
    gridState.props = null;
    resetMetricIds.mockReset();
  });

  it("loads 25 rows by default and advances only from page controls", async () => {
    const pageChanged = vi.fn();
    window.addEventListener(OBSERVE_PAGE_CHANGED_EVENT, pageChanged, {
      once: true,
    });
    const rows = Array.from({ length: 25 }, (_, index) =>
      kind === "trace"
        ? { trace_id: `trace-${index}`, project_id: "project-1" }
        : {
            span_id: `span-${index}`,
            trace_id: `trace-${index}`,
            project_id: "project-1",
            start_time: `2026-08-08T00:00:${String(index).padStart(2, "0")}Z`,
          },
    );
    getMock.mockResolvedValueOnce(
      listResponse({
        rows,
        hasMore: true,
        nextCursor: "page-2",
        totalRows: 26,
        lowerBound: true,
      }),
    );
    const finalRows = rows.slice(0, 3).map((row, index) => ({
      ...row,
      ...(kind === "trace"
        ? { trace_id: `trace-final-${index}` }
        : { span_id: `span-final-${index}` }),
    }));
    getMock.mockResolvedValueOnce(listResponse({ rows: finalRows }));

    renderGrid(kind);
    await waitFor(() => expect(gridState.props).not.toBeNull());

    expect(gridState.props.pagination).toBe(true);
    expect(gridState.props.paginationPageSize).toBe(25);
    expect(gridState.props.cacheBlockSize).toBe(25);
    expect(gridState.props.suppressPaginationPanel).toBe(true);
    expect(gridState.props.onPaginationChanged).toBeUndefined();
    expect(screen.getByLabelText("Rows per page")).toHaveTextContent("25");

    const params = makeParams();
    gridState.api = params.api;
    await getRows(params);

    expect(getMock).toHaveBeenCalledTimes(1);
    expect(getMock.mock.calls[0][1].params.page_size).toBe(25);
    expect(params.success).toHaveBeenCalledWith({
      rowData: rows,
      rowCount: 26,
    });

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Go to page 2" }),
      ).toBeEnabled(),
    );
    await userEvent.click(screen.getByRole("button", { name: "Go to page 2" }));
    expect(params.api.paginationGoToPage).toHaveBeenCalledWith(1);
    expect(pageChanged).toHaveBeenCalledOnce();
    expect(pageChanged.mock.calls[0][0].detail).toEqual({ page: 2 });
    params.api.refreshServerSide.mockClear();
    act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));
    expect(params.api.refreshServerSide).not.toHaveBeenCalled();
    expect(screen.getByRole("status")).toHaveTextContent("Loading page…");
    expect(
      screen.getByRole("button", { name: "Go to page 2" }),
    ).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("button", { name: "Go to page 2" })).toBeDisabled();
    // The page button itself does not prefetch; AG Grid requests page two only
    // after performing the explicit pagination transition.
    expect(getMock).toHaveBeenCalledTimes(1);

    const finalPageParams = makeParams(25, 50);
    await getRows(finalPageParams);

    expect(getMock).toHaveBeenCalledTimes(2);
    expect(finalPageParams.success).toHaveBeenCalledWith({
      rowData: finalRows,
      rowCount: 28,
    });
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Go to page 2" }),
      ).toHaveAttribute("aria-current", "page"),
    );
    await waitFor(() =>
      expect(screen.queryByText("Loading page…")).not.toBeInTheDocument(),
    );

    await userEvent.click(
      screen.getByRole("button", { name: "Previous page" }),
    );
    expect(finalPageParams.api.paginationGoToPage).toHaveBeenCalledWith(0);
    expect(screen.getByRole("status")).toHaveTextContent("Loading page…");
    expect(getMock).toHaveBeenCalledTimes(2);

    // Returning to a cached page does not invoke the datasource again. The
    // transition still settles from the actual rendered row swap.
    finalPageParams.api.getRenderedNodes.mockReturnValue(
      rows.map((data) => ({
        data,
        id: data.span_id ?? data.trace_id,
      })),
    );
    finalPageParams.api.setPaintedRows(true);
    await waitFor(() =>
      expect(screen.queryByText("Loading page…")).not.toBeInTheDocument(),
    );
  });

  it("shows a loading state while an explicitly requested page is pending", async () => {
    const firstPageRows = Array.from({ length: 25 }, (_, index) =>
      kind === "trace"
        ? { trace_id: `trace-${index}`, project_id: "project-1" }
        : {
            span_id: `span-${index}`,
            trace_id: `trace-${index}`,
            project_id: "project-1",
            start_time: `2026-08-08T00:00:${String(index).padStart(2, "0")}Z`,
          },
    );
    let resolveSecondPage;
    getMock
      .mockResolvedValueOnce(
        listResponse({
          rows: firstPageRows,
          hasMore: true,
          nextCursor: "page-2",
          totalRows: 26,
          lowerBound: true,
        }),
      )
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveSecondPage = resolve;
          }),
      );

    renderGrid(kind);
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const firstPage = makeParams();
    await getRows(firstPage);
    await userEvent.click(screen.getByRole("button", { name: "Go to page 2" }));
    expect(screen.getByRole("status")).toHaveTextContent("Loading page…");
    expect(screen.getByRole("button", { name: "Go to page 2" })).toBeDisabled();

    const secondPage = makeParams(25, 50);
    gridState.api = secondPage.api;
    let pendingRead;
    await act(async () => {
      pendingRead = gridState.props.serverSideDatasource.getRows(secondPage);
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(screen.getByRole("status")).toHaveTextContent("Loading page…");
      expect(gridState.props.loading).toBe(false);
    });
    expect(screen.getByRole("button", { name: "Go to page 2" })).toBeDisabled();

    const renderedSecondPageRow =
      kind === "trace"
        ? { trace_id: "trace-page-2", project_id: "project-1" }
        : {
            span_id: "span-page-2",
            trace_id: "trace-page-2",
            project_id: "project-1",
            start_time: "2026-08-08T00:01:00Z",
          };
    // AG Grid may expose speculative target RowNodes before the datasource
    // promise settles. That model state must not dismiss the visible loader.
    secondPage.api.getRenderedNodes.mockReturnValue([
      {
        id: renderedSecondPageRow.span_id ?? renderedSecondPageRow.trace_id,
        data: renderedSecondPageRow,
      },
    ]);
    secondPage.api.setPaintedRows(true);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(screen.getByRole("status")).toHaveTextContent("Loading page…");

    // Model the real AG Grid handoff: the API response can settle before its
    // target row nodes replace the previous page in the viewport.
    secondPage.success.mockImplementation(() => {});
    secondPage.api.setPaintedRows(false);
    resolveSecondPage(listResponse({ rows: [renderedSecondPageRow] }));
    await act(async () => pendingRead);

    expect(screen.getByRole("status")).toHaveTextContent("Loading page…");
    expect(gridState.props.loading).toBe(false);

    secondPage.api.getRenderedNodes.mockReturnValue([
      {
        id: renderedSecondPageRow.span_id ?? renderedSecondPageRow.trace_id,
        data: renderedSecondPageRow,
      },
    ]);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(screen.getByRole("status")).toHaveTextContent("Loading page…");

    // AG Grid briefly retains row shells whose cells have been cleared. Empty
    // shells are not a painted target page and must not dismiss the loader.
    secondPage.api.setPaintedText("   ");
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(screen.getByRole("status")).toHaveTextContent("Loading page…");

    secondPage.api.setPaintedRows(true);
    await waitFor(() => {
      expect(screen.queryByText("Loading page…")).not.toBeInTheDocument();
      expect(gridState.props.loading).toBe(false);
    });
  });

  it("reloads rows from page 2 on a manual list-only reload", async () => {
    const rows = Array.from({ length: 25 }, (_, index) =>
      kind === "trace"
        ? { trace_id: `trace-${index}`, project_id: "project-1" }
        : {
            span_id: `span-${index}`,
            trace_id: `trace-${index}`,
            project_id: "project-1",
            start_time: `2026-08-08T00:00:${String(index).padStart(2, "0")}Z`,
          },
    );
    getMock
      .mockResolvedValueOnce(
        listResponse({
          rows,
          hasMore: true,
          nextCursor: "page-2",
          totalRows: 26,
          lowerBound: true,
        }),
      )
      .mockResolvedValueOnce(
        listResponse({
          rows: [
            kind === "trace"
              ? { trace_id: "trace-page-2", project_id: "project-1" }
              : {
                  span_id: "span-page-2",
                  trace_id: "trace-page-2",
                  project_id: "project-1",
                  start_time: "2026-08-08T00:01:00Z",
                },
          ],
        }),
      )
      .mockResolvedValueOnce(listResponse({ rows }));

    renderGrid(kind);
    await waitFor(() => expect(gridState.props).not.toBeNull());
    await getRows(makeParams());
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Go to page 2" }),
      ).toBeEnabled(),
    );
    await userEvent.click(screen.getByRole("button", { name: "Go to page 2" }));
    const secondPage = makeParams(25, 50);
    await getRows(secondPage);
    expect(getMock.mock.calls[1][1].params.cursor).toBe("page-2");

    // The 10-second auto refresh still leaves page 2 alone.
    secondPage.api.refreshServerSide.mockClear();
    act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));
    expect(secondPage.api.refreshServerSide).not.toHaveBeenCalled();

    // "Reload rows" (LLMTracingView.refreshAll with listOnly) resets the
    // cursor state and re-reads from page 1.
    act(() =>
      window.dispatchEvent(
        new CustomEvent(OBSERVE_LIST_REFRESH_EVENT, {
          detail: { observeId: "project-1", manual: true },
        }),
      ),
    );
    expect(secondPage.api.refreshServerSide).toHaveBeenCalledWith({
      purge: false,
    });
    expect(secondPage.api.paginationGoToFirstPage).toHaveBeenCalled();
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Go to page 1" }),
      ).toHaveAttribute("aria-current", "page"),
    );

    const reloadedFirstPage = makeParams();
    await getRows(reloadedFirstPage);
    expect(getMock).toHaveBeenCalledTimes(3);
    expect(reloadedFirstPage.success).toHaveBeenCalledWith({
      rowData: rows,
      rowCount: 25,
    });
  });

  it("returns to page 1 without the old cursor when the date filter changes on page 3", async () => {
    const pageRows = (pageIndex) =>
      Array.from({ length: 25 }, (_, index) => {
        const n = pageIndex * 25 + index;
        return kind === "trace"
          ? { trace_id: `trace-${n}`, project_id: "project-1" }
          : {
              span_id: `span-${n}`,
              trace_id: `trace-${n}`,
              project_id: "project-1",
              start_time: `2026-08-08T00:${String(Math.floor(n / 60)).padStart(2, "0")}:${String(n % 60).padStart(2, "0")}Z`,
            };
      });
    getMock
      .mockResolvedValueOnce(
        listResponse({
          rows: pageRows(0),
          hasMore: true,
          nextCursor: "page-2",
          totalRows: 76,
          lowerBound: true,
        }),
      )
      .mockResolvedValueOnce(
        listResponse({
          rows: pageRows(1),
          hasMore: true,
          nextCursor: "page-3",
          totalRows: 76,
          lowerBound: true,
        }),
      )
      .mockResolvedValueOnce(
        listResponse({
          rows: pageRows(2),
          hasMore: true,
          nextCursor: "page-4",
          totalRows: 76,
          lowerBound: true,
        }),
      )
      .mockResolvedValueOnce(listResponse({ rows: pageRows(0) }));

    const ref = React.createRef();
    const props = baseProps();
    const twelveMonths = [
      {
        column_id: "created_at",
        filter_config: {
          filter_type: "datetime",
          filter_op: "between",
          filter_value: ["2025-12-06", "2026-12-06"],
        },
      },
    ];
    const thirtyDays = [
      {
        column_id: "created_at",
        filter_config: {
          filter_type: "datetime",
          filter_op: "between",
          filter_value: ["2026-11-06", "2026-12-06"],
        },
      },
    ];
    const view = render(
      renderGridSubject({ kind, ref, props, filters: twelveMonths }),
    );
    await waitFor(() => expect(gridState.props).not.toBeNull());
    const firstDataSource = gridState.props.serverSideDatasource;
    await getRows(makeParams());

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Go to page 2" }),
      ).toBeEnabled(),
    );
    await userEvent.click(screen.getByRole("button", { name: "Go to page 2" }));
    await getRows(makeParams(25, 50));
    expect(getMock.mock.calls[1][1].params.cursor).toBe("page-2");

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Go to page 3" }),
      ).toBeEnabled(),
    );
    await userEvent.click(screen.getByRole("button", { name: "Go to page 3" }));
    const thirdPage = makeParams(50, 75);
    await getRows(thirdPage);
    expect(getMock.mock.calls[2][1].params.cursor).toBe("page-3");
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Go to page 3" }),
      ).toHaveAttribute("aria-current", "page"),
    );

    // Replacing the date range is a new query: the pager and the grid both go
    // back to page 1, and the new datasource reads its first page without the
    // cursor that belonged to the old range's page 3.
    view.rerender(renderGridSubject({ kind, ref, props, filters: thirtyDays }));
    await waitFor(() =>
      expect(gridState.props.serverSideDatasource).not.toBe(firstDataSource),
    );
    expect(thirdPage.api.paginationGoToFirstPage).toHaveBeenCalled();
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Go to page 1" }),
      ).toHaveAttribute("aria-current", "page"),
    );

    const resetFirstPage = makeParams(0, 25);
    await getRows(resetFirstPage);
    expect(getMock).toHaveBeenCalledTimes(4);
    const resetParams = getMock.mock.calls[3][1].params;
    expect(resetParams).toEqual(expect.objectContaining({ page_number: 0 }));
    expect(resetParams).not.toHaveProperty("cursor");
    expect(JSON.parse(resetParams.filters)).toEqual(thirtyDays);
    expect(resetFirstPage.success).toHaveBeenCalledWith(
      expect.objectContaining({ rowData: pageRows(0) }),
    );
  });

  it("offers a bounded page-size selector and resets to 50 rows", async () => {
    getMock.mockResolvedValueOnce(listResponse({ rows: [] }));
    renderGrid(kind);
    await waitFor(() => expect(gridState.props).not.toBeNull());
    await getRows(makeParams());

    await userEvent.click(screen.getByRole("combobox"));
    await userEvent.click(screen.getByRole("option", { name: "50" }));

    await waitFor(() => {
      expect(gridState.props.paginationPageSize).toBe(50);
      expect(gridState.props.cacheBlockSize).toBe(50);
    });
    // The selector remounts the grid at page one; the mocked grid does not
    // auto-request, so no request beyond the settled 25-row page is made here.
    expect(getMock).toHaveBeenCalledTimes(1);
  });
});

describe.each([
  { kind: "trace", storeSetState: traceGridSetState },
  { kind: "span", storeSetState: spanGridSetState },
])("$kind grid query-bound selection", ({ kind, storeSetState }) => {
  beforeEach(() => {
    getMock.mockReset();
    gridState.api = null;
    gridState.props = null;
    resetMetricIds.mockReset();
    traceGridSetState.mockReset();
    spanGridSetState.mockReset();
  });

  it("clears select-all exclusions when the list query changes", async () => {
    const ref = React.createRef();
    const props = baseProps();
    const filtersA = [
      {
        column_id: "status",
        filter_config: { filter_op: "equals", filter_value: "error" },
      },
    ];
    const filtersB = [
      {
        column_id: "status",
        filter_config: { filter_op: "equals", filter_value: "ok" },
      },
    ];
    const api = selectionApi();
    const view = render(
      renderGridSubject({ kind, ref, props, filters: filtersA }),
    );
    await waitFor(() => expect(gridState.props).not.toBeNull());
    gridState.api = api;

    act(() => {
      gridState.props.onColumnHeaderClicked({
        api,
        column: { colId: "ag-Grid-SelectionColumn" },
      });
      gridState.props.onSelectionChanged({ api });
    });
    expect(api.selectAll).toHaveBeenCalledOnce();
    expect(storeSetState).toHaveBeenLastCalledWith({
      toggledNodes: ["excluded-row"],
      selectAll: true,
    });

    storeSetState.mockClear();
    view.rerender(renderGridSubject({ kind, ref, props, filters: filtersB }));

    await waitFor(() => expect(api.deselectAll).toHaveBeenCalledOnce());
    expect(api.setServerSideSelectionState).toHaveBeenCalledWith({
      selectAll: false,
      toggledNodes: [],
    });
    expect(storeSetState).toHaveBeenCalledWith({
      selectAll: false,
      toggledNodes: [],
    });

    api.selectAll.mockClear();
    act(() => {
      gridState.props.onColumnHeaderClicked({
        api,
        column: { colId: "ag-Grid-SelectionColumn" },
      });
    });
    expect(api.selectAll).toHaveBeenCalledOnce();
  });

  it("re-arms the first header checkbox click after observe-reset-selection clears page select-all", async () => {
    const ref = React.createRef();
    const props = baseProps();
    const api = selectionApi();
    render(renderGridSubject({ kind, ref, props, filters: props.filters }));
    await waitFor(() => expect(gridState.props).not.toBeNull());
    gridState.api = api;

    act(() => {
      gridState.props.onColumnHeaderClicked({
        api,
        column: { colId: "ag-Grid-SelectionColumn" },
      });
      gridState.props.onSelectionChanged({ api });
    });
    expect(api.selectAll).toHaveBeenCalledOnce();

    storeSetState.mockClear();
    act(() => {
      window.dispatchEvent(new CustomEvent("observe-reset-selection"));
    });
    expect(api.deselectAll).toHaveBeenCalledOnce();
    expect(api.setServerSideSelectionState).toHaveBeenCalledWith({
      selectAll: false,
      toggledNodes: [],
    });
    expect(storeSetState).toHaveBeenCalledWith({
      selectAll: false,
      toggledNodes: [],
    });

    api.selectAll.mockClear();
    api.deselectAll.mockClear();
    act(() => {
      gridState.props.onColumnHeaderClicked({
        api,
        column: { colId: "ag-Grid-SelectionColumn" },
      });
    });
    expect(api.selectAll).toHaveBeenCalledOnce();
    expect(api.deselectAll).not.toHaveBeenCalled();
  });

  it("preserves selection while the same query advances its cursor", async () => {
    const rows = Array.from({ length: 25 }, (_, index) =>
      kind === "trace"
        ? {
            trace_id: `trace-${index}`,
            project_id: "project-1",
          }
        : {
            span_id: `span-${index}`,
            trace_id: `trace-${index}`,
            project_id: "project-1",
            start_time: `2026-08-08T00:00:${String(index).padStart(2, "0")}Z`,
          },
    );
    const nextRow =
      kind === "trace"
        ? { trace_id: "trace-25", project_id: "project-1" }
        : {
            span_id: "span-25",
            trace_id: "trace-25",
            project_id: "project-1",
            start_time: "2026-08-08T00:00:25Z",
          };
    getMock
      .mockResolvedValueOnce(
        listResponse({
          rows,
          hasMore: true,
          nextCursor: "same-query-page-2",
          totalRows: 26,
          lowerBound: true,
        }),
      )
      .mockResolvedValueOnce(listResponse({ rows: [nextRow], totalRows: 26 }));

    const ref = React.createRef();
    const props = baseProps();
    render(renderGridSubject({ kind, ref, props, filters: props.filters }));
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const api = selectionApi();
    gridState.api = api;
    act(() => gridState.props.onSelectionChanged({ api }));
    storeSetState.mockClear();

    const firstPage = makeParams(0, 25);
    firstPage.api = api;
    await getRows(firstPage);
    // Cursor pages are sequential. Settling page one must not issue an eager
    // page-two request while the grid is idle.
    expect(getMock).toHaveBeenCalledTimes(1);

    const secondPage = makeParams(25, 50);
    secondPage.api = api;
    await getRows(secondPage);

    expect(getMock).toHaveBeenCalledTimes(2);
    expect(getMock.mock.calls[1][1].params).toEqual(
      expect.objectContaining({
        cursor: "same-query-page-2",
        cursor_mode: true,
      }),
    );
    expect(api.deselectAll).not.toHaveBeenCalled();
    expect(api.setServerSideSelectionState).not.toHaveBeenCalled();
    expect(storeSetState).not.toHaveBeenCalledWith({
      selectAll: false,
      toggledNodes: [],
    });
  });
});

describe.each([
  {
    kind: "trace",
    endpoint: "/traces/list/",
    row: { trace_id: "trace-88", project_id: "project-1" },
    emptyText: "No traces found",
  },
  {
    kind: "span",
    endpoint: "/spans/list/",
    row: {
      span_id: "span-88",
      trace_id: "trace-88",
      project_id: "project-1",
      start_time: "2026-08-08T00:00:00Z",
    },
    emptyText: "No spans found",
  },
])("$kind grid cursor continuation", ({ kind, endpoint, row, emptyText }) => {
  beforeEach(() => {
    getMock.mockReset();
    gridState.api = null;
    gridState.props = null;
    resetMetricIds.mockReset();
  });

  it("shares simultaneous reads for one block and stays idle after settlement", async () => {
    const rows = Array.from({ length: 25 }, (_, index) =>
      kind === "trace"
        ? { trace_id: `trace-${index}`, project_id: "project-1" }
        : {
            span_id: `span-${index}`,
            trace_id: `trace-${index}`,
            project_id: "project-1",
            start_time: `2026-08-08T00:00:${String(index).padStart(2, "0")}Z`,
          },
    );
    let resolveResponse;
    getMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveResponse = resolve;
        }),
    );

    renderGrid(kind);
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const first = makeParams();
    const duplicate = makeParams();
    let firstRead;
    let duplicateRead;
    act(() => {
      firstRead = gridState.props.serverSideDatasource.getRows(first);
      duplicateRead = gridState.props.serverSideDatasource.getRows(duplicate);
    });

    await waitFor(() => expect(resolveResponse).toBeTypeOf("function"));
    expect(getMock).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveResponse(
        listResponse({
          rows,
          hasMore: true,
          nextCursor: "next-block",
          totalRows: 26,
          lowerBound: true,
        }),
      );
      await Promise.all([firstRead, duplicateRead]);
    });

    expect(first.success).toHaveBeenCalledOnce();
    expect(duplicate.success).toHaveBeenCalledOnce();
    expect(first.fail).not.toHaveBeenCalled();
    expect(duplicate.fail).not.toHaveBeenCalled();
    // No eager cursor prefetch means an idle grid cannot start a request loop.
    expect(getMock).toHaveBeenCalledTimes(1);
    expect(gridState.props.maxConcurrentDatasourceRequests).toBe(1);
    expect(gridState.props.maxBlocksInCache).toBe(5);
  });

  it("drops a response after its grid is destroyed", async () => {
    let resolveResponse;
    getMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveResponse = resolve;
        }),
    );

    renderGrid(kind);
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const params = makeParams();
    let destroyed = false;
    params.api.isDestroyed = () => destroyed;
    const read = gridState.props.serverSideDatasource.getRows(params);
    await waitFor(() => expect(resolveResponse).toBeTypeOf("function"));

    destroyed = true;
    await act(async () => {
      resolveResponse(listResponse({ rows: [row] }));
      await read;
    });

    expect(params.success).not.toHaveBeenCalled();
    expect(params.fail).toHaveBeenCalledOnce();
    expect(params.api.forEachNode).not.toHaveBeenCalled();
  });

  it("pauses neutrally and resumes the retained checkpoint after one click", async () => {
    Array.from({ length: 13 }, (_, index) =>
      listResponse({
        hasMore: true,
        nextCursor: `checkpoint-${index}`,
        lowerBound: true,
      }),
    ).forEach((response) => getMock.mockResolvedValueOnce(response));
    getMock.mockResolvedValueOnce(listResponse({ rows: [row] }));

    renderGrid(kind);
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const boundedRound = makeParams();
    await getRows(boundedRound);

    expect(getMock).toHaveBeenCalledTimes(13);
    expect(getMock.mock.calls.every(([url]) => url === endpoint)).toBe(true);
    expect(boundedRound.success).not.toHaveBeenCalled();
    expect(boundedRound.fail).toHaveBeenCalledOnce();
    expect(boundedRound.api.showNoRowsOverlay).not.toHaveBeenCalled();
    expect(boundedRound.api.retryServerSideLoads).not.toHaveBeenCalled();
    expect(boundedRound.api.refreshServerSide).not.toHaveBeenCalled();
    expect(gridState.props.className).toContain("ag-grid-cursor-paused");
    expect(gridState.props.noRowsOverlayComponent()).toBeNull();
    expect(screen.queryByText(emptyText)).not.toBeInTheDocument();
    expect(screen.queryByText("ERR")).not.toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Preparing exact results. Refresh or retry to continue.",
    );

    await userEvent.click(
      screen.getByRole("button", { name: "Continue search" }),
    );

    expect(boundedRound.api.retryServerSideLoads).toHaveBeenCalledOnce();
    expect(boundedRound.api.refreshServerSide).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("button", { name: "Continue search" }),
    ).not.toBeInTheDocument();
    expect(gridState.props.className).not.toContain("ag-grid-cursor-paused");

    const resumedRound = makeParams();
    await getRows(resumedRound);

    expect(getMock.mock.calls[13][1].params).toEqual(
      expect.objectContaining({
        cursor_mode: true,
        cursor: "checkpoint-12",
        page_size: 25,
      }),
    );
    expect(getMock.mock.calls[13][1].params).not.toHaveProperty("page_number");
    expect(resumedRound.success).toHaveBeenCalledWith({
      rowData: [row],
      rowCount: 1,
    });
    expect(resumedRound.api.refreshServerSide).not.toHaveBeenCalled();
  });

  it("keeps a paused search's checkpoint through idle, focus and tab-return refreshes", async () => {
    Array.from({ length: 13 }, (_, index) =>
      listResponse({
        hasMore: true,
        nextCursor: `checkpoint-${index}`,
        lowerBound: true,
      }),
    ).forEach((response) => getMock.mockResolvedValueOnce(response));
    getMock.mockResolvedValueOnce(listResponse({ rows: [row] }));

    renderGrid(kind);
    await waitFor(() => expect(gridState.props).not.toBeNull());
    const pausedRound = makeParams();
    await getRows(pausedRound);
    expect(
      screen.getByRole("button", { name: "Continue search" }),
    ).toBeInTheDocument();

    // The 5 s gap between passive refreshes must not be what stops them here.
    resetPassiveListRefreshThrottle();
    act(() => {
      ["interval", "focus", "visibility"].forEach((reason) =>
        window.dispatchEvent(
          new CustomEvent(OBSERVE_LIST_REFRESH_EVENT, {
            detail: { passive: true, target: "trace", reason },
          }),
        ),
      );
    });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    expect(pausedRound.api.refreshServerSide).not.toHaveBeenCalled();
    await userEvent.click(
      screen.getByRole("button", { name: "Continue search" }),
    );
    expect(pausedRound.api.retryServerSideLoads).toHaveBeenCalledOnce();
    await getRows(makeParams());
    expect(getMock.mock.calls[13][1].params).toEqual(
      expect.objectContaining({ cursor: "checkpoint-12" }),
    );
  });

  it("starts a paused search over on an explicit reload", async () => {
    Array.from({ length: 13 }, (_, index) =>
      listResponse({
        hasMore: true,
        nextCursor: `checkpoint-${index}`,
        lowerBound: true,
      }),
    ).forEach((response) => getMock.mockResolvedValueOnce(response));
    getMock.mockResolvedValueOnce(listResponse({ rows: [row] }));

    renderGrid(kind);
    await waitFor(() => expect(gridState.props).not.toBeNull());
    const pausedRound = makeParams();
    await getRows(pausedRound);

    act(() => {
      window.dispatchEvent(
        new CustomEvent(OBSERVE_LIST_REFRESH_EVENT, {
          detail: { manual: true },
        }),
      );
    });

    expect(pausedRound.api.refreshServerSide).toHaveBeenCalledWith({
      purge: false,
    });
    await getRows(makeParams());
    expect(getMock.mock.calls[13][1].params).not.toHaveProperty("cursor");
  });

  it("retries the first page once as numbered against a strict legacy API", async () => {
    getMock
      .mockRejectedValueOnce({
        response: {
          status: 400,
          data: {
            attr: "cursor_mode",
            detail: "cursor_mode: Unknown field.",
            details: { cursor_mode: ["Unknown field."] },
          },
        },
      })
      .mockResolvedValueOnce({
        data: {
          status: true,
          result: {
            config: [],
            table: [row],
            metadata: { total_rows: 1 },
          },
        },
      });

    renderGrid(kind);
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const params = makeParams();
    await getRows(params);

    expect(getMock).toHaveBeenCalledTimes(2);
    expect(getMock).toHaveBeenNthCalledWith(
      1,
      endpoint,
      expect.objectContaining({
        params: expect.objectContaining({
          cursor_mode: true,
          page_number: 0,
        }),
      }),
    );
    expect(getMock.mock.calls[1][1].params).toEqual(
      expect.objectContaining({ page_number: 0 }),
    );
    expect(getMock.mock.calls[1][1].params).not.toHaveProperty("cursor_mode");
    expect(getMock.mock.calls[1][1].params).not.toHaveProperty("cursor");
    expect(params.success).toHaveBeenCalledWith({
      rowData: [row],
      rowCount: 1,
    });
    expect(params.fail).not.toHaveBeenCalled();
  });
});

// Keep the actual SSRM loader: settling a datasource promise does not release
// its outbound slot, whereas either AG Grid callback does, even for an old cache.
const completionGrid = async (datasource, maxConcurrentDatasourceRequests = 1) => {
  const { createGrid, ModuleRegistry } = await import("ag-grid-community");
  const { AllEnterpriseModule } = await import("ag-grid-enterprise");
  ModuleRegistry.registerModules([AllEnterpriseModule]);
  const reads = [];
  const track = (source) => ({
    getRows(params) {
      const read = {
        ...params,
        success: vi.fn(params.success),
        fail: vi.fn(params.fail),
      };
      reads.push(read);
      read.settled = source.getRows(read);
    },
  });
  const host = document.createElement("div");
  document.body.appendChild(host);
  let api;
  act(() => {
    api = createGrid(host, {
      theme: "legacy",
      domLayout: "autoHeight",
      columnDefs: [{ field: "trace_id" }],
      rowModelType: "serverSide",
      cacheBlockSize: 25,
      serverSideInitialRowCount: 5,
      maxConcurrentDatasourceRequests,
      rowSelection: { mode: "multiRow" },
      suppressServerSideFullWidthLoadingRow: true,
      serverSideDatasource: track(datasource),
    });
    gridState.api = api;
  });
  return {
    api,
    reads,
    replace: (source) => act(() => api.setGridOption("serverSideDatasource", track(source))),
    close: () => {
      act(() => api.destroy());
      host.remove();
    },
  };
};

const deferredCompletion = () => {
  let resolve;
  let reject;
  const promise = new Promise((accept, decline) => {
    resolve = accept;
    reject = decline;
  });
  return { promise, resolve, reject };
};

describe.each(["trace", "span"])("%s grid completion regression", (kind) => {
  beforeEach(() => {
    getMock.mockReset();
    gridState.api = null;
    gridState.props = null;
    resetMetricIds.mockReset();
  });

  const currentRow = {
    trace_id: "replacement",
    span_id: "replacement",
    project_id: "project-1",
    start_time: "2026-01-01T00:00:00Z",
  };
  const changedFilters = [{
    column_id: "company_id",
    filter_config: { filter_type: "text", filter_op: "in", filter_value: ["new"] },
  }];

  it.each(["success", "failure"])(
    "releases the real concurrency-one queue before cancelled transport late %s",
    async (outcome) => {
      const old = deferredCompletion();
      const current = deferredCompletion();
      getMock.mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise);
      const props = baseProps();
      const ref = React.createRef();
      const view = render(renderGridSubject({ kind, ref, props, filters: props.filters }));
      const grid = await completionGrid(gridState.props.serverSideDatasource);
      try {
        await waitFor(() => expect(getMock).toHaveBeenCalledTimes(1));
        const oldSignal = getMock.mock.calls[0][1].signal;
        view.rerender(renderGridSubject({ kind, ref, props, filters: changedFilters }));
        // Updating the real datasource queues replacement; never call its
        // getRows directly, which would bypass the occupied loader slot.
        grid.replace(gridState.props.serverSideDatasource);
        expect(oldSignal.aborted).toBe(true);
        await act(async () => { await grid.reads[0].settled; });
        await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2));
        expect(grid.reads[0].fail).toHaveBeenCalledOnce();
        expect(grid.reads[0].success).not.toHaveBeenCalled();
        expect(JSON.parse(getMock.mock.calls[1][1].params.filters)).toEqual(changedFilters);

        await act(async () => {
          if (outcome === "success") old.resolve(listResponse());
          else old.reject(new Error("obsolete transport failure"));
          await grid.reads[0].settled;
        });
        expect(props.setLoading).toHaveBeenLastCalledWith(true);
        expect(gridState.props.loading).toBe(true);
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();
        expect(grid.api.getDisplayedRowAtIndex(0)?.data).toBeUndefined();

        await act(async () => {
          current.resolve(listResponse({ rows: [currentRow] }));
          await grid.reads[1].settled;
        });
        expect(grid.api.getDisplayedRowAtIndex(0)?.data).toEqual(currentRow);
        expect(grid.reads[0].fail).toHaveBeenCalledOnce();
        expect(grid.reads[0].success).not.toHaveBeenCalled();
        expect(grid.reads[1].success).toHaveBeenCalledOnce();
        expect(grid.reads[1].fail).not.toHaveBeenCalled();
      } finally {
        grid.close();
        await act(async () => {
          old.resolve(listResponse());
          current.resolve(listResponse({ rows: [currentRow] }));
          await Promise.all(grid.reads.map((read) => read.settled));
        });
      }
    },
  );

  it.each(["stale error", "stale loading"])(
    "keeps replacement state safe after %s",
    async (scenario) => {
      const old = deferredCompletion();
      const current = deferredCompletion();
      // Bypass transport cancellation only for the old page, so the product's
      // generation/error guards are exercised rather than ERR_CANCELED alone.
      const loadPage = vi.spyOn(listCursorPagination, "loadExactListPage")
        .mockReturnValueOnce(old.promise);
      getMock.mockReturnValueOnce(current.promise);
      const props = baseProps();
      const ref = React.createRef();
      const view = render(renderGridSubject({ kind, ref, props, filters: props.filters }));
      // Two is a supported override and lets the replacement own loading
      // before old completion; the independent queue regression stays at one.
      const grid = await completionGrid(
        gridState.props.serverSideDatasource,
        scenario === "stale loading" ? 2 : 1,
      );
      const showOverlay = vi.spyOn(grid.api, "showNoRowsOverlay");
      try {
        await waitFor(() => expect(loadPage).toHaveBeenCalledOnce());
        view.rerender(renderGridSubject({ kind, ref, props, filters: changedFilters }));
        grid.replace(gridState.props.serverSideDatasource);
        if (scenario === "stale loading") {
          await waitFor(() => expect(getMock).toHaveBeenCalledOnce());
          expect(props.setLoading).toHaveBeenLastCalledWith(true);
        }
        await act(async () => {
          if (scenario === "stale error") old.reject(new Error("obsolete page failure"));
          else old.resolve({ rows: [], response: { data: {} }, isLastPage: true });
          await grid.reads[0].settled;
        });
        expect.soft(showOverlay).not.toHaveBeenCalled();
        expect.soft(screen.queryByRole("alert")).not.toBeInTheDocument();
        expect(grid.reads[0].fail).toHaveBeenCalledOnce();
        expect(grid.reads[0].success).not.toHaveBeenCalled();
        if (scenario === "stale loading") {
          expect.soft(props.setLoading).toHaveBeenLastCalledWith(true);
          expect.soft(gridState.props.loading).toBe(true);
        }
        await waitFor(() => expect(grid.reads).toHaveLength(2));
        expect(grid.api.getDisplayedRowAtIndex(0)?.data).toBeUndefined();
        await act(async () => {
          current.resolve(listResponse({ rows: [currentRow] }));
          await grid.reads[1].settled;
        });
        expect(grid.api.getDisplayedRowAtIndex(0)?.data).toEqual(currentRow);
        expect(grid.reads[1].success).toHaveBeenCalledOnce();
        expect(grid.reads[1].fail).not.toHaveBeenCalled();
      } finally {
        grid.close();
        await act(async () => {
          old.resolve({ rows: [], response: { data: {} }, isLastPage: true });
          current.resolve(listResponse({ rows: [currentRow] }));
          await Promise.all(grid.reads.map((read) => read.settled));
        });
        showOverlay.mockRestore();
        loadPage.mockRestore();
      }
    },
  );

  it("reloads the first page when a manual refresh cancels its read", async () => {
    const first = deferredCompletion();
    getMock
      .mockReturnValueOnce(first.promise)
      .mockResolvedValueOnce(listResponse({ rows: [currentRow], totalRows: 1 }));
    const props = baseProps();
    const ref = React.createRef();
    render(renderGridSubject({ kind, ref, props, filters: props.filters }));
    const grid = await completionGrid(gridState.props.serverSideDatasource);
    try {
      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(1));
      const firstSignal = getMock.mock.calls[0][1].signal;
      // The header reload keeps the cache (purge: false). AG Grid does not
      // re-mark a block that is still a loading stub, so the cancelled read's
      // fail() is the last word on page 0 unless the grid retries it.
      act(() => window.dispatchEvent(new Event("observe-refresh")));
      expect(firstSignal.aborted).toBe(true);
      await act(async () => {
        await grid.reads[0].settled;
      });
      expect(grid.reads[0].fail).toHaveBeenCalledOnce();
      expect(grid.reads[0].success).not.toHaveBeenCalled();
      await waitFor(() =>
        expect(grid.api.getDisplayedRowAtIndex(0)?.data).toEqual(currentRow),
      );
      expect(getMock).toHaveBeenCalledTimes(2);
      expect(grid.reads[1].success).toHaveBeenCalledOnce();
      expect(grid.reads[1].fail).not.toHaveBeenCalled();
    } finally {
      grid.close();
      await act(async () => {
        first.resolve(listResponse());
        await Promise.all(grid.reads.map((read) => read.settled));
      });
    }
  });

  it("reloads visible rows when a manual refresh cancels an earlier refresh read", async () => {
    const firstRow = { ...currentRow, trace_id: "first", span_id: "first" };
    const refreshRead = deferredCompletion();
    getMock
      .mockResolvedValueOnce(listResponse({ rows: [firstRow], totalRows: 1 }))
      .mockReturnValueOnce(refreshRead.promise)
      .mockResolvedValueOnce(listResponse({ rows: [currentRow], totalRows: 1 }));
    const props = baseProps();
    const ref = React.createRef();
    render(renderGridSubject({ kind, ref, props, filters: props.filters }));
    const grid = await completionGrid(gridState.props.serverSideDatasource);
    try {
      await waitFor(() =>
        expect(grid.api.getDisplayedRowAtIndex(0)?.data).toEqual(firstRow),
      );
      act(() => window.dispatchEvent(new Event("observe-refresh")));
      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2));
      // The first refresh keeps the exact rows on screen while it reads.
      expect(grid.api.getDisplayedRowAtIndex(0)?.data).toEqual(firstRow);
      const refreshSignal = getMock.mock.calls[1][1].signal;

      act(() => window.dispatchEvent(new Event("observe-refresh")));
      expect(refreshSignal.aborted).toBe(true);
      await act(async () => {
        await grid.reads[1].settled;
      });
      expect(grid.reads[1].fail).toHaveBeenCalledOnce();
      // The cancelled refresh read replaced the visible rows with failed
      // placeholders; the second refresh must still load the page.
      await waitFor(() =>
        expect(grid.api.getDisplayedRowAtIndex(0)?.data).toEqual(currentRow),
      );
      expect(getMock).toHaveBeenCalledTimes(3);
      expect(grid.reads[2].success).toHaveBeenCalledOnce();
    } finally {
      grid.close();
      await act(async () => {
        refreshRead.resolve(listResponse());
        await Promise.all(grid.reads.map((read) => read.settled));
      });
    }
  });

  it("does not acquire transport or loading for an already-dead API", async () => {
    getMock.mockResolvedValueOnce(listResponse());
    const props = renderGrid(kind);
    const params = makeParams();
    params.api.isDestroyed = () => true;
    await getRows(params);

    expect.soft(getMock).not.toHaveBeenCalled();
    expect.soft(props.setLoading).not.toHaveBeenCalled();
    expect.soft(params.fail).toHaveBeenCalledOnce();
    expect(params.success).not.toHaveBeenCalled();
    expect(params.api.showNoRowsOverlay).not.toHaveBeenCalled();
  });
});

describe.each(["trace", "span"])("%s grid loading lifecycle", (kind) => {
  beforeEach(() => {
    getMock.mockReset();
    gridState.api = null;
    gridState.props = null;
    resetMetricIds.mockReset();
  });

  it("settles an empty first page across an equivalent-filter rerender", async () => {
    let resolveResponse;
    getMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveResponse = resolve;
        }),
    );

    const ref = React.createRef();
    const props = baseProps();
    const renderSubject = (filters) =>
      kind === "trace" ? (
        <TraceGrid
          ref={ref}
          {...props}
          filters={filters}
          projectId="project-1"
        />
      ) : (
        <SpanGrid ref={ref} {...props} filters={filters} />
      );
    const view = render(renderSubject(props.filters));
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const initialDataSource = gridState.props.serverSideDatasource;
    const params = makeParams();
    let pendingRead;
    act(() => {
      pendingRead = initialDataSource.getRows(params);
    });
    await waitFor(() => expect(resolveResponse).toBeTypeOf("function"));

    view.rerender(renderSubject([{ column_id: "created_at" }]));

    expect(gridState.props.serverSideDatasource).toBe(initialDataSource);

    await act(async () => {
      resolveResponse(listResponse());
      await pendingRead;
    });

    await waitFor(() => expect(gridState.props.loading).toBe(false));
    expect(params.success).toHaveBeenCalledWith({
      rowData: [],
      rowCount: 0,
    });
    expect(params.fail).not.toHaveBeenCalled();
    if (kind === "trace") {
      expect(params.api.showNoRowsOverlay).not.toHaveBeenCalled();
      expect(gridState.props.noRowsOverlayComponent()).toBe("No traces found");
    }
  });

  it("lets a replacement datasource own semantic filter refreshes", async () => {
    getMock.mockResolvedValueOnce(listResponse());

    const ref = React.createRef();
    const props = baseProps();
    const renderSubject = (filters) =>
      kind === "trace" ? (
        <TraceGrid
          ref={ref}
          {...props}
          filters={filters}
          projectId="project-1"
        />
      ) : (
        <SpanGrid ref={ref} {...props} filters={filters} />
      );
    const view = render(renderSubject(props.filters));
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const initialDataSource = gridState.props.serverSideDatasource;
    const params = makeParams();
    gridState.api = params.api;
    view.rerender(
      renderSubject([
        {
          column_id: "created_at",
          filter_config: { filter_op: "between", filter_value: [1, 2] },
        },
      ]),
    );

    await waitFor(() =>
      expect(gridState.props.serverSideDatasource).not.toBe(initialDataSource),
    );
    expect(params.api.refreshServerSide).not.toHaveBeenCalled();

    await getRows(params);

    await waitFor(() => expect(gridState.props.loading).toBe(false));
    expect(params.success).toHaveBeenCalledWith({ rowData: [], rowCount: 0 });
    expect(params.fail).not.toHaveBeenCalled();
  });

  it("settles a superseded latest read until its replacement starts", async () => {
    let resolveResponse;
    getMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveResponse = resolve;
        }),
    );

    renderGrid(kind);
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const params = makeParams();
    gridState.api = params.api;
    let pendingRead;
    act(() => {
      pendingRead = gridState.props.serverSideDatasource.getRows(params);
    });
    await waitFor(() => expect(resolveResponse).toBeTypeOf("function"));

    act(() => window.dispatchEvent(new Event("observe-refresh")));
    expect(params.api.refreshServerSide).toHaveBeenCalledWith({ purge: false });

    await act(async () => {
      resolveResponse(listResponse());
      await pendingRead;
    });

    // Reset now settles through the neutral cancellation path before late data.
    expect(params.fail).toHaveBeenCalledOnce();
    expect(params.success).not.toHaveBeenCalled();
    await waitFor(() => expect(gridState.props.loading).toBe(false));
  });

  it("settles a cancelled read even when its transport never acknowledges abort", async () => {
    let resolveResponse;
    getMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveResponse = resolve;
        }),
    );
    const props = renderGrid(kind);
    const params = makeParams();
    gridState.api = params.api;
    const settled = vi.fn();
    let pendingRead;
    act(() => {
      pendingRead = gridState.props.serverSideDatasource
        .getRows(params)
        .then(settled);
    });
    await waitFor(() => expect(resolveResponse).toBeTypeOf("function"));
    try {
      act(() => window.dispatchEvent(new Event("observe-refresh")));
      expect(getMock.mock.calls[0][1].signal.aborted).toBe(true);
      await waitFor(() => expect(settled).toHaveBeenCalledOnce());
      expect(gridState.props.loading).toBe(false);
      expect(props.setLoading).toHaveBeenLastCalledWith(false);
      expect(params.success).not.toHaveBeenCalled();
      expect(params.fail).toHaveBeenCalledOnce();
      expect(params.api.showNoRowsOverlay).not.toHaveBeenCalled();
      expect(getMock).toHaveBeenCalledTimes(1);

      // Cancellation does not poison a replacement request in the new generation.
      getMock.mockResolvedValueOnce(
        listResponse({
          rows: [
            {
              trace_id: "current",
              span_id: "current",
              project_id: "project-1",
              start_time: "2026-01-01T00:00:00Z",
            },
          ],
          totalRows: 1,
        }),
      );
      const currentParams = makeParams();
      await getRows(currentParams);
      expect(currentParams.success).toHaveBeenCalledOnce();
      expect(gridState.props.loading).toBe(false);
    } finally {
      await act(async () => {
        resolveResponse(listResponse());
        await pendingRead;
      });
    }
    expect(params.success).not.toHaveBeenCalled();
    expect(params.fail).toHaveBeenCalledOnce();
  });

  it("shows replacement loading immediately and hands it to the first read", async () => {
    let resolveReplacement;
    getMock.mockResolvedValueOnce(listResponse()).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveReplacement = resolve;
        }),
    );

    const ref = React.createRef();
    const props = baseProps();
    const renderSubject = (filters) =>
      kind === "trace" ? (
        <TraceGrid
          ref={ref}
          {...props}
          filters={filters}
          projectId="project-1"
        />
      ) : (
        <SpanGrid ref={ref} {...props} filters={filters} />
      );
    const view = render(renderSubject(props.filters));
    await waitFor(() => expect(gridState.props).not.toBeNull());

    await getRows(makeParams());
    await waitFor(() => expect(gridState.props.loading).toBe(false));

    const initialDataSource = gridState.props.serverSideDatasource;
    view.rerender(
      renderSubject([
        {
          column_id: "conversation.transcript.0.message.content",
          col_type: "SPAN_ATTRIBUTE",
          filter_config: {
            filter_op: "in",
            filter_type: "text",
            filter_value: ["Hello"],
          },
        },
      ]),
    );
    await waitFor(() =>
      expect(gridState.props.serverSideDatasource).not.toBe(initialDataSource),
    );
    expect(gridState.props.loading).toBe(true);

    const replacementParams = makeParams();
    let replacementRead;
    act(() => {
      replacementRead =
        gridState.props.serverSideDatasource.getRows(replacementParams);
    });
    await waitFor(() => expect(resolveReplacement).toBeTypeOf("function"));
    expect(gridState.props.loading).toBe(true);

    await act(async () => {
      resolveReplacement(listResponse());
      await replacementRead;
    });
    await waitFor(() => expect(gridState.props.loading).toBe(false));
  });

  it("clears immediate replacement loading if AG Grid never starts the read", async () => {
    getMock.mockResolvedValueOnce(listResponse());

    const ref = React.createRef();
    const props = baseProps();
    const renderSubject = (filters) =>
      kind === "trace" ? (
        <TraceGrid
          ref={ref}
          {...props}
          filters={filters}
          projectId="project-1"
        />
      ) : (
        <SpanGrid ref={ref} {...props} filters={filters} />
      );
    const view = render(renderSubject(props.filters));
    await waitFor(() => expect(gridState.props).not.toBeNull());

    await getRows(makeParams());
    await waitFor(() => expect(gridState.props.loading).toBe(false));

    const initialDataSource = gridState.props.serverSideDatasource;
    view.rerender(
      renderSubject([
        {
          column_id: "prompt_slug",
          col_type: "SPAN_ATTRIBUTE",
          filter_config: {
            filter_op: "in",
            filter_type: "text",
            filter_value: ["agent"],
          },
        },
      ]),
    );
    await waitFor(() =>
      expect(gridState.props.serverSideDatasource).not.toBe(initialDataSource),
    );
    expect(gridState.props.loading).toBe(true);

    await waitFor(() => expect(gridState.props.loading).toBe(false), {
      timeout: 1500,
    });
    expect(getMock).toHaveBeenCalledOnce();
  });

  it("uses the preserve-rows path for list-only auto refresh", async () => {
    getMock.mockResolvedValueOnce(listResponse());
    renderGrid(kind);
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const params = makeParams();
    gridState.api = params.api;
    await getRows(params);
    await waitFor(() => expect(gridState.props.loading).toBe(false));

    act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));

    expect(params.api.refreshServerSide).toHaveBeenCalledWith({ purge: false });
    expect(gridState.props.loading).toBe(false);
  });

  it("does not stack an auto refresh on an active list read", async () => {
    let resolveResponse;
    getMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveResponse = resolve;
        }),
    );
    renderGrid(kind);
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const params = makeParams();
    gridState.api = params.api;
    let pendingRead;
    act(() => {
      pendingRead = gridState.props.serverSideDatasource.getRows(params);
    });
    await waitFor(() => expect(resolveResponse).toBeTypeOf("function"));

    act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));
    expect(params.api.refreshServerSide).not.toHaveBeenCalled();

    await act(async () => {
      resolveResponse(listResponse());
      await pendingRead;
    });
  });
});

describe("trace custom-property request pagination", () => {
  beforeEach(() => {
    getMock.mockReset();
    gridState.api = null;
    gridState.props = null;
    resetMetricIds.mockReset();
  });

  it("keeps the searched property filter on p1 and its opaque p2 cursor", async () => {
    const propertyFilter = {
      column_id: "prompt_slug",
      filter_config: {
        col_type: "SPAN_ATTRIBUTE",
        filter_op: "equals",
        filter_value: "rejected",
      },
    };
    const firstRows = Array.from({ length: 25 }, (_, index) => ({
      trace_id: `trace-${index + 1}`,
      project_id: "project-tertiary-fixture",
    }));
    const secondRows = [
      { trace_id: "trace-26", project_id: "project-tertiary-fixture" },
    ];
    getMock
      .mockResolvedValueOnce(
        listResponse({
          rows: firstRows,
          hasMore: true,
          nextCursor: "signed-property-page-2",
          totalRows: 26,
          lowerBound: true,
        }),
      )
      .mockResolvedValueOnce(listResponse({ rows: secondRows, totalRows: 26 }));

    const ref = React.createRef();
    render(
      <TraceGrid
        ref={ref}
        {...baseProps()}
        filters={[propertyFilter]}
        projectId="project-tertiary-fixture"
      />,
    );
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const firstPage = makeParams(0, 25);
    await getRows(firstPage);
    const secondPage = makeParams(25, 50);
    await getRows(secondPage);

    const expectedFilters = JSON.stringify([propertyFilter]);
    expect(getMock.mock.calls[0][1].params).toEqual(
      expect.objectContaining({
        project_id: "project-tertiary-fixture",
        filters: expectedFilters,
        cursor_mode: true,
        page_number: 0,
        page_size: 25,
      }),
    );
    expect(getMock.mock.calls[1][1].params).toEqual(
      expect.objectContaining({
        project_id: "project-tertiary-fixture",
        filters: expectedFilters,
        cursor_mode: true,
        cursor: "signed-property-page-2",
        page_size: 25,
      }),
    );
    expect(getMock.mock.calls[1][1].params).not.toHaveProperty("page_number");
    expect(firstPage.success).toHaveBeenCalledWith(
      expect.objectContaining({ rowData: firstRows }),
    );
    expect(secondPage.success).toHaveBeenCalledWith(
      expect.objectContaining({ rowData: secondRows }),
    );
    expect(
      new Set(firstRows.map(({ trace_id }) => trace_id)).has(
        secondRows[0].trace_id,
      ),
    ).toBe(false);
  });
});

// A link scope (or any filter change) replaces the trace list's datasource.
// The replaced one closes over the previous filters but would read the new
// cursor generation, so a late call to it must not list, or the current
// datasource's first page would join that unscoped load.
describe("trace grid replaced datasource", () => {
  const linkItem = {
    column_id: "skill.version_id",
    filter_config: {
      col_type: "SKILL",
      filter_type: "text",
      filter_op: "equals",
      filter_value: "0b6f2c1e-4a5d-4c3b-9e8f-1a2b3c4d5e6f",
    },
  };

  beforeEach(() => {
    getMock.mockReset();
    gridState.api = null;
    gridState.props = null;
    resetMetricIds.mockReset();
    // The added link is a skill filter. With skill traces off the list is
    // paused and mounts no grid, so these cases run with traces on.
    setSkillTracesOverride(true);
  });

  afterEach(() => {
    setSkillTracesOverride(null);
  });

  const renderReplaced = async () => {
    const ref = React.createRef();
    const props = baseProps();
    const view = render(
      renderGridSubject({ kind: "trace", ref, props, filters: props.filters }),
    );
    await waitFor(() => expect(gridState.props).not.toBeNull());
    const replaced = gridState.props.serverSideDatasource;
    view.rerender(
      renderGridSubject({
        kind: "trace",
        ref,
        props: { ...props, extraFilters: [linkItem] },
        filters: props.filters,
      }),
    );
    await waitFor(() =>
      expect(gridState.props.serverSideDatasource).not.toBe(replaced),
    );
    return { replaced, current: gridState.props.serverSideDatasource };
  };

  it("fails a late read of the replaced datasource and lists the current filters", async () => {
    getMock.mockResolvedValue(listResponse());
    const { replaced, current } = await renderReplaced();

    const stale = makeParams();
    stale.api.getGridOption = vi.fn(() => current);
    stale.api.setGridOption = vi.fn();
    gridState.api = stale.api;
    await act(async () => {
      await replaced.getRows(stale);
    });
    expect(stale.fail).toHaveBeenCalledOnce();
    expect(stale.success).not.toHaveBeenCalled();
    expect(getMock).not.toHaveBeenCalled();

    const firstPage = makeParams();
    await getRows(firstPage);
    expect(getMock).toHaveBeenCalledOnce();
    expect(getMock.mock.calls[0][1].params.filters).toContain(
      linkItem.filter_config.filter_value,
    );
    expect(firstPage.success).toHaveBeenCalledOnce();
    // AG Grid already held the current datasource: nothing to hand over. The
    // hand-over check runs on a 0 ms timer; wait for it to read the option so
    // the assertion below runs after it, not before.
    await waitFor(() => expect(stale.api.getGridOption).toHaveBeenCalled());
    expect(stale.api.setGridOption).not.toHaveBeenCalled();
  });

  it("hands AG Grid the current datasource when it still holds the replaced one", async () => {
    const { replaced, current } = await renderReplaced();

    const stale = makeParams();
    stale.api.getGridOption = vi.fn(() => replaced);
    stale.api.setGridOption = vi.fn();
    gridState.api = stale.api;
    await act(async () => {
      await replaced.getRows(stale);
    });
    expect(stale.fail).toHaveBeenCalledOnce();
    expect(getMock).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(stale.api.setGridOption).toHaveBeenCalledWith(
        "serverSideDatasource",
        current,
      ),
    );
  });
});

describe("trace grid empty-state lifecycle", () => {
  beforeEach(() => {
    getMock.mockReset();
    gridState.api = null;
    gridState.props = null;
    resetMetricIds.mockReset();
  });

  const idleTick = { passive: true, target: "trace", reason: "interval" };
  const refresh = (detail) =>
    act(() => {
      window.dispatchEvent(
        new CustomEvent(OBSERVE_LIST_REFRESH_EVENT, { detail }),
      );
    });

  it("does not replay a slow cost search on idle ticks", async () => {
    const cost = {
      column_id: "cost",
      filter_config: {
        col_type: "SYSTEM_METRIC",
        filter_type: "number",
        filter_op: "greater_than",
        filter_value: 0,
      },
    };
    const lastPage = deferredCompletion();
    getMock
      .mockResolvedValueOnce(
        listResponse({ hasMore: true, nextCursor: "older", lowerBound: true }),
      )
      .mockReturnValueOnce(lastPage.promise);
    const ref = React.createRef();
    const props = baseProps();
    const subject = (extraFilters) => (
      <TraceGrid
        ref={ref}
        {...props}
        projectId="project-1"
        extraFilters={extraFilters}
      />
    );
    const view = render(subject([cost]));
    const params = makeParams();
    gridState.api = params.api;
    let pending;
    act(() => {
      pending = gridState.props.serverSideDatasource.getRows(params);
    });
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2));
    const { params: query, signal } = getMock.mock.calls[1][1];
    expect(query.cursor).toBe("older");
    expect(JSON.parse(query.filters)).toContainEqual(cost);

    refresh(idleTick);
    expect(signal.aborted).toBe(false);
    expect(gridState.props.activeOverlay).toBeUndefined();
    expect(params.api.refreshServerSide).not.toHaveBeenCalled();
    await act(async () => {
      lastPage.resolve(listResponse());
      await pending;
    });
    expect(params.success).toHaveBeenCalledWith({ rowData: [], rowCount: 0 });
    refresh(idleTick);
    refresh(idleTick);
    expect(params.api.refreshServerSide).not.toHaveBeenCalled();
    expect(getMock).toHaveBeenCalledTimes(2);

    refresh({ manual: true });
    expect(params.api.refreshServerSide).toHaveBeenCalledOnce();
    // Change the filter before the queued reload has requested a block.
    const unfiltered = deferredCompletion();
    getMock.mockReturnValueOnce(unfiltered.promise);
    view.rerender(subject([]));
    expect(gridState.props.activeOverlay).toBeUndefined();
    act(() => {
      pending = gridState.props.serverSideDatasource.getRows(params);
    });
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(3));
    expect(gridState.props.loading).toBe(true);
    await act(async () => {
      unfiltered.resolve(listResponse());
      await pending;
    });
    refresh(idleTick);
    expect(params.api.refreshServerSide).toHaveBeenCalledTimes(2);
  });

  it.each([
    ["idle refresh", idleTick],
    ["automatic refresh", {}],
    ["manual reload", { manual: true }],
  ])("keeps the empty result visible during %s", async (_, detail) => {
    const next = deferredCompletion();
    getMock
      .mockResolvedValueOnce(listResponse())
      .mockReturnValueOnce(next.promise);
    renderGrid("trace");
    // Stand in for the loading row AG Grid draws on the first read and
    // recreates when refreshing a zero-row store.
    const stub = document.createElement("div");
    stub.className = "ag-row-loading";
    screen.getByTestId("list-grid").appendChild(stub);
    expect(stub).toBeVisible();
    const params = makeParams();
    await getRows(params);
    expect(gridState.props.activeOverlay).toBe("agNoRowsOverlay");

    refresh(detail);
    expect(params.api.refreshServerSide).toHaveBeenCalledWith({ purge: false });
    expect(stub).not.toBeVisible();
    expect(gridState.props.activeOverlay).toBe("agNoRowsOverlay");
    const source = gridState.props.serverSideDatasource;
    const duplicate = { ...params, success: vi.fn() };
    let pending;
    act(() => {
      pending = Promise.all([
        source.getRows(params),
        source.getRows(duplicate),
      ]);
    });
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2));
    expect(gridState.props.loading).toBe(false);
    expect(gridState.props.activeOverlay).toBe("agNoRowsOverlay");
    expect(gridState.props.noRowsOverlayComponent()).toBe("No traces found");
    expect(stub).not.toBeVisible();
    stub.remove();

    const row = { trace_id: "new", project_id: "project-1" };
    await act(async () => {
      next.resolve(listResponse({ rows: [row] }));
      await pending;
    });
    expect(duplicate.success).toHaveBeenCalledWith({
      rowData: [row],
      rowCount: 1,
    });
    expect(gridState.props.activeOverlay).toBeUndefined();
    expect(gridState.props.loading).toBe(false);
  });

  it("releases the empty overlay when the refresh is incomplete", async () => {
    const incomplete = listResponse();
    Object.assign(incomplete.data.result.metadata, {
      query_complete: false,
      query_status: "degraded",
    });
    getMock
      .mockResolvedValueOnce(listResponse())
      .mockResolvedValueOnce(incomplete);
    renderGrid("trace");
    const params = makeParams();
    await getRows(params);
    expect(gridState.props.activeOverlay).toBe("agNoRowsOverlay");

    refresh(idleTick);
    await getRows(params);
    expect(gridState.props.activeOverlay).toBeUndefined();
    expect(gridState.props.noRowsOverlayComponent()).toMatch(/try again/i);
  });

  it("does not publish a false empty state while the first exact read is pending", async () => {
    let resolveResponse;
    getMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveResponse = resolve;
        }),
    );

    renderGrid("trace");
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const params = makeParams();
    let pendingRead;
    act(() => {
      pendingRead = gridState.props.serverSideDatasource.getRows(params);
    });
    await waitFor(() => expect(resolveResponse).toBeTypeOf("function"));

    expect(gridState.props.loading).toBe(true);
    expect(gridState.props.noRowsOverlayComponent()).toBeNull();
    expect(params.api.showNoRowsOverlay).not.toHaveBeenCalled();

    await act(async () => {
      resolveResponse(listResponse());
      await pendingRead;
    });

    await waitFor(() => expect(gridState.props.loading).toBe(false));
    expect(gridState.props.noRowsOverlayComponent()).toBe("No traces found");
    expect(params.api.showNoRowsOverlay).not.toHaveBeenCalled();
  });
});
