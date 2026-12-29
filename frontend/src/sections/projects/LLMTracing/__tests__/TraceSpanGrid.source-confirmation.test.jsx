import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "src/utils/test-utils";
import { QUERY_FAILED_RETRY_MESSAGE } from "src/utils/queryReadState";

// The trace/span list may start from the project source this browser
// remembered, before project detail confirms it (a stale hint can be wrong).
// Until it is confirmed, nothing from that read may reach the page: no rows,
// columns, canonical or pending column refs, store totals, Skills offer or
// error state. Confirming must publish the held read without sending it again.
// Same mocked AG Grid and transport as TraceSpanGrid.cursor-continuation.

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
import { OBSERVE_LIST_REFRESH_EVENT } from "../../observeEvents";

const TRACE_ROW = { trace_id: "trace-1", project_id: "project-1" };
const SPAN_ROW = {
  span_id: "span-1",
  trace_id: "trace-1",
  project_id: "project-1",
  start_time: "2026-08-08T00:00:00Z",
};
const CUSTOM_COLUMN = {
  id: "attr.custom",
  name: "attr.custom",
  groupBy: "Custom Columns",
  isVisible: true,
};

// One page with an authoritative config and a positive Skills probe.
const heldResponse = ({ row, configId, skillLinks = true }) => ({
  data: {
    status: true,
    result: {
      config: [{ id: configId, name: configId, is_visible: true }],
      table: [row],
      metadata: {
        has_more: false,
        next_cursor: null,
        total_rows: 1,
        total_rows_is_lower_bound: false,
        ...(skillLinks ? { skill_links_exist: true } : {}),
      },
      query_complete: true,
      query_status: "complete",
    },
  },
});

const makeParams = () => ({
  request: { startRow: 0, endRow: 25, sortModel: [] },
  api: {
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
  },
  success: vi.fn(),
  fail: vi.fn(),
});

const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((accept, decline) => {
    resolve = accept;
    reject = decline;
  });
  return { promise, resolve, reject };
};

// Let a settled transport run through getRows up to the hold (or past it).
const flushRead = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

// A dropped read settles only through its hold's release. Race it against a
// short wait, so a missing release fails the assertion at once instead of
// hanging until the test timeout.
const settleRead = async (read) => {
  let outcome;
  await act(async () => {
    outcome = await Promise.race([
      read.then(() => "settled"),
      new Promise((resolve) => setTimeout(() => resolve("pending"), 20)),
    ]);
  });
  return outcome;
};

// The page's Skills handler records the offer here, once per project
// (LLMTracingView handleSkillLinksExist). The grid stand-in below does the
// same, so the storage checks see the write a published probe causes.
const SKILLS_OFFERED_KEY = "observe-skills-column-offered:project-1";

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
  onSkillLinksExist: vi.fn((exists) => {
    if (exists) window.localStorage.setItem(SKILLS_OFFERED_KEY, "1");
  }),
  pendingCustomColumnsRef: { current: [CUSTOM_COLUMN] },
  canonicalOrderRef: { current: ["before"] },
  canonicalColumnsRef: { current: [{ id: "before", isVisible: true }] },
});

const totalsWrites = (setState) =>
  setState.mock.calls.filter(([state]) => "totalRowCount" in state);

const KINDS = {
  trace: {
    Grid: TraceGrid,
    row: TRACE_ROW,
    configId: "trace_name",
    storeSetState: traceGridSetState,
  },
  span: {
    Grid: SpanGrid,
    row: SPAN_ROW,
    configId: "span_name",
    storeSetState: spanGridSetState,
  },
};

// Storage writes made after the list response arrived (mount-time writes are
// not this read's).
let storageWrites;
// The icon library caches its own counter whenever an icon loads; that write
// is timing-dependent and not a grid side effect.
const gridStorageWrites = () =>
  storageWrites.mock.calls.filter(
    ([key]) => !String(key).startsWith("iconify"),
  );

