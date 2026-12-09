/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, userEvent, waitFor } from "src/utils/test-utils";

// Trace bookmarks on the Observe trace list: a star on every row toggles the
// trace's bookmark (PATCH /tracer/trace/{id}/bookmark/?project_id=...), and
// the toolbar's Bookmarked filter narrows the list request with
// `bookmarked: true`. The grid harness follows TraceSpanGrid tests: AG Grid
// is replaced by a recorder of its props.

const { getMock, patchMock, snackbar, gridState, drawerStore } = vi.hoisted(
  () => ({
    getMock: vi.fn(),
    patchMock: vi.fn(),
    snackbar: vi.fn(),
    gridState: { api: null, props: null },
    drawerStore: {
      traceDetailDrawerOpen: null,
      setTraceDetailDrawerOpen: vi.fn(),
      setVisibleTraces: vi.fn(),
    },
  }),
);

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
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
// The bookmark endpoint joins the generated contract when the backend lands;
// like the neighbouring grid tests, the endpoint builders are stubbed.
vi.mock("src/utils/axios", () => ({
  readQuery: (...args) => getMock(...args),
  default: {
    get: (...args) => getMock(...args),
    patch: (...args) => patchMock(...args),
  },
  endpoints: {
    project: {
      getTracesForObserveProject: () => "/traces/list/",
      bookmarkTrace: (id) => `/tracer/trace/${id}/bookmark/`,
    },
  },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => snackbar(...args),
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
  useAuthContext: () => ({ role: "editor" }),
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  PERMISSIONS: { CREATE_EDIT_PROJECT: "edit" },
  RolePermission: { OBSERVABILITY: { edit: { editor: true } } },
}));
vi.mock("src/utils/constants", () => ({
  APP_CONSTANTS: { AG_GRID_SELECTION_COLUMN: "ag-Grid-SelectionColumn" },
}));
vi.mock(
  "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover",
  () => ({ default: () => null }),
);
vi.mock("src/sections/project-detail/CompareDrawer/NoRowsOverlay", () => ({
  default: (content) => content,
}));
vi.mock("src/components/run-insights/traces-tab/common", () => ({
  statusBar: {},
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
    selector({ showMetricsIds: [], reset: vi.fn() }),
}));
vi.mock("../states", () => ({
  useLLMTracingStoreShallow: (selector) => selector(drawerStore),
  useTraceGridStore: { setState: vi.fn() },
}));
vi.mock("../common", () => ({
  FILTER_FOR_HAS_EVAL: {},
  TRACE_DEFAULT_COLUMNS: [{ field: "trace_name" }],
  applyQuickFilters: () => vi.fn(),
  generateAnnotationColumnsForTracing: () => [],
  getTraceListColumnDefs: (column) => ({ field: column.id }),
  normalizeConfigKeys: (config) => config || [],
  toBackendFilters: (filters) => filters,
}));
vi.mock("../Renderers/common", () => ({
  RENDERER_CONFIG: { nameColumns: [], tagColumns: [] },
}));
vi.mock("../LLMTracingTraceDetailDrawer", () => ({ default: () => null }));

import TraceGrid from "../TraceGrid";

const listResponse = (rows = []) => ({
  data: {
    status: true,
    result: {
      config: [],
      table: rows,
      metadata: {
        has_more: false,
        next_cursor: null,
        total_rows: rows.length,
        total_rows_is_lower_bound: false,
      },
      query_complete: true,
      query_status: "complete",
    },
  },
});

const makeParams = (startRow = 0, endRow = startRow + 25) => {
  let currentPage = 0;
  let renderedNodes = [];
  const api = {
    deselectAll: vi.fn(),
    forEachNode: vi.fn(),
    getGui: vi.fn(() => ({ querySelectorAll: vi.fn(() => []) })),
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
  };
  return {
    request: { startRow, endRow, sortModel: [] },
    api,
    success: vi.fn(({ rowData = [] }) => {
      renderedNodes = rowData.map((data) => ({ data, id: data.trace_id }));
    }),
    fail: vi.fn(),
  };
};

