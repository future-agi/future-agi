/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, userEvent, waitFor } from "src/utils/test-utils";

// Trace bookmarks r3: when the server cut the bookmarked-id set
// (`metadata.bookmark_filter_truncated`), the grid says so above the rows
// instead of silently showing a partial list. Harness copied from
// TraceGrid.bookmark.test.jsx.
//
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
const truncatedResponse = (truncated) => {
  const response = listResponse([
    { trace_id: "trace-1", project_id: "project-1", bookmarked: true },
  ]);
  response.data.result.metadata.bookmark_filter_truncated = truncated;
  return response;
};

const TRUNCATED_NOTE =
  /only the 5,000 most recently bookmarked traces are used by this filter/i;

describe("TraceGrid bookmark filter truncation note", () => {
  it("shows a one-line note above the grid when the bookmark set was cut", async () => {
    render(<TraceGrid {...baseProps()} bookmarkedOnly />);
    getMock.mockResolvedValueOnce(truncatedResponse(true));

    await getRows(makeParams());

    const note = await screen.findByText(TRUNCATED_NOTE);
    expect(note.closest("[role='status']")).not.toBeNull();
  });

  it("shows no note when the bookmark set is complete", async () => {
    render(<TraceGrid {...baseProps()} bookmarkedOnly />);
    getMock.mockResolvedValueOnce(truncatedResponse(false));

    await getRows(makeParams());

    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(1));
    expect(screen.queryByText(TRUNCATED_NOTE)).toBeNull();
  });

  it("clears the note when a later first page is not truncated", async () => {
    const props = baseProps();
    const { rerender } = render(<TraceGrid {...props} bookmarkedOnly />);
    getMock.mockResolvedValueOnce(truncatedResponse(true));
    await getRows(makeParams());
    expect(await screen.findByText(TRUNCATED_NOTE)).toBeTruthy();

    rerender(<TraceGrid {...props} bookmarkedOnly={false} />);
    getMock.mockResolvedValueOnce(listResponse());
    await getRows(makeParams());

    await waitFor(() => expect(screen.queryByText(TRUNCATED_NOTE)).toBeNull());
  });
});
