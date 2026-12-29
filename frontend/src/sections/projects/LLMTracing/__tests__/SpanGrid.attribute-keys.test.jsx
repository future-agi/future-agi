import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "src/utils/test-utils";
import { ATTRIBUTE_KEY_BUDGET_MESSAGE } from "../traceAttributeRequest";

// The span list serves only the attributes of visible custom columns: the
// grid always sends attribute_keys ("[]" included) and refetches when that set
// changes. Same mocked AG Grid and transport as SpanGrid.auto-refresh-backoff.

const {
  getMock,
  gridState,
  resetMetricIds,
  traceGridSetState,
  spanGridSetState,
  drawerStore,
} = vi.hoisted(() => ({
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

const listResponse = () => ({
  data: {
    status: true,
    result: {
      config: [{ id: "span_name", name: "span_name", is_visible: true }],
      table: [
        {
          span_id: "span-1",
          trace_id: "trace-1",
          project_id: "project-1",
          start_time: "2026-08-08T00:00:00Z",
        },
      ],
      metadata: {
        has_more: false,
        next_cursor: null,
        total_rows: 1,
        total_rows_is_lower_bound: false,
      },
      query_complete: true,
      query_status: "complete",
    },
  },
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

const STANDARD = { id: "span_name", groupBy: "Span", isVisible: true };
const CUSTOM = {
  id: "llm.model_name",
  groupBy: "Custom Columns",
  isVisible: true,
};
const COMMA = {
  id: "metadata.path,with-comma",
  groupBy: "Custom Columns",
  isVisible: true,
};

let api;
let rerenderGrid;

const gridProps = () => ({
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

const mountGrid = async (columns, extraProps = {}) => {
  const ref = React.createRef();
  const props = { ...gridProps(), ...extraProps };
  const grid = (cols) => (
    <SpanGrid ref={ref} {...props} columns={cols} compareType="primary" />
  );
  const { rerender } = render(grid(columns));
  rerenderGrid = (cols) => rerender(grid(cols));
  await waitFor(() => expect(gridState.props).not.toBeNull());
  gridState.api = api;
};

// Drive the grid's read of the first page and return the request params.
const readFirstPageParams = async () => {
  getMock.mockImplementationOnce(() => Promise.resolve(listResponse()));
  const params = {
    request: { startRow: 0, endRow: 25, sortModel: [] },
    api,
    success: vi.fn(),
    fail: vi.fn(),
  };
  let pending;
  act(() => {
    pending = gridState.props.serverSideDatasource.getRows(params);
  });
  await act(async () => {
    await pending;
  });
  const [url, config] = getMock.mock.calls.at(-1);
  expect(url).toBe("/spans/list/");
  return config.params;
};

describe("span list attribute_keys", () => {
  beforeEach(() => {
    getMock.mockReset();
    gridState.api = null;
    gridState.props = null;
    api = makeApi();
  });

  it('sends attribute_keys "[]" when no custom column is visible', async () => {
    await mountGrid([STANDARD, { ...CUSTOM, isVisible: false }]);

    const params = await readFirstPageParams();

    expect(params.attribute_keys).toBe("[]");
  });

  it("sends the visible custom column ids as a JSON list", async () => {
    await mountGrid([STANDARD, CUSTOM, COMMA]);

    const params = await readFirstPageParams();

    expect(JSON.parse(params.attribute_keys)).toEqual([
      "llm.model_name",
      "metadata.path,with-comma",
    ]);
  });

  it("sends every visible id past the key budget, without truncating", async () => {
    const many = Array.from({ length: 101 }, (_, index) => ({
      id: `key.${index}`,
      groupBy: "Custom Columns",
      isVisible: true,
    }));
    await mountGrid([STANDARD, ...many]);

    const params = await readFirstPageParams();

    expect(JSON.parse(params.attribute_keys)).toHaveLength(101);
  });

  it("shows the budget message and Edit custom columns, not Retry, on a budget 400", async () => {
    const onEditCustomColumns = vi.fn();
    await mountGrid([STANDARD, CUSTOM], { onEditCustomColumns });
    getMock.mockRejectedValueOnce({
      response: {
        status: 400,
        data: { code: "attribute_keys_over_budget" },
      },
    });
    const params = {
      request: { startRow: 0, endRow: 25, sortModel: [] },
      api,
      success: vi.fn(),
      fail: vi.fn(),
    };
    let pending;
    act(() => {
      pending = gridState.props.serverSideDatasource.getRows(params);
    });
    await act(async () => {
      await pending;
    });

    expect(
      await screen.findByText(ATTRIBUTE_KEY_BUDGET_MESSAGE),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /retry/i })).toBeNull();
    screen.getByRole("button", { name: "Edit custom columns" }).click();
    expect(onEditCustomColumns).toHaveBeenCalledOnce();
  });

  it("rebuilds the datasource when a custom column is shown or hidden", async () => {
    await mountGrid([STANDARD, { ...CUSTOM, isVisible: false }]);
    const hiddenSource = gridState.props.serverSideDatasource;

    rerenderGrid([STANDARD, { ...CUSTOM, isVisible: false }]);
    expect(gridState.props.serverSideDatasource).toBe(hiddenSource);

    rerenderGrid([STANDARD, CUSTOM]);
    await waitFor(() =>
      expect(gridState.props.serverSideDatasource).not.toBe(hiddenSource),
    );
    const params = await readFirstPageParams();
    expect(JSON.parse(params.attribute_keys)).toEqual(["llm.model_name"]);
  });
});