const baseProps = () => ({
  columns: [],
  filters: [],
  extraFilters: [],
  metricFilters: [],
  hasEvalFilter: false,
  cellHeight: "Short",
  setColumns: vi.fn(),
  setExtraFilters: vi.fn(),
  setFilterOpen: vi.fn(),
  setFilters: vi.fn(),
  setLoading: vi.fn(),
  projectId: "project-1",
  compareType: "primary",
});

const getRows = async (params) => {
  gridState.api = params.api;
  await act(async () => {
    await gridState.props.serverSideDatasource.getRows(params);
  });
};

const listParams = (call = getMock.mock.lastCall) => call[1].params;

const bookmarkColumn = () =>
  gridState.props.columnDefs.find((column) => column.colId === "bookmark");

// Render the bookmark column's cell as AG Grid would, with a row node whose
// setData mirrors the grid's row update.
const renderBookmarkCell = (data) => {
  const column = bookmarkColumn();
  const Cell = column.cellRenderer;
  const node = {
    data,
    setData: vi.fn((next) => {
      node.data = next;
    }),
  };
  const view = render(
    <Cell
      data={data}
      node={node}
      value={data.bookmarked}
      context={gridState.props.context}
    />,
  );
  return { node, view };
};

beforeEach(() => {
  getMock.mockReset();
  patchMock.mockReset();
  snackbar.mockReset();
  drawerStore.setTraceDetailDrawerOpen.mockClear();
  gridState.api = null;
  gridState.props = null;
});

afterEach(() => {
  vi.useRealTimers();
});