// Mount the grid, start its first-page read, and settle the transport. The
// read is left un-awaited: while unconfirmed it is held, not finished.
const startRead = async (kind, { response = "resolve", ...overrides } = {}) => {
  const { Grid, row, configId } = KINDS[kind];
  const transport = deferred();
  getMock.mockReturnValueOnce(transport.promise);
  const props = gridProps();
  const ref = React.createRef();
  const subject = (extra = {}) => (
    <Grid
      ref={ref}
      {...props}
      {...(kind === "trace" ? { projectId: "project-1" } : {})}
      compareType="primary"
      {...overrides}
      {...extra}
    />
  );
  const view = render(subject());
  await waitFor(() => expect(gridState.props).not.toBeNull());
  const params = makeParams();
  gridState.api = params.api;
  let read;
  act(() => {
    read = gridState.props.serverSideDatasource.getRows(params);
  });
  await waitFor(() => expect(getMock).toHaveBeenCalledOnce());
  storageWrites.mockClear();
  await act(async () => {
    if (response === "resolve") {
      transport.resolve(heldResponse({ row, configId }));
    } else {
      transport.reject(new Error("list failed"));
    }
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  return {
    params,
    props,
    read,
    rerender: (extra) => view.rerender(subject(extra)),
    unmount: view.unmount,
  };
};

const expectNothingPublished = ({ kind, params, props }) => {
  expect(params.success).not.toHaveBeenCalled();
  expect(props.setColumns).not.toHaveBeenCalled();
  expect(props.onSkillLinksExist).not.toHaveBeenCalled();
  expect(props.canonicalOrderRef.current).toEqual(["before"]);
  expect(props.canonicalColumnsRef.current).toEqual([
    { id: "before", isVisible: true },
  ]);
  expect(props.pendingCustomColumnsRef.current).toEqual([CUSTOM_COLUMN]);
  expect(totalsWrites(KINDS[kind].storeSetState)).toEqual([]);
  expect(drawerStore.setVisibleTraces).not.toHaveBeenCalled();
  expect(drawerStore.setVisibleSpanTraces).not.toHaveBeenCalled();
};

describe("trace/span list read before the project source is confirmed", () => {
  let consoleError;

  beforeEach(() => {
    getMock.mockReset();
    gridState.api = null;
    gridState.props = null;
    resetMetricIds.mockReset();
    traceGridSetState.mockReset();
    spanGridSetState.mockReset();
    drawerStore.setVisibleTraces.mockClear();
    drawerStore.setVisibleSpanTraces.mockClear();
    window.localStorage.clear();
    storageWrites = vi.spyOn(Storage.prototype, "setItem");
    consoleError = vi.spyOn(console, "error");
  });

  afterEach(() => {
    storageWrites.mockRestore();
    consoleError.mockRestore();
  });

  it("holds every trace grid side effect while unconfirmed", async () => {
    const subject = await startRead("trace", { sourceConfirmed: false });

    expectNothingPublished({ kind: "trace", ...subject });
    expect(subject.params.fail).not.toHaveBeenCalled();
    expect(gridStorageWrites()).toEqual([]);
  });

  it("publishes the held trace read once on confirmation, without a new request", async () => {
    const { params, props, read, rerender } = await startRead("trace", {
      sourceConfirmed: false,
    });

    rerender({ sourceConfirmed: true });
    await act(async () => {
      await read;
    });

    expect(getMock).toHaveBeenCalledOnce();
    expect(params.success).toHaveBeenCalledOnce();
    expect(params.success).toHaveBeenCalledWith({
      rowData: [TRACE_ROW],
      rowCount: 1,
    });
    expect(params.fail).not.toHaveBeenCalled();
    expect(props.setColumns).toHaveBeenCalledOnce();
    expect(props.setColumns.mock.calls[0][0]).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ id: "trace_name" }),
        expect.objectContaining({ id: CUSTOM_COLUMN.id }),
      ]),
    );
    expect(props.pendingCustomColumnsRef.current).toEqual([]);
    expect(props.canonicalOrderRef.current).toEqual(["trace_name"]);
    expect(props.onSkillLinksExist).toHaveBeenCalledOnce();
    expect(props.onSkillLinksExist).toHaveBeenCalledWith(true);
    expect(storageWrites).toHaveBeenCalledWith(SKILLS_OFFERED_KEY, "1");
    expect(totalsWrites(traceGridSetState)).toHaveLength(1);
  });

  // The span grid has the same release, error-hold and auto-refresh paths.
  describe.each(["trace", "span"])("%s grid", (kind) => {
    it("drops a held read when the datasource is rebuilt", async () => {
      const subject = await startRead(kind, { sourceConfirmed: false });

      // A confirmed simulator source disables the list, which rebuilds it.
      subject.rerender({ sourceConfirmed: false, enabled: false });
      expect(await settleRead(subject.read)).toBe("settled");
      subject.rerender({ sourceConfirmed: true, enabled: false });
      await flushRead();

      expectNothingPublished({ kind, ...subject });
      // The dropped read still frees its AG Grid slot.
      expect(subject.params.fail).toHaveBeenCalledOnce();
      expect(getMock).toHaveBeenCalledOnce();
    });

    // Props that rebuild the datasource while the source stays unconfirmed:
    // the trace grid's projectId and the span grid's filters are both part of
    // selectionQueryKey, hence of filterRequestKey, the datasource memo's dep.
    // (The span grid reads its project from the route, fixed in this file.)
    it("drops a held read when the request props change, then publishes only the new read", async () => {
      const rebuilt = {
        trace: { projectId: "project-2" },
        span: { filters: [{ column_id: "status_new" }] },
      }[kind];
      const newRow = {
        trace: { ...TRACE_ROW, trace_id: "trace-2", project_id: "project-2" },
        span: { ...SPAN_ROW, span_id: "span-2" },
      }[kind];
      const oldConfigId = KINDS[kind].configId;
      const subject = await startRead(kind, { sourceConfirmed: false });
      const { params, props } = subject;

      // Guard: releaseHeldRequests() in the dataSource useMemo. Without it
      // the old read stays pending forever (settleRead reports "pending") and
      // would publish its rows, columns and Skills offer on confirmation.
      subject.rerender({ sourceConfirmed: false, ...rebuilt });
      expect(await settleRead(subject.read)).toBe("settled");
      expectNothingPublished({ kind, ...subject });
      expect(params.fail).toHaveBeenCalledOnce();
      expect(gridStorageWrites()).toEqual([]);
      expect(getMock).toHaveBeenCalledOnce();

      // AG Grid asks the rebuilt datasource for the new props' first page.
      const transport = deferred();
      getMock.mockReturnValueOnce(transport.promise);
      const nextParams = makeParams();
      gridState.api = nextParams.api;
      let nextRead;
      act(() => {
        nextRead = gridState.props.serverSideDatasource.getRows(nextParams);
      });
      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2));
      const sent = getMock.mock.calls[1][1].params;
      if (kind === "trace") {
        expect(sent.project_id).toBe("project-2");
      } else {
        expect(sent.filters).toContain("status_new");
      }
      await act(async () => {
        transport.resolve(
          heldResponse({ row: newRow, configId: "fresh_name" }),
        );
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      // The new read is held too: still nothing published.
      expectNothingPublished({ kind, params: nextParams, props });
      expect(gridStorageWrites()).toEqual([]);

      subject.rerender({ sourceConfirmed: true, ...rebuilt });
      await act(async () => {
        await nextRead;
      });

      expect(nextParams.success).toHaveBeenCalledOnce();
      expect(nextParams.success).toHaveBeenCalledWith({
        rowData: [newRow],
        rowCount: 1,
      });
      // Nothing of the old read: no success, no second failure, and its
      // config id never reaches the columns or the canonical order.
      expect(params.success).not.toHaveBeenCalled();
      expect(params.fail).toHaveBeenCalledOnce();
      expect(props.setColumns).toHaveBeenCalledOnce();
      expect(JSON.stringify(props.setColumns.mock.calls)).not.toContain(
        oldConfigId,
      );
      expect(props.canonicalOrderRef.current).toEqual(["fresh_name"]);
      if (kind === "trace") {
        // Only the trace grid runs the Skills probe; it fires once, for the
        // new read.
        expect(props.onSkillLinksExist).toHaveBeenCalledOnce();
        expect(
          storageWrites.mock.calls.filter(
            ([key]) => key === SKILLS_OFFERED_KEY,
          ),
        ).toHaveLength(1);
      } else {
        expect(props.onSkillLinksExist).not.toHaveBeenCalled();
      }
      expect(totalsWrites(KINDS[kind].storeSetState)).toHaveLength(1);
      expect(getMock).toHaveBeenCalledTimes(2);
    });

    it("drops a held read when the grid unmounts", async () => {
      const subject = await startRead(kind, { sourceConfirmed: false });

      subject.unmount();
      expect(await settleRead(subject.read)).toBe("settled");

      expectNothingPublished({ kind, ...subject });
      expect(gridStorageWrites()).toEqual([]);
      expect(
        consoleError.mock.calls
          .map((args) => args.join(" "))
          .filter((text) =>
            /unmounted component|not wrapped in act/i.test(text),
          ),
      ).toEqual([]);
    });

    // Both grids show a failed read as QUERY_FAILED_RETRY_MESSAGE: the trace
    // grid's read message, the span grid's "error" read state.
    it("shows no error for a failed held read until confirmation", async () => {
      const { params, read, rerender } = await startRead(kind, {
        sourceConfirmed: false,
        response: "reject",
      });

      expect(params.fail).not.toHaveBeenCalled();
      expect(screen.queryByText(QUERY_FAILED_RETRY_MESSAGE)).toBeNull();

      rerender({ sourceConfirmed: true });
      await act(async () => {
        await read;
      });

      expect(params.fail).toHaveBeenCalledOnce();
      expect(params.success).not.toHaveBeenCalled();
      expect(screen.getByText(QUERY_FAILED_RETRY_MESSAGE)).toBeInTheDocument();
    });

    it("drops a failed held read when a simulator source disables the list", async () => {
      const { params, read, rerender } = await startRead(kind, {
        sourceConfirmed: false,
        response: "reject",
      });

      rerender({ sourceConfirmed: false, enabled: false });
      expect(await settleRead(read)).toBe("settled");

      expect(screen.queryByText(QUERY_FAILED_RETRY_MESSAGE)).toBeNull();
      expect(params.api.showNoRowsOverlay).not.toHaveBeenCalled();
      expect(params.success).not.toHaveBeenCalled();
      // Only the slot release, not an error state.
      expect(params.fail).toHaveBeenCalledOnce();
    });

    it("skips the auto refresh while a read is held", async () => {
      const { params, read, rerender } = await startRead(kind, {
        sourceConfirmed: false,
      });

      act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));
      expect(params.api.refreshServerSide).not.toHaveBeenCalled();
      expect(getMock).toHaveBeenCalledOnce();

      rerender({ sourceConfirmed: true });
      await act(async () => {
        await read;
      });
      expect(params.success).toHaveBeenCalledOnce();

      act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));
      expect(params.api.refreshServerSide).toHaveBeenCalledWith({
        purge: false,
      });
    });
  });

  it("publishes at once when the source needs no confirmation", async () => {
    // UserTraceTab and other callers omit the prop.
    const { params, props } = await startRead("trace");

    expect(params.success).toHaveBeenCalledOnce();
    expect(props.setColumns).toHaveBeenCalledOnce();
    expect(props.onSkillLinksExist).toHaveBeenCalledWith(true);
    expect(storageWrites).toHaveBeenCalledWith(SKILLS_OFFERED_KEY, "1");
    expect(totalsWrites(traceGridSetState)).toHaveLength(1);
  });

  it("holds the span grid's columns and totals until confirmation", async () => {
    const subject = await startRead("span", { sourceConfirmed: false });

    expectNothingPublished({ kind: "span", ...subject });
    expect(subject.params.fail).not.toHaveBeenCalled();

    subject.rerender({ sourceConfirmed: true });
    await act(async () => {
      await subject.read;
    });

    expect(getMock).toHaveBeenCalledOnce();
    expect(subject.params.success).toHaveBeenCalledOnce();
    expect(subject.props.setColumns).toHaveBeenCalledOnce();
    expect(subject.props.setColumns.mock.calls[0][0]).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ id: "span_name" }),
        expect.objectContaining({ id: CUSTOM_COLUMN.id }),
      ]),
    );
    expect(totalsWrites(spanGridSetState)).toHaveLength(1);
  });
});