describe("TraceGrid bookmark star", () => {
  it("puts a bookmark column on every trace row", () => {
    render(<TraceGrid {...baseProps()} />);
    expect(bookmarkColumn()).toBeDefined();

    render(
      <TraceGrid
        {...baseProps()}
        columns={[{ id: "trace_name", isVisible: true }]}
      />,
    );
    expect(bookmarkColumn()).toBeDefined();
  });

  it("keeps the row's bookmarked flag from the list response", async () => {
    render(<TraceGrid {...baseProps()} />);
    getMock.mockResolvedValueOnce(
      listResponse([
        { trace_id: "trace-1", project_id: "project-1", bookmarked: true },
        { trace_id: "trace-2", project_id: "project-1", bookmarked: false },
      ]),
    );
    const params = makeParams();

    await getRows(params);

    expect(params.success).toHaveBeenCalledWith(
      expect.objectContaining({
        rowData: [
          expect.objectContaining({ trace_id: "trace-1", bookmarked: true }),
          expect.objectContaining({ trace_id: "trace-2", bookmarked: false }),
        ],
      }),
    );
  });

  it("bookmarks a trace with PATCH and fills the star", async () => {
    const user = userEvent.setup();
    render(<TraceGrid {...baseProps()} />);
    let resolvePatch;
    patchMock.mockReturnValueOnce(
      new Promise((resolve) => {
        resolvePatch = resolve;
      }),
    );
    const row = {
      trace_id: "trace-1",
      project_id: "project-row",
      bookmarked: false,
    };
    const { node } = renderBookmarkCell(row);

    await user.click(screen.getByRole("button", { name: "Bookmark trace" }));

    expect(patchMock).toHaveBeenCalledWith(
      "/tracer/trace/trace-1/bookmark/",
      { bookmarked: true },
      { params: { project_id: "project-row" } },
    );
    // Optimistic: the star and the row flip before the server answers.
    expect(
      screen.getByRole("button", { name: "Remove bookmark" }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(node.setData).toHaveBeenLastCalledWith(
      expect.objectContaining({ trace_id: "trace-1", bookmarked: true }),
    );

    await act(async () => {
      resolvePatch({
        data: {
          status: true,
          result: {
            id: "trace-1",
            project_id: "project-row",
            bookmarked: true,
          },
        },
      });
    });
    expect(
      screen.getByRole("button", { name: "Remove bookmark" }),
    ).toBeInTheDocument();
    expect(snackbar).not.toHaveBeenCalled();
  });

  it("removes a bookmark using the route project when the row has none", async () => {
    const user = userEvent.setup();
    render(<TraceGrid {...baseProps()} />);
    patchMock.mockResolvedValueOnce({
      data: {
        status: true,
        result: { id: "trace-2", project_id: "project-1", bookmarked: false },
      },
    });
    renderBookmarkCell({ trace_id: "trace-2", bookmarked: true });

    await user.click(screen.getByRole("button", { name: "Remove bookmark" }));

    expect(patchMock).toHaveBeenCalledWith(
      "/tracer/trace/trace-2/bookmark/",
      { bookmarked: false },
      { params: { project_id: "project-1" } },
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Bookmark trace" }),
      ).toHaveAttribute("aria-pressed", "false"),
    );
  });

  it("reverts the star and the row and tells the user when the PATCH fails", async () => {
    const user = userEvent.setup();
    render(<TraceGrid {...baseProps()} />);
    patchMock.mockRejectedValueOnce(new Error("Not found"));
    const { node } = renderBookmarkCell({
      trace_id: "trace-1",
      project_id: "project-1",
      bookmarked: false,
    });

    await user.click(screen.getByRole("button", { name: "Bookmark trace" }));

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Bookmark trace" }),
      ).toHaveAttribute("aria-pressed", "false"),
    );
    expect(node.data.bookmarked).toBe(false);
    expect(snackbar).toHaveBeenCalledWith(expect.any(String), {
      variant: "error",
    });
  });

  it("does not open the trace drawer from a click on the bookmark cell", () => {
    render(<TraceGrid {...baseProps()} />);

    act(() => {
      gridState.props.onCellClicked({
        node: { id: "project-1:trace-1" },
        column: { colId: "bookmark", getColId: () => "bookmark" },
        data: { trace_id: "trace-1", project_id: "project-1" },
      });
    });

    expect(drawerStore.setTraceDetailDrawerOpen).not.toHaveBeenCalled();
  });
});

describe("TraceGrid Bookmarked filter", () => {
  it("asks the list for bookmarked traces only when bookmarkedOnly is set", async () => {
    render(<TraceGrid {...baseProps()} bookmarkedOnly />);
    getMock.mockResolvedValueOnce(listResponse());

    await getRows(makeParams());

    expect(getMock).toHaveBeenCalledTimes(1);
    expect(listParams()).toMatchObject({
      project_id: "project-1",
      bookmarked: true,
    });
    // A list-only query param: it never joins the shared filters payload.
    expect(listParams().filters).toBe(JSON.stringify([]));
  });

  it("omits the param without the filter and refetches from page one when it changes", async () => {
    const props = baseProps();
    const { rerender } = render(<TraceGrid {...props} />);
    getMock.mockResolvedValue(listResponse());

    await getRows(makeParams());
    expect(listParams()).not.toHaveProperty("bookmarked");
    const unfilteredSource = gridState.props.serverSideDatasource;

    rerender(<TraceGrid {...props} bookmarkedOnly />);
    expect(gridState.props.serverSideDatasource).not.toBe(unfilteredSource);
    await getRows(makeParams());
    expect(listParams().bookmarked).toBe(true);
    const bookmarkedSource = gridState.props.serverSideDatasource;

    rerender(<TraceGrid {...props} bookmarkedOnly={false} />);
    expect(gridState.props.serverSideDatasource).not.toBe(bookmarkedSource);
    await getRows(makeParams());
    expect(listParams()).not.toHaveProperty("bookmarked");
  });
});
