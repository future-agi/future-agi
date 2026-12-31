import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, userEvent, waitFor } from "src/utils/test-utils";

const { enqueueSnackbarMock, getMock, gridState, sessionStoreState } =
  vi.hoisted(() => ({
    enqueueSnackbarMock: vi.fn(),
    getMock: vi.fn(),
    gridState: { props: null, api: null, drawer: null },
    sessionStoreState: {
      toggledNodes: [],
      selectAll: false,
      totalRowCount: null,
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
      return <div data-testid="session-grid" />;
    },
  );
  return { AgGridReact };
});
vi.mock("src/styles/clean-data-table.css", () => ({}));
vi.mock("src/utils/utils", () => ({ getRandomId: () => "column" }));
vi.mock("src/sections/develop-detail/Common/TotalRowsStatusBar", () => ({
  default: () => null,
}));
vi.mock("src/utils/axios", () => ({
  readQuery: (...args) => getMock(...args),
  default: { get: (...args) => getMock(...args) },
  endpoints: {
    project: { projectSessionList: () => "/sessions/list/" },
  },
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => enqueueSnackbarMock(...args),
}));
vi.mock("../../TracesDrawer/TracesDrawer", () => ({
  default: (props) => {
    gridState.drawer = props;
    return null;
  },
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace-1" }),
}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("../common", () => ({
  getSessionListColumnDef: (column) => ({ field: column.id }),
  initialVisibility: { session_id: true },
  mergeNonCustomColumns: (_current, incoming) => incoming,
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: { observeSessionidClicked: "session" },
  trackEvent: vi.fn(),
}));
vi.mock("src/routes/hooks/use-url-state", () => ({
  useUrlState: () => ["day", vi.fn()],
}));
vi.mock("../../UsersView/common", () => ({
  userTraceRowHeightMapping: { Short: { height: 40 } },
}));
vi.mock("src/sections/projects/LLMTracing/common", () => ({
  normalizeConfigKeys: (config) => config || [],
  toBackendFilters: (filters) => filters,
}));
vi.mock("../ReplaySessions/store", () => {
  const useSessionsGridStore = { setState: vi.fn() };
  return {
    useSessionsGridStore,
    useSessionsGridStoreShallow: (selector) => selector(sessionStoreState),
  };
});

import SessionGrid from "../Session-grid";
import * as listCursorPagination from "src/utils/listCursorPagination";
import { OBSERVE_LIST_REFRESH_EVENT } from "../../observeEvents";
import { rereadTopics } from "../../../topics/explore/observe/observeTopicColumn";
import { useTopicFilterMeta } from "../../../topics/explore/topicFilterStore";
import { ATTRIBUTE_KEY_BUDGET } from "src/api/contracts/filter-contract";
import { ATTRIBUTE_KEY_BUDGET_MESSAGE } from "src/sections/projects/LLMTracing/traceAttributeRequest";

const sessionResponse = ({
  rows = [],
  hasMore,
  nextCursor,
  totalRows = rows.length,
  lowerBound = false,
  queryComplete,
  queryStatus,
} = {}) => {
  const metadata = {
    total_rows: totalRows,
    total_rows_is_lower_bound: lowerBound,
  };
  if (hasMore !== undefined) metadata.has_more = hasMore;
  if (nextCursor !== undefined) metadata.next_cursor = nextCursor;
  if (queryComplete !== undefined) metadata.query_complete = queryComplete;
  if (queryStatus !== undefined) metadata.query_status = queryStatus;
  return {
    data: {
      result: {
        config: [],
        table: rows,
        metadata,
      },
    },
  };
};

const row = (number) => ({ session_id: `session-${number}` });

const renderGrid = (props = {}) =>
  render(
    <SessionGrid
      ref={React.createRef()}
      updateObj={{ session_id: true }}
      columns={[{ id: "session_id", isVisible: true }]}
      setColumns={vi.fn()}
      filters={[{ column_id: "created_at" }]}
      projectId="project-1"
      cellHeight="Short"
      onSelectionChanged={vi.fn()}
      className=""
      onGridReady={vi.fn()}
      {...props}
    />,
  );

const makeParams = ({ startRow = 0, sortModel = [] } = {}) => {
  let currentPage = Math.floor(startRow / 25);
  let renderedNodes = [];
  let paintedRows = true;
  let paintedSignature = `page-${currentPage + 1}`;
  const api = {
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
    paginationGetCurrentPage: vi.fn(() => currentPage),
    paginationGoToFirstPage: vi.fn(),
    paginationGoToPage: vi.fn((nextPage) => {
      currentPage = nextPage;
    }),
    showNoRowsOverlay: vi.fn(),
    refreshServerSide: vi.fn(),
    retryServerSideLoads: vi.fn(),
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
    request: { startRow, endRow: startRow + 25, sortModel },
    api,
    success: vi.fn(({ rowData = [] }) => {
      renderedNodes = rowData.map((data) => ({
        data,
        id: data.session_id,
      }));
      paintedSignature = `page-${currentPage + 1}`;
    }),
    fail: vi.fn(),
  };
};

const getRows = async (params) => {
  gridState.api = params.api;
  await act(async () => {
    await gridState.props.serverSideDatasource.getRows(params);
  });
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

const completionGrid = async (datasource) => {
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
      columnDefs: [{ field: "session_id" }],
      rowModelType: "serverSide",
      cacheBlockSize: 25,
      serverSideInitialRowCount: 5,
      maxConcurrentDatasourceRequests: 1,
      rowSelection: { mode: "multiRow" },
      suppressServerSideFullWidthLoadingRow: true,
      serverSideDatasource: track(datasource),
    });
    gridState.api = api;
  });
  return {
    api,
    reads,
    replace: (source) =>
      act(() => api.setGridOption("serverSideDatasource", track(source))),
    close: () => {
      act(() => api.destroy());
      host.remove();
    },
  };
};

describe("SessionGrid completion regression", () => {
  beforeEach(() => {
    getMock.mockReset();
    enqueueSnackbarMock.mockReset();
    gridState.props = null;
    gridState.api = null;
  });

  const userFilter = {
    column_id: "user_id",
    filter_config: {
      filter_type: "text",
      filter_op: "equals",
      filter_value: "shared@example.test",
    },
  };
  const today = [
    userFilter,
    {
      column_id: "created_at",
      filter_config: {
        filter_type: "datetime",
        filter_op: "between",
        filter_value: ["2026-09-09T00:00:00Z", "2026-09-09T23:59:59Z"],
      },
    },
  ];
  const pastSevenDays = [
    userFilter,
    {
      column_id: "created_at",
      filter_config: {
        filter_type: "datetime",
        filter_op: "between",
        filter_value: ["2026-09-03T00:00:00Z", "2026-09-09T23:59:59Z"],
      },
    },
  ];
  const subject = (props, filters) => (
    <SessionGrid
      updateObj={{ session_id: true }}
      columns={[{ id: "session_id", isVisible: true }]}
      projectId={null}
      cellHeight="Short"
      {...props}
      filters={filters}
    />
  );

  it.each(["success", "failure"])(
    "releases the real concurrency-one queue before cancelled transport late %s",
    async (outcome) => {
      const old = deferredCompletion();
      const current = deferredCompletion();
      getMock
        .mockReturnValueOnce(old.promise)
        .mockReturnValueOnce(current.promise);
      const props = { ref: React.createRef(), setColumns: vi.fn() };
      const view = render(subject(props, today));
      const grid = await completionGrid(gridState.props.serverSideDatasource);
      try {
        await waitFor(() => expect(getMock).toHaveBeenCalledOnce());
        const oldSignal = getMock.mock.calls[0][1].signal;
        view.rerender(subject(props, pastSevenDays));
        // Let the real AG Grid loader dispatch the new range, not the test.
        grid.replace(gridState.props.serverSideDatasource);
        expect(oldSignal.aborted).toBe(true);
        await act(async () => {
          await grid.reads[0].settled;
        });
        await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2));
        expect(grid.reads[0].fail).toHaveBeenCalledOnce();
        expect(grid.reads[0].success).not.toHaveBeenCalled();
        expect(JSON.parse(getMock.mock.calls[1][1].params.filters)).toEqual(
          pastSevenDays,
        );
        expect(getMock.mock.calls[1][1].params).not.toHaveProperty(
          "project_id",
        );
        await act(async () => {
          if (outcome === "success") old.resolve(sessionResponse());
          else old.reject(new Error("obsolete transport failure"));
          await grid.reads[0].settled;
        });
        expect(enqueueSnackbarMock).not.toHaveBeenCalled();
        expect(grid.api.getDisplayedRowAtIndex(0)?.data).toBeUndefined();
        expect(grid.reads[1].success).not.toHaveBeenCalled();
        expect(grid.reads[1].fail).not.toHaveBeenCalled();
        await act(async () => {
          current.resolve(sessionResponse({ rows: [row(99)], hasMore: false }));
          await grid.reads[1].settled;
        });
        expect(grid.api.getDisplayedRowAtIndex(0)?.data).toEqual(row(99));
        expect(grid.reads[0].fail).toHaveBeenCalledOnce();
        expect(grid.reads[0].success).not.toHaveBeenCalled();
        expect(grid.reads[1].success).toHaveBeenCalledOnce();
        expect(grid.reads[1].fail).not.toHaveBeenCalled();
      } finally {
        grid.close();
        await act(async () => {
          old.resolve(sessionResponse());
          current.resolve(sessionResponse({ rows: [row(99)], hasMore: false }));
          await Promise.all(grid.reads.map((read) => read.settled));
        });
      }
    },
  );

  it.each(["success", "failure"])(
    "completes stale page %s without changing replacement state",
    async (outcome) => {
      const old = deferredCompletion();
      const current = deferredCompletion();
      const loadPage = vi
        .spyOn(listCursorPagination, "loadExactListPage")
        .mockReturnValueOnce(old.promise);
      getMock.mockReturnValueOnce(current.promise);
      const props = { ref: React.createRef(), setColumns: vi.fn() };
      const view = render(subject(props, today));
      const grid = await completionGrid(gridState.props.serverSideDatasource);
      try {
        await waitFor(() => expect(loadPage).toHaveBeenCalledOnce());
        view.rerender(subject(props, pastSevenDays));
        grid.replace(gridState.props.serverSideDatasource);
        props.setColumns.mockClear();
        await act(async () => {
          if (outcome === "success")
            old.resolve({ rows: [], response: { data: {} }, isLastPage: true });
          else old.reject(new Error("obsolete page failure"));
          await grid.reads[0].settled;
        });
        expect(enqueueSnackbarMock).not.toHaveBeenCalled();
        expect(props.setColumns).not.toHaveBeenCalled();
        expect(grid.reads[0].success).not.toHaveBeenCalled();
        expect(grid.reads[0].fail).toHaveBeenCalledOnce();
        await waitFor(() => expect(grid.reads).toHaveLength(2));
        await act(async () => {
          current.resolve(sessionResponse({ rows: [row(99)], hasMore: false }));
          await grid.reads[1].settled;
        });
        expect(grid.api.getDisplayedRowAtIndex(0)?.data).toEqual(row(99));
        expect(grid.reads[1].success).toHaveBeenCalledOnce();
        expect(grid.reads[1].fail).not.toHaveBeenCalled();
      } finally {
        grid.close();
        await act(async () => {
          old.resolve({ rows: [], response: { data: {} }, isLastPage: true });
          current.resolve(sessionResponse({ rows: [row(99)], hasMore: false }));
          await Promise.all(grid.reads.map((read) => read.settled));
        });
        loadPage.mockRestore();
      }
    },
  );

  it("discards a queued manual reload when filters advance the generation", async () => {
    const old = deferredCompletion();
    const loadPage = vi
      .spyOn(listCursorPagination, "loadExactListPage")
      .mockReturnValueOnce(old.promise);
    getMock.mockResolvedValue(
      sessionResponse({ rows: [row(99)], hasMore: false, nextCursor: null }),
    );
    const props = { ref: React.createRef(), setColumns: vi.fn() };
    const view = render(subject(props, today));
    const grid = await completionGrid(gridState.props.serverSideDatasource);
    const refresh = vi.spyOn(grid.api, "refreshServerSide");
    try {
      await waitFor(() => expect(loadPage).toHaveBeenCalledOnce());
      act(() => window.dispatchEvent(new Event("observe-refresh")));
      view.rerender(subject(props, pastSevenDays));
      grid.replace(gridState.props.serverSideDatasource);
      await act(async () => {
        old.resolve({ rows: [], response: { data: {} }, isLastPage: true });
        await grid.reads[0].settled;
      });
      await waitFor(() =>
        expect(grid.api.getDisplayedRowAtIndex(0)?.data).toEqual(row(99)),
      );
      expect(refresh).not.toHaveBeenCalled();
      expect(getMock).toHaveBeenCalledOnce();
      expect(JSON.parse(getMock.mock.calls[0][1].params.filters)).toEqual(
        pastSevenDays,
      );
      expect(grid.reads[0].fail).toHaveBeenCalledOnce();
      expect(grid.reads[0].success).not.toHaveBeenCalled();
      expect(enqueueSnackbarMock).not.toHaveBeenCalled();
    } finally {
      grid.close();
      await act(async () => {
        old.resolve({ rows: [], response: { data: {} }, isLastPage: true });
        await Promise.all(grid.reads.map((read) => read.settled));
      });
      refresh.mockRestore();
      loadPage.mockRestore();
    }
  });

  it("shows an error instead of endless placeholders when the store is down, and Retry reads again", async () => {
    getMock.mockRejectedValueOnce({ response: { status: 503, data: {} } });
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());
    const grid = await completionGrid(gridState.props.serverSideDatasource);
    try {
      await waitFor(() => expect(grid.reads).toHaveLength(1));
      await act(async () => grid.reads[0].settled);
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent("Couldn't load sessions");
      // The placeholders stay mounted for Retry, but out of sight.
      expect(screen.getByTestId("session-grid").parentElement).toHaveStyle({
        display: "none",
      });

      getMock.mockResolvedValueOnce(
        sessionResponse({ rows: [row(1)], hasMore: false }),
      );
      await userEvent.click(screen.getByRole("button", { name: "Retry" }));
      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2));
      await act(async () => grid.reads[1].settled);
      expect(grid.api.getDisplayedRowAtIndex(0)?.data).toEqual(row(1));
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();

      // AG Grid drops the rows of a block whose refresh fails, so that is an
      // error to show as well.
      getMock.mockRejectedValueOnce({ response: { status: 503, data: {} } });
      act(() => window.dispatchEvent(new Event("observe-refresh")));
      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(3));
      await act(async () => grid.reads[2].settled);
      expect(grid.api.getDisplayedRowAtIndex(0)?.data).toBeUndefined();
      expect(await screen.findByRole("alert")).toBeInTheDocument();
    } finally {
      grid.close();
    }
  });

  it("does not let an already-dead API release another read's refresh guard", async () => {
    const current = deferredCompletion();
    getMock.mockReturnValueOnce(current.promise);
    renderGrid();
    const params = makeParams();
    gridState.api = params.api;
    let read;
    act(() => {
      read = gridState.props.serverSideDatasource.getRows(params);
    });
    try {
      await waitFor(() => expect(getMock).toHaveBeenCalledOnce());
      const dead = makeParams();
      dead.api.isDestroyed = () => true;
      await getRows(dead);
      gridState.api = params.api;
      act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));
      expect.soft(params.api.refreshServerSide).not.toHaveBeenCalled();
      expect.soft(dead.fail).toHaveBeenCalledOnce();
      expect(dead.success).not.toHaveBeenCalled();
      expect(getMock).toHaveBeenCalledOnce();
    } finally {
      await act(async () => {
        current.resolve(sessionResponse({ rows: [row(99)], hasMore: false }));
        await read;
      });
    }
  });
});

describe("SessionGrid refresh cache regression", () => {
  beforeEach(() => {
    getMock.mockReset();
    enqueueSnackbarMock.mockReset();
    gridState.props = null;
    gridState.api = null;
  });

  it("does not refresh a remounted grid through a reused forwarded ref after cancellation", async () => {
    const old = deferredCompletion();
    const current = deferredCompletion();
    getMock
      .mockReturnValueOnce(old.promise)
      .mockReturnValueOnce(current.promise);
    const ref = React.createRef();
    const oldView = renderGrid({ ref });
    const oldParams = makeParams();
    let oldDestroyed = false;
    oldParams.api.isDestroyed = () => oldDestroyed;
    gridState.api = oldParams.api;
    let oldRead;
    let currentRead;
    let currentView;
    act(() => {
      oldRead = gridState.props.serverSideDatasource.getRows(oldParams);
    });
    try {
      await waitFor(() => expect(getMock).toHaveBeenCalledOnce());
      const oldSignal = getMock.mock.calls[0][1].signal;
      // Keep the real cancellable page wrapper: the obsolete transport itself
      // stays unresolved while React unmounts/remounts with the same parent ref.
      act(() => window.dispatchEvent(new Event("observe-refresh")));
      expect(oldSignal.aborted).toBe(true);
      oldView.unmount();
      oldDestroyed = true;
      expect(ref.current).toBeNull();
      const currentParams = makeParams();
      gridState.api = currentParams.api;
      currentView = renderGrid({ ref, projectId: "project-2" });
      expect(ref.current.api).toBe(currentParams.api);
      act(() => {
        currentRead =
          gridState.props.serverSideDatasource.getRows(currentParams);
      });

      await act(async () => {
        await oldRead;
      });
      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2));
      expect(currentParams.api.refreshServerSide).not.toHaveBeenCalled();
      expect(currentParams.api.paginationGoToFirstPage).not.toHaveBeenCalled();
      expect(oldParams.fail).toHaveBeenCalledOnce();
      expect(oldParams.success).not.toHaveBeenCalled();
      expect(currentParams.success).not.toHaveBeenCalled();
      expect(currentParams.fail).not.toHaveBeenCalled();
      expect(getMock.mock.calls[1][1].params.project_id).toBe("project-2");
      expect(getMock.mock.calls[1][1].signal.aborted).toBe(false);
      expect(enqueueSnackbarMock).not.toHaveBeenCalled();

      await act(async () => {
        old.resolve(
          sessionResponse({ rows: [row(1)], hasMore: false, nextCursor: null }),
        );
        current.resolve(
          sessionResponse({
            rows: [row(99)],
            hasMore: false,
            nextCursor: null,
          }),
        );
        await currentRead;
      });
      expect(currentParams.success).toHaveBeenCalledExactlyOnceWith({
        rowData: [row(99)],
        rowCount: 1,
      });
      expect(oldParams.fail).toHaveBeenCalledOnce();
      expect(oldParams.success).not.toHaveBeenCalled();
      expect(currentParams.api.refreshServerSide).not.toHaveBeenCalled();
    } finally {
      oldView.unmount();
      currentView?.unmount();
      await act(async () => {
        old.resolve(sessionResponse());
        current.resolve(
          sessionResponse({
            rows: [row(99)],
            hasMore: false,
            nextCursor: null,
          }),
        );
        await Promise.all([oldRead, currentRead]);
      });
    }
  });

  it.each(["observe-refresh", OBSERVE_LIST_REFRESH_EVENT])(
    "%s rereads the same query and keeps real grid rows until an exact empty replacement",
    async (eventName) => {
      const replacement = deferredCompletion();
      getMock
        .mockResolvedValueOnce(
          sessionResponse({ rows: [row(1)], hasMore: false, nextCursor: null }),
        )
        .mockReturnValueOnce(replacement.promise);
      renderGrid();
      const datasource = gridState.props.serverSideDatasource;
      const grid = await completionGrid(datasource);
      const refresh = vi.spyOn(grid.api, "refreshServerSide");
      try {
        await waitFor(() =>
          expect(grid.api.getDisplayedRowAtIndex(0)?.data).toEqual(row(1)),
        );
        expect(getMock).toHaveBeenCalledOnce();

        act(() => window.dispatchEvent(new Event(eventName)));
        await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2));
        expect(refresh).toHaveBeenCalledExactlyOnceWith({ purge: false });
        expect(gridState.props.serverSideDatasource).toBe(datasource);
        expect(gridState.props.loading).toBe(false);
        expect(grid.api.getDisplayedRowAtIndex(0)?.data).toEqual(row(1));
        expect(grid.reads[1].success).not.toHaveBeenCalled();
        expect(getMock.mock.calls[1][1].params).toEqual(
          getMock.mock.calls[0][1].params,
        );

        await act(async () => {
          replacement.resolve(
            sessionResponse({ rows: [], hasMore: false, nextCursor: null }),
          );
          await grid.reads[1].settled;
        });
        expect(grid.reads[1].success).toHaveBeenCalledExactlyOnceWith({
          rowData: [],
          rowCount: 0,
        });
        expect(grid.reads[1].fail).not.toHaveBeenCalled();
        expect(grid.api.getDisplayedRowCount()).toBe(0);
        expect(enqueueSnackbarMock).not.toHaveBeenCalled();
      } finally {
        grid.close();
        await act(async () => {
          replacement.resolve(
            sessionResponse({ rows: [], hasMore: false, nextCursor: null }),
          );
          await Promise.all(grid.reads.map((read) => read.settled));
        });
        refresh.mockRestore();
      }
    },
  );

  it("retains cached reads and page-2 cursors until manual reload, while auto refresh stays paused", async () => {
    const firstRows = Array.from({ length: 25 }, (_, index) => row(index));
    getMock
      .mockResolvedValueOnce(
        sessionResponse({
          rows: firstRows,
          hasMore: true,
          nextCursor: "opaque-page-2",
        }),
      )
      .mockResolvedValueOnce(
        sessionResponse({ rows: [row(25)], hasMore: false, nextCursor: null }),
      )
      .mockResolvedValueOnce(
        sessionResponse({ rows: [row(99)], hasMore: false, nextCursor: null }),
      );
    renderGrid();
    const first = makeParams();
    await getRows(first);
    await getRows(first);
    expect(getMock).toHaveBeenCalledOnce();
    expect(first.success).toHaveBeenLastCalledWith({
      rowData: firstRows,
      rowCount: 26,
    });

    await userEvent.click(screen.getByRole("button", { name: "Next page" }));
    const second = makeParams({ startRow: 25 });
    await getRows(second);
    expect(getMock).toHaveBeenCalledTimes(2);
    expect(getMock.mock.calls[1][1].params.cursor).toBe("opaque-page-2");
    act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));
    expect(second.api.refreshServerSide).not.toHaveBeenCalled();
    expect(second.api.paginationGoToFirstPage).not.toHaveBeenCalled();
    await getRows(second);
    expect(getMock).toHaveBeenCalledTimes(2);
    expect(second.success).toHaveBeenLastCalledWith({
      rowData: [row(25)],
      rowCount: 26,
    });

    act(() => window.dispatchEvent(new Event("observe-refresh")));
    expect(second.api.paginationGoToFirstPage).toHaveBeenCalledOnce();
    expect(second.api.refreshServerSide).toHaveBeenCalledExactlyOnceWith({
      purge: false,
    });
    const reloaded = makeParams();
    await getRows(reloaded);
    expect(getMock).toHaveBeenCalledTimes(3);
    expect(getMock.mock.calls[2][1].params).toEqual(
      getMock.mock.calls[0][1].params,
    );
    expect(reloaded.success).toHaveBeenCalledExactlyOnceWith({
      rowData: [row(99)],
      rowCount: 1,
    });
  });

  it.each(["success", "failure"])(
    "manual reload supersedes an active read without letting late %s release the replacement guard",
    async (outcome) => {
      const old = deferredCompletion();
      const current = deferredCompletion();
      getMock
        .mockReturnValueOnce(old.promise)
        .mockReturnValueOnce(current.promise);
      renderGrid();
      const grid = await completionGrid(gridState.props.serverSideDatasource);
      const refresh = vi.spyOn(grid.api, "refreshServerSide");
      try {
        await waitFor(() => expect(getMock).toHaveBeenCalledOnce());
        const oldSignal = getMock.mock.calls[0][1].signal;
        act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));
        expect(refresh).not.toHaveBeenCalled();
        expect(oldSignal.aborted).toBe(false);

        act(() => {
          window.dispatchEvent(new Event("observe-refresh"));
          window.dispatchEvent(new Event("observe-refresh"));
        });
        expect(oldSignal.aborted).toBe(true);
        await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2));
        expect(refresh).toHaveBeenCalledExactlyOnceWith({ purge: false });
        expect(grid.reads[0].fail).toHaveBeenCalledOnce();
        expect(grid.reads[0].success).not.toHaveBeenCalled();
        refresh.mockClear();
        await act(async () => {
          if (outcome === "success")
            old.resolve(sessionResponse({ rows: [row(1)], hasMore: false }));
          else old.reject(new Error("obsolete transport failure"));
          await grid.reads[0].settled;
        });
        act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));
        expect(refresh).not.toHaveBeenCalled();
        expect(getMock).toHaveBeenCalledTimes(2);
        expect(getMock.mock.calls[1][1].signal.aborted).toBe(false);
        expect(grid.reads[1].success).not.toHaveBeenCalled();
        expect(grid.reads[1].fail).not.toHaveBeenCalled();
        expect(grid.api.getDisplayedRowAtIndex(0)?.data).toBeUndefined();
        expect(enqueueSnackbarMock).not.toHaveBeenCalled();

        await act(async () => {
          current.resolve(sessionResponse({ rows: [row(99)], hasMore: false }));
          await grid.reads[1].settled;
        });
        expect(grid.api.getDisplayedRowAtIndex(0)?.data).toEqual(row(99));
        expect(grid.reads[0].fail).toHaveBeenCalledOnce();
        expect(grid.reads[0].success).not.toHaveBeenCalled();
        expect(grid.reads[1].success).toHaveBeenCalledOnce();
        expect(grid.reads[1].fail).not.toHaveBeenCalled();
      } finally {
        grid.close();
        await act(async () => {
          old.resolve(sessionResponse());
          current.resolve(sessionResponse({ rows: [row(99)], hasMore: false }));
          await Promise.all(grid.reads.map((read) => read.settled));
        });
        refresh.mockRestore();
      }
    },
  );
});

describe("SessionGrid walked through from an open session", () => {
  const props = {
    ref: React.createRef(),
    updateObj: { session_id: true },
    columns: [{ id: "session_id", isVisible: true }],
    setColumns: vi.fn(),
    projectId: "project-1",
    cellHeight: "Short",
    onSelectionChanged: vi.fn(),
    className: "",
    onGridReady: vi.fn(),
  };
  const lastWeek = [{ column_id: "created_at", filter_config: "last week" }];
  const today = [{ column_id: "created_at", filter_config: "today" }];
  const grid = (filters = lastWeek) => (
    <SessionGrid {...props} filters={filters} />
  );
  const rows = (from, to) =>
    Array.from({ length: to - from + 1 }, (_, k) => ({
      ...row(from + k),
      session_name: `wc-${from + k}`,
      project_id: `project-of-${from + k}`,
      first_message: `Question ${from + k}`,
      total_traces_count: from + k,
    }));
  // One page of a longer list, or its last one.
  const answer = (from, to, next = `after-${to}`) =>
    getMock.mockResolvedValueOnce(
      sessionResponse({
        rows: rows(from, to),
        hasMore: next !== null,
        nextCursor: next,
        totalRows: next === null ? to : to + 1,
        lowerBound: next !== null,
      }),
    );
  const showPage = async (number, sortModel) => {
    const params = makeParams({ startRow: (number - 1) * 25, sortModel });
    await getRows(params);
    return params;
  };
  const press = (params, number) =>
    act(async () =>
      gridState.props.onRowClicked({
        data: params.success.mock.calls[0][0].rowData.find(
          ({ session_id: id }) => id === `session-${number}`,
        ),
        event: {},
      }),
    );
  const walk = () => gridState.drawer.walk;
  const shown = () => gridState.drawer.rowData.session_id;
  const go = (id) => act(async () => walk().onOpen(id));
  const readOn = () => act(async () => walk().readOn());
  const asked = (call) => getMock.mock.calls[call][1].params;

  beforeEach(() => {
    getMock.mockReset();
    enqueueSnackbarMock.mockReset();
    gridState.drawer = null;
  });
  afterEach(() => window.history.replaceState(null, "", "/"));

  it("reads a topic's list again once the screen is closed after a removal, and after Undo", async () => {
    const topicGrid = (lens) => (
      <SessionGrid
        {...props}
        filters={lastWeek}
        topicColumn={{ filterLens: lens }}
      />
    );
    const move = () => act(async () => rereadTopics("project-1", ["u1"]));
    const { rerender } = render(topicGrid("want"));
    answer(1, 5, null);
    const first = await showPage(1);
    const { refreshServerSide } = first.api;
    await press(first, 2);
    refreshServerSide.mockClear();
    await move();
    // The open session is walked through the list it was opened from.
    expect(refreshServerSide).not.toHaveBeenCalled();
    expect(walk()).toMatchObject({ index: 1, total: 5 });
    await act(async () => gridState.drawer.onClose());
    expect(refreshServerSide).toHaveBeenCalledTimes(1);
    // Undo in the message that is still there.
    await move();
    expect(refreshServerSide).toHaveBeenCalledTimes(2);

    // Of a list that names no topic nothing changed.
    rerender(topicGrid(undefined));
    refreshServerSide.mockClear();
    await move();
    expect(refreshServerSide).not.toHaveBeenCalled();
  });

  it("goes up and down the rows, across the pages, without a request", async () => {
    render(grid());
    answer(1, 25);
    answer(26, 30, null);
    const first = await showPage(1);
    await showPage(2);
    await press(first, 24);
    expect(walk()).toMatchObject({
      index: 23,
      total: 30,
      isAtLeast: false,
      prevId: "session-23",
      nextId: "session-25",
      waiting: false,
    });
    expect(walk().nameAt(1)).toBe("Question 25");

    await go("session-25");
    expect(walk()).toMatchObject({ index: 24, nextId: "session-26" });
    first.api.paginationGoToPage.mockClear();
    await go("session-26");
    expect(shown()).toBe("session-26");
    // What the list knows of a row goes along with it.
    expect(gridState.drawer).toMatchObject({
      rowData: { session_name: "wc-26" },
      facts: { traces: 26 },
    });
    expect(walk()).toMatchObject({
      index: 25,
      prevId: "session-25",
      nextId: "session-27",
    });

    await go("session-30");
    expect(walk()).toMatchObject({
      prevId: "session-29",
      nextId: null,
      waiting: false,
    });
    expect(getMock).toHaveBeenCalledTimes(2);
  });

  it("turns the grid's page along, so that the marked row is in sight", async () => {
    render(grid());
    answer(1, 25);
    const first = await showPage(1);
    await press(first, 25);
    answer(26, 30, null);
    await readOn();
    first.api.paginationGoToPage.mockClear();
    await go("session-26");
    expect(first.api.paginationGoToPage.mock.calls).toEqual([[1]]);
    await go("session-25");
    expect(first.api.paginationGoToPage.mock.calls).toEqual([[1], [0]]);
  });

  it("stays on the first page while auto refresh is on, which another page would end", async () => {
    localStorage.setItem("autoRefresh", "true");
    try {
      render(grid());
      answer(1, 25);
      const first = await showPage(1);
      await press(first, 25);
      answer(26, 30, null);
      await readOn();
      first.api.paginationGoToPage.mockClear();
      await go("session-26");
      expect(walk()).toMatchObject({ index: 25, nextId: "session-27" });
      expect(first.api.paginationGoToPage).not.toHaveBeenCalled();
    } finally {
      localStorage.removeItem("autoRefresh");
    }
  });

  it("gives the focus to the marked row when the pressed one is on another page", async () => {
    render(grid());
    answer(1, 25);
    const first = await showPage(1);
    await press(first, 25);
    answer(26, 30, null);
    await readOn();
    await go("session-26");
    const cells = [{ getColId: () => "session_id" }];
    Object.assign(first.api, {
      getRowNode: (id) => (id === "session-26" ? { rowIndex: 25 } : null),
      getAllDisplayedColumns: () => cells,
      setFocusedCell: vi.fn(),
    });
    act(() => gridState.drawer.onClose());
    await waitFor(() =>
      expect(first.api.setFocusedCell).toHaveBeenCalledWith(25, cells[0]),
    );
  });

  it("gives it to the row of the session that was looked at last, in the column that was pressed", async () => {
    render(grid());
    answer(1, 25);
    const first = await showPage(1);
    const box = screen.getByTestId("session-grid").parentElement;
    const cell = box.appendChild(document.createElement("button"));
    const column = { getColId: () => "duration" };
    Object.assign(first.api, {
      getRowNode: (id) => ({ rowIndex: Number(id.split("-")[1]) - 1 }),
      getAllDisplayedColumns: () => [{ getColId: () => "session_id" }, column],
      getFocusedCell: () => ({ rowIndex: 2, column }),
      setFocusedCell: vi.fn(),
    });
    // The drawer gives the focus back to the cell of the pressed row.
    const close = async () => {
      act(() => {
        gridState.drawer.onClose();
        cell.focus();
      });
      await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    };
    await press(first, 3);
    await close();
    expect(first.api.setFocusedCell).not.toHaveBeenCalled();

    await press(first, 3);
    await go("session-4");
    await go("session-5");
    await close();
    expect(first.api.setFocusedCell.mock.calls).toEqual([[4, column]]);
  });

  it("asks at the end of what is loaded for the grid's own next page, once", async () => {
    const topic = "want:8f3a51c2-0000-4000-8000-0000000000a1";
    window.history.replaceState(null, "", `/?topic=${topic}`);
    render(grid());
    answer(1, 25);
    const sortModel = [{ colId: "total_tokens", sort: "desc" }];
    const first = await showPage(1, sortModel);
    await press(first, 25);
    // Not before the open session has its words.
    expect(getMock).toHaveBeenCalledTimes(1);
    expect(walk()).toMatchObject({
      index: 24,
      total: 26,
      isAtLeast: true,
      prevId: "session-24",
      nextId: null,
      waiting: true,
    });

    answer(26, 30, null);
    await readOn();
    expect(getMock).toHaveBeenCalledTimes(2);
    expect(getMock.mock.calls[1][0]).toBe("/sessions/list/");
    expect(asked(1)).toEqual({
      project_id: "project-1",
      page_size: 25,
      sort_params: JSON.stringify([
        { column_id: "total_tokens", direction: "desc" },
      ]),
      filters: JSON.stringify(lastWeek),
      interval: "day",
      topic,
      cursor_mode: true,
      cursor: "after-25",
    });
    expect(walk()).toMatchObject({
      nextId: "session-26",
      total: 30,
      isAtLeast: false,
      waiting: false,
    });

    // The grid finds the page here when it is turned to it.
    const second = await showPage(2, sortModel);
    expect(second.success).toHaveBeenCalledOnce();
    expect(getMock).toHaveBeenCalledTimes(2);
  });

  it("reads on a few rows before the end, and not in the middle", async () => {
    render(grid());
    answer(1, 25);
    const first = await showPage(1);
    // Five rows below it, then four.
    await press(first, 20);
    await readOn();
    expect(getMock).toHaveBeenCalledTimes(1);
    await go("session-21");
    answer(26, 50);
    await readOn();
    expect(getMock).toHaveBeenCalledTimes(2);
  });

  it("says that the next page could not be read, and asks again", async () => {
    render(grid());
    answer(1, 25);
    const first = await showPage(1);
    await press(first, 25);
    getMock.mockRejectedValueOnce(new Error("503"));
    await readOn();
    expect(walk()).toMatchObject({ waiting: false, failed: true });
    expect(walk().prevId).toBe("session-24");
    answer(26, 30, null);
    await readOn();
    expect(walk()).toMatchObject({ failed: false, nextId: "session-26" });
  });

  it("stays in the list it was opened from when another filter is chosen", async () => {
    const view = render(grid());
    answer(1, 25);
    const first = await showPage(1);
    await press(first, 25);
    view.rerender(grid(today));
    getMock.mockResolvedValueOnce(
      sessionResponse({ rows: rows(25, 25), hasMore: false, nextCursor: null }),
    );
    const other = await showPage(1);
    expect(walk()).toMatchObject({ index: 24, prevId: "session-24" });

    // Its own query goes on where it ended, not the one of the grid.
    answer(26, 50);
    await readOn();
    expect(asked(2)).toMatchObject({
      filters: JSON.stringify(lastWeek),
      cursor: "after-25",
    });
    expect(walk()).toMatchObject({ nextId: "session-26", isAtLeast: true });
    other.api.paginationGoToPage.mockClear();
    await go("session-26");
    expect(walk()).toMatchObject({ index: 25, nextId: "session-27" });
    // It is not in the grid, which stays where it is.
    expect(other.api.paginationGoToPage).not.toHaveBeenCalled();

    await go("session-50");
    answer(51, 52, null);
    await readOn();
    expect(asked(3)).toMatchObject({ cursor: "after-50" });
    expect(walk()).toMatchObject({ nextId: "session-51", total: 52 });
  });

  it("goes on in the rows that were read again, and past them where it is not among them", async () => {
    render(grid());
    answer(3, 27);
    const first = await showPage(1);
    await press(first, 3);
    expect(walk()).toMatchObject({ index: 0, prevId: null });

    // Two newer ones came in.
    act(() => window.dispatchEvent(new CustomEvent("observe-refresh")));
    answer(1, 25);
    await showPage(1);
    expect(shown()).toBe("session-3");
    expect(walk()).toMatchObject({ index: 2, prevId: "session-2" });

    // So many came in that it is on none of the pages that are read.
    await go("session-25");
    act(() => window.dispatchEvent(new CustomEvent("observe-refresh")));
    answer(101, 125);
    await showPage(1);
    expect(walk()).toMatchObject({ prevId: "session-24", waiting: true });
    answer(26, 50);
    await readOn();
    expect(asked(3)).toMatchObject({ cursor: "after-25" });
    expect(walk()).toMatchObject({ nextId: "session-26" });
  });

  it("does not read the next page again with every refresh of the first one", async () => {
    render(grid());
    answer(1, 25);
    const first = await showPage(1);
    await press(first, 25);
    answer(26, 50);
    await readOn();
    act(() => window.dispatchEvent(new CustomEvent("observe-refresh")));
    answer(1, 25);
    await showPage(1);
    await readOn();
    expect(getMock).toHaveBeenCalledTimes(3);
    expect(walk()).toMatchObject({ index: 24, nextId: "session-26" });
    // Further up the rows of the grid are enough again.
    await go("session-20");
    expect(walk()).toMatchObject({ index: 19, nextId: "session-21" });
  });

  it("goes on by itself when the list is read again while the next page is on its way", async () => {
    render(grid());
    answer(1, 25);
    const first = await showPage(1);
    await press(first, 25);
    const page = deferredCompletion();
    getMock.mockReturnValueOnce(page.promise);
    let reading;
    await act(async () => {
      reading = walk().readOn();
    });
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2));
    answer(26, 50);
    await act(async () => {
      window.dispatchEvent(new CustomEvent("observe-refresh"));
      await reading;
    });
    expect(asked(2)).toMatchObject({ cursor: "after-25" });
    expect(walk()).toMatchObject({ nextId: "session-26", failed: false });
  });

  it("keeps the project of each session where the list holds several", async () => {
    render(<SessionGrid {...props} projectId={null} filters={lastWeek} />);
    answer(1, 25);
    const first = await showPage(1);
    await press(first, 1);
    await go("session-2");
    expect(gridState.drawer.projectId).toBe("project-of-2");
  });
});

describe("SessionGrid cursor continuation", () => {
  beforeEach(() => {
    getMock.mockReset();
    enqueueSnackbarMock.mockReset();
    gridState.props = null;
    gridState.api = null;
  });

  it.each(["project-1", null])(
    "hands the successful %s list context to the drawer",
    async (projectId) => {
      const filters = [
        {
          column_id: "created_at",
          filter_config: {
            filter_type: "datetime",
            filter_op: "between",
            filter_value: ["2026-07-01", "2026-08-01"],
          },
        },
        {
          column_id: "company_id",
          property_id: "custom_attribute:company_id",
          source: "traces",
          filter_config: {
            col_type: "SPAN_ATTRIBUTE",
            filter_type: "text",
            filter_op: "in",
            filter_value: [2, 5, 10],
            attribute_value_types: ["number", "number", "number"],
          },
        },
      ];
      const selected = row(1);
      getMock.mockResolvedValue(
        sessionResponse({ rows: [selected], hasMore: false }),
      );
      renderGrid({
        projectId,
        filters,
        userIdForUserMode: projectId ? undefined : "public-user",
      });
      await waitFor(() => expect(gridState.props).not.toBeNull());
      const params = makeParams({
        sortModel: [{ colId: "total_tokens", sort: "asc" }],
      });
      await getRows(params);
      await act(async () =>
        gridState.props.onRowClicked({
          data: params.success.mock.calls[0][0].rowData[0],
        }),
      );
      expect(gridState.drawer.navigationContext).toEqual({
        project_id: projectId,
        workspace_id: "workspace-1",
        filters,
        sort_params: [{ column_id: "total_tokens", direction: "asc" }],
        cursor_mode: false,
        ...(projectId ? {} : { user_id: "public-user" }),
      });
      filters[1].filter_config.filter_value[0] = 99;
      expect(
        gridState.drawer.navigationContext.filters[1].filter_config
          .filter_value,
      ).toEqual([2, 5, 10]);
    },
  );

  it.each([
    ["restored without the flag", undefined, true],
    ["already carrying the flag", true, false],
  ])(
    "takes the backend sortable flag for columns %s",
    async (_label, restoredSortable, expectRefresh) => {
      const config = [
        { id: "session_id", isVisible: true, sortable: true },
        { id: "user_id", isVisible: true, sortable: false },
      ];
      getMock.mockResolvedValue({
        data: {
          result: {
            config,
            table: [row(1)],
            metadata: { total_rows: 1, total_rows_is_lower_bound: false },
          },
        },
      });
      const setColumns = vi.fn();
      const restored =
        restoredSortable === undefined
          ? [
              { id: "session_id", isVisible: true },
              { id: "user_id", isVisible: true },
            ]
          : config;
      renderGrid({ columns: restored, setColumns });
      await waitFor(() => expect(gridState.props).not.toBeNull());

      await getRows(makeParams());

      if (expectRefresh) {
        expect(setColumns).toHaveBeenCalledWith(config);
      } else {
        expect(setColumns).not.toHaveBeenCalled();
      }
    },
  );

  it("keeps cache purging enabled with a fixed row height", async () => {
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    expect(gridState.props.getRowHeight).toBeUndefined();
    expect(gridState.props.rowHeight).toBe(40);
    expect(gridState.props.pagination).toBe(true);
    expect(gridState.props.paginationPageSize).toBe(25);
    expect(gridState.props.paginationPageSizeSelector).toBe(false);
    expect(gridState.props.suppressPaginationPanel).toBe(true);
    expect(gridState.props.cacheBlockSize).toBe(25);
    expect(gridState.props.maxBlocksInCache).toBe(5);
    expect(gridState.props.maxConcurrentDatasourceRequests).toBe(1);
    expect(screen.getByLabelText("Rows per page")).toHaveTextContent("25");
  });

  it("refreshes visible session rows without purging them", async () => {
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());
    const params = makeParams();
    gridState.api = params.api;

    act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));

    expect(params.api.refreshServerSide).toHaveBeenCalledWith({ purge: false });
  });

  it("does not stack session auto refreshes while a read is pending", async () => {
    let resolveResponse;
    getMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveResponse = resolve;
        }),
    );
    renderGrid();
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
      resolveResponse(sessionResponse());
      await pendingRead;
    });
  });

  it("loads a numbered next page only after explicit navigation when cursor metadata is absent", async () => {
    getMock
      .mockResolvedValueOnce(
        sessionResponse({
          rows: Array.from({ length: 25 }, (_, index) => row(index)),
          totalRows: 50,
        }),
      )
      .mockResolvedValueOnce(sessionResponse({ rows: [row(25)] }));
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const firstPage = makeParams({
      sortModel: [{ colId: "started_at", sort: "desc" }],
    });
    await getRows(firstPage);

    expect(getMock.mock.calls[0][1].params).toEqual(
      expect.objectContaining({
        cursor_mode: true,
        page_number: 0,
        sort_params: JSON.stringify([
          { column_id: "started_at", direction: "desc" },
        ]),
      }),
    );
    expect(getMock).toHaveBeenCalledTimes(1);
    expect(firstPage.success).toHaveBeenCalledWith({
      rowData: Array.from({ length: 25 }, (_, index) => row(index)),
      rowCount: 26,
    });

    const secondPage = makeParams({
      startRow: 25,
      sortModel: [{ colId: "started_at", sort: "desc" }],
    });
    await getRows(secondPage);

    expect(getMock).toHaveBeenCalledTimes(2);
    expect(getMock.mock.calls[1][1].params).toEqual(
      expect.objectContaining({ page_number: 1 }),
    );
    expect(getMock.mock.calls[1][1].params).not.toHaveProperty("cursor_mode");
    expect(getMock.mock.calls[1][1].params).not.toHaveProperty("cursor");
    expect(secondPage.success).toHaveBeenCalledWith({
      rowData: [row(25)],
      rowCount: 26,
    });
  });

  it("shows a loading state while an explicitly requested session page is pending", async () => {
    let resolveSecondPage;
    getMock
      .mockResolvedValueOnce(
        sessionResponse({
          rows: Array.from({ length: 25 }, (_, index) => row(index)),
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
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const firstPage = makeParams();
    await getRows(firstPage);
    await userEvent.click(screen.getByRole("button", { name: "Go to page 2" }));
    firstPage.api.refreshServerSide.mockClear();
    act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));
    expect(firstPage.api.refreshServerSide).not.toHaveBeenCalled();
    expect(screen.getByRole("status")).toHaveTextContent("Loading page…");
    expect(screen.getByRole("button", { name: "Go to page 2" })).toBeDisabled();

    const secondPage = makeParams({ startRow: 25 });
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

    secondPage.success.mockImplementation(() => {});
    secondPage.api.setPaintedRows(false);
    resolveSecondPage(
      sessionResponse({
        rows: [row(25)],
        hasMore: false,
        nextCursor: null,
        totalRows: 26,
      }),
    );
    await act(async () => pendingRead);

    expect(screen.getByRole("status")).toHaveTextContent("Loading page…");
    expect(gridState.props.loading).toBe(false);

    secondPage.api.getRenderedNodes.mockReturnValue([
      { id: "session-25", data: row(25) },
    ]);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(screen.getByRole("status")).toHaveTextContent("Loading page…");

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

  // Regression: paginationRequestKey used to omit sort, so a sort click reset
  // the datasource's cursor chain (getRows()'s own queryKey check) but left
  // the pager's frontier (React state) pointing at a page the reset cursor
  // chain can no longer serve.
  it("resets the pager frontier when the sort changes, so a stale boundary page is not offered", async () => {
    getMock
      .mockResolvedValueOnce(
        sessionResponse({
          rows: Array.from({ length: 25 }, (_, index) => row(index)),
          hasMore: true,
          nextCursor: "after-25",
          totalRows: 26,
          lowerBound: true,
        }),
      )
      .mockResolvedValueOnce(
        sessionResponse({
          rows: Array.from({ length: 25 }, (_, index) => row(index + 25)),
          hasMore: true,
          nextCursor: "after-50",
          totalRows: 51,
          lowerBound: true,
        }),
      )
      .mockResolvedValueOnce(
        sessionResponse({
          rows: [row(50)],
          hasMore: false,
          nextCursor: null,
          totalRows: 51,
        }),
      );
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    // Walk forward the same way AG Grid's server-side row model requests
    // blocks (startRow increasing) rather than through the pager's own
    // click handler, so this test does not depend on the loading-state
    // transition machinery covered elsewhere.
    await getRows(makeParams());
    await getRows(makeParams({ startRow: 25 }));
    await getRows(makeParams({ startRow: 50 }));

    // Return to page 1. Already cached, so this resolves without another
    // network request, and publishPage() moves `page` back to 1 while the
    // monotone frontier — proven by construction — stays at 3.
    await getRows(makeParams());

    // This assertion proves the scenario is actually set up correctly: the
    // furthest-visited-page boundary is offered before any sort happens.
    expect(
      screen.getByRole("button", { name: "Go to page 1" }),
    ).toHaveAttribute("aria-current", "page");
    expect(
      screen.getByRole("button", { name: "Go to page 3" }),
    ).toBeInTheDocument();

    // A sort click must reset the frontier the same way a filter/date/page-size
    // change already does.
    await act(async () => {
      gridState.props.onSortChanged({
        api: {
          getColumnState: () => [
            { colId: "started_at", sort: "desc", sortIndex: 0 },
          ],
        },
      });
    });

    expect(
      screen.queryByRole("button", { name: "Go to page 3" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Go to page 1" }),
    ).toHaveAttribute("aria-current", "page");
  });

  it("falls back to numbered pagination when an explicit cursor page is rejected by an older API", async () => {
    const legacyCursorError = {
      response: {
        status: 400,
        data: {
          attr: "cursor_mode",
          detail: "cursor_mode: Unknown field.",
          details: { cursor_mode: ["Unknown field."] },
        },
      },
    };
    getMock
      .mockResolvedValueOnce(
        sessionResponse({
          rows: Array.from({ length: 25 }, (_, index) => row(index)),
          hasMore: true,
          nextCursor: "signed-after-25",
          totalRows: 25,
          lowerBound: true,
        }),
      )
      .mockRejectedValueOnce(legacyCursorError)
      .mockResolvedValueOnce(
        sessionResponse({ rows: [row(25)], totalRows: 26 }),
      );
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const firstPage = makeParams();
    await getRows(firstPage);
    expect(getMock).toHaveBeenCalledTimes(1);

    const secondPage = makeParams({ startRow: 25 });
    await getRows(secondPage);

    // A mixed-version cursor error invalidates the current generation before
    // asking AG Grid for a clean numbered-page replay.  Do not retry inside
    // the stale cursor request: the real grid invokes getRows again after the
    // purge, so mirror that lifecycle explicitly here.
    expect(getMock).toHaveBeenCalledTimes(2);
    expect(getMock.mock.calls[1][1].params).toEqual(
      expect.objectContaining({
        cursor_mode: true,
        cursor: "signed-after-25",
      }),
    );
    expect(secondPage.fail).toHaveBeenCalledTimes(1);
    expect(secondPage.api.refreshServerSide).toHaveBeenCalledWith({
      purge: true,
    });

    const numberedSecondPage = makeParams({ startRow: 25 });
    await getRows(numberedSecondPage);

    expect(getMock).toHaveBeenCalledTimes(3);
    expect(getMock.mock.calls[2][1].params).toEqual(
      expect.objectContaining({ page_number: 1 }),
    );
    expect(getMock.mock.calls[2][1].params).not.toHaveProperty("cursor_mode");
    expect(getMock.mock.calls[2][1].params).not.toHaveProperty("cursor");
    expect(numberedSecondPage.success).toHaveBeenCalledWith({
      rowData: [row(25)],
      rowCount: 26,
    });
    expect(numberedSecondPage.fail).not.toHaveBeenCalled();
  });

  it("follows an empty checkpoint and publishes only the first genuine match", async () => {
    getMock
      .mockResolvedValueOnce(
        sessionResponse({
          hasMore: true,
          nextCursor: "checkpoint-1",
          lowerBound: true,
        }),
      )
      .mockResolvedValueOnce(
        sessionResponse({
          rows: [row(8)],
          hasMore: false,
          nextCursor: null,
          totalRows: 1,
        }),
      );
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const params = makeParams();
    await getRows(params);

    expect(getMock).toHaveBeenCalledTimes(2);
    expect(getMock.mock.calls[1][1].params).toEqual(
      expect.objectContaining({
        cursor_mode: true,
        cursor: "checkpoint-1",
      }),
    );
    expect(getMock.mock.calls[1][1].params).not.toHaveProperty("page_number");
    expect(params.success).toHaveBeenCalledWith({
      rowData: [row(8)],
      rowCount: 1,
    });
  });

  it("treats cursor exhaustion as exact even when an older response leaves a lower-bound flag", async () => {
    getMock.mockResolvedValueOnce(
      sessionResponse({
        rows: [row(8)],
        hasMore: false,
        nextCursor: null,
        totalRows: 99,
        lowerBound: true,
      }),
    );
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const params = makeParams();
    await getRows(params);

    expect(params.success).toHaveBeenCalledWith({
      rowData: [row(8)],
      rowCount: 1,
    });
    expect(params.api.totalRowCount).toBe(1);
    expect(params.api.totalRowCountLowerBound).toBeNull();
    expect(params.api.totalRowCountIsLowerBound).toBe(false);
  });

  it("fills a short nonterminal page and carries overflow into page N", async () => {
    getMock
      .mockResolvedValueOnce(
        sessionResponse({
          rows: [row(1)],
          hasMore: true,
          nextCursor: "after-1",
          lowerBound: true,
        }),
      )
      .mockResolvedValueOnce(
        sessionResponse({
          rows: Array.from({ length: 25 }, (_, index) => row(index + 2)),
          hasMore: true,
          nextCursor: "after-26",
          lowerBound: true,
        }),
      )
      .mockResolvedValueOnce(
        sessionResponse({
          rows: [row(27), row(28)],
          hasMore: false,
          nextCursor: null,
          totalRows: 28,
        }),
      );
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const firstPage = makeParams();
    await getRows(firstPage);
    expect(firstPage.success).toHaveBeenCalledWith({
      rowData: Array.from({ length: 25 }, (_, index) => row(index + 1)),
      rowCount: 26,
    });

    const secondPage = makeParams({ startRow: 25 });
    await getRows(secondPage);
    expect(secondPage.success).toHaveBeenCalledWith({
      rowData: [row(26), row(27), row(28)],
      rowCount: 28,
    });
    expect(getMock.mock.calls[2][1].params).toEqual(
      expect.objectContaining({ cursor: "after-26", cursor_mode: true }),
    );
  });

  it("stops automatic retries at the bound and preserves the manual retry cursor", async () => {
    Array.from({ length: 13 }, (_, index) =>
      sessionResponse({
        hasMore: true,
        nextCursor: `checkpoint-${index}`,
        lowerBound: true,
      }),
    ).forEach((response) => getMock.mockResolvedValueOnce(response));
    getMock.mockResolvedValueOnce(
      sessionResponse({
        rows: [row(99)],
        hasMore: false,
        nextCursor: null,
        totalRows: 1,
      }),
    );
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const boundedRound = makeParams();
    await getRows(boundedRound);

    expect(getMock).toHaveBeenCalledTimes(13);
    expect(boundedRound.success).not.toHaveBeenCalled();
    expect(boundedRound.api.showNoRowsOverlay).not.toHaveBeenCalled();
    expect(boundedRound.fail).toHaveBeenCalledTimes(1);
    expect(boundedRound.api.retryServerSideLoads).not.toHaveBeenCalled();
    expect(enqueueSnackbarMock).not.toHaveBeenCalled();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Preparing exact results. Refresh or retry to continue.",
    );
    expect(gridState.props.className).toContain("ag-grid-cursor-paused");
    expect(gridState.props.noRowsOverlayComponent()).toBeNull();

    await userEvent.click(
      screen.getByRole("button", { name: "Continue search" }),
    );
    expect(boundedRound.api.retryServerSideLoads).toHaveBeenCalledOnce();
    expect(boundedRound.api.refreshServerSide).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("button", { name: "Continue search" }),
    ).not.toBeInTheDocument();
    expect(gridState.props.className).not.toContain("ag-grid-cursor-paused");

    // A deliberate retry resumes the retained exact checkpoint. The bounded
    // automatic read itself never spins or publishes a false empty page.
    const resumedPage = makeParams();
    await getRows(resumedPage);

    expect(getMock.mock.calls[13][1].params).toEqual(
      expect.objectContaining({
        cursor_mode: true,
        cursor: "checkpoint-12",
      }),
    );
    expect(resumedPage.success).toHaveBeenCalledWith({
      rowData: [row(99)],
      rowCount: 1,
    });
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("fails instead of looping or displaying a false empty page on a repeated token", async () => {
    getMock
      .mockResolvedValueOnce(
        sessionResponse({ hasMore: true, nextCursor: "same-token" }),
      )
      .mockResolvedValueOnce(
        sessionResponse({ hasMore: true, nextCursor: "same-token" }),
      );
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const params = makeParams();
    await getRows(params);

    expect(params.fail).toHaveBeenCalledTimes(1);
    expect(params.success).not.toHaveBeenCalled();
    expect(enqueueSnackbarMock).toHaveBeenCalledWith(
      "Session data could not be loaded. Please retry.",
      { variant: "error" },
    );
  });

  it("sanitizes API errors and does not convert them into successful empty data", async () => {
    getMock.mockRejectedValue({
      response: {
        status: 500,
        data: { detail: "DB::Exception Code 159 private stack" },
      },
    });
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const params = makeParams();
    await getRows(params);

    expect(params.fail).toHaveBeenCalledTimes(1);
    expect(params.success).not.toHaveBeenCalled();
    expect(enqueueSnackbarMock).toHaveBeenCalledWith(
      "Session data could not be loaded. Please retry.",
      { variant: "error" },
    );
    expect(enqueueSnackbarMock).not.toHaveBeenCalledWith(
      expect.stringMatching(/DB::Exception/i),
      expect.anything(),
    );
  });

  it("keeps a failed second page's error to that page", async () => {
    getMock
      .mockResolvedValueOnce(
        sessionResponse({
          rows: Array.from({ length: 25 }, (_, index) => row(index)),
          hasMore: true,
          nextCursor: "page-2",
        }),
      )
      .mockRejectedValueOnce({ response: { status: 503, data: {} } });
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());
    await getRows(makeParams());
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Next page" })).toBeEnabled(),
    );
    await userEvent.click(screen.getByRole("button", { name: "Next page" }));
    const secondPage = makeParams({ startRow: 25 });
    await getRows(secondPage);
    expect(await screen.findByRole("alert")).toBeInTheDocument();

    // Retry asks for page 2 again and keeps page 1.
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(secondPage.api.retryServerSideLoads).toHaveBeenCalledOnce();
    expect(secondPage.api.refreshServerSide).not.toHaveBeenCalled();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("does not show an error toast for a superseded scroll request", async () => {
    getMock.mockRejectedValueOnce(
      Object.assign(new Error("canceled"), { code: "ERR_CANCELED" }),
    );
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const params = makeParams();
    await getRows(params);

    expect(params.fail).toHaveBeenCalledOnce();
    expect(params.success).not.toHaveBeenCalled();
    expect(enqueueSnackbarMock).not.toHaveBeenCalled();
  });

  it("fails a degraded HTTP 200 instead of displaying a false empty session grid", async () => {
    getMock.mockResolvedValueOnce(
      sessionResponse({
        hasMore: false,
        nextCursor: null,
        queryComplete: false,
        queryStatus: "degraded",
      }),
    );
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const params = makeParams();
    await getRows(params);

    expect(params.fail).toHaveBeenCalledTimes(1);
    expect(params.success).not.toHaveBeenCalled();
    expect(params.api.showNoRowsOverlay).not.toHaveBeenCalled();
    expect(enqueueSnackbarMock).toHaveBeenCalledWith(
      "Session data could not be loaded. Please retry.",
      { variant: "error" },
    );
  });

  it("settles cancelled session reads without releasing the replacement page loader", async () => {
    let resolveOld;
    let rejectCurrent;
    getMock
      .mockResolvedValueOnce(
        sessionResponse({
          rows: Array.from({ length: 25 }, (_, index) => row(index)),
          hasMore: true,
          nextCursor: "page-2",
          totalRows: 26,
        }),
      )
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveOld = resolve;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise((_resolve, reject) => {
            rejectCurrent = reject;
          }),
      );
    renderGrid();
    await getRows(makeParams());
    await userEvent.click(screen.getByRole("button", { name: "Go to page 2" }));
    const oldParams = makeParams({ startRow: 25 });
    const settled = vi.fn();
    let oldRead;
    act(() => {
      oldRead = gridState.props.serverSideDatasource
        .getRows(oldParams)
        .then(settled);
    });
    await waitFor(() => expect(resolveOld).toBeTypeOf("function"));
    const oldSignal = getMock.mock.calls[1][1].signal;
    const currentParams = makeParams({
      startRow: 25,
      sortModel: [{ colId: "started_at", sort: "desc" }],
    });
    gridState.api = currentParams.api;
    let currentRead;
    act(() => {
      currentRead = gridState.props.serverSideDatasource.getRows(currentParams);
    });
    await waitFor(() => expect(rejectCurrent).toBeTypeOf("function"));
    try {
      await waitFor(() => expect(settled).toHaveBeenCalledOnce());
      expect(oldSignal.aborted).toBe(true);
      expect(screen.getByRole("status")).toHaveTextContent("Loading page…");
      expect(
        screen.getByRole("button", { name: "Go to page 2" }),
      ).toBeDisabled();
      expect(oldParams.success).not.toHaveBeenCalled();
      expect(oldParams.fail).toHaveBeenCalledOnce();
      expect(currentParams.success).not.toHaveBeenCalled();
      expect(enqueueSnackbarMock).not.toHaveBeenCalled();
      expect(currentParams.api.showNoRowsOverlay).not.toHaveBeenCalled();
      expect(getMock.mock.calls[2][1].params).not.toHaveProperty("cursor");
      await act(async () => {
        rejectCurrent(new Error("replacement transport failed"));
        await currentRead;
      });
      expect(currentParams.fail).toHaveBeenCalledOnce();
      expect(currentParams.success).not.toHaveBeenCalled();
      expect(enqueueSnackbarMock).toHaveBeenCalledWith(
        "Session data could not be loaded. Please retry.",
        { variant: "error" },
      );
      expect(currentParams.api.showNoRowsOverlay).not.toHaveBeenCalled();
      await waitFor(() =>
        expect(screen.queryByText("Loading page…")).not.toBeInTheDocument(),
      );
    } finally {
      await act(async () => {
        resolveOld(sessionResponse({ rows: [row(1)] }));
        rejectCurrent(new Error("replacement transport failed"));
        await Promise.all([oldRead, currentRead]);
      });
    }
    expect(oldParams.success).not.toHaveBeenCalled();
    expect(oldParams.fail).toHaveBeenCalledOnce();
  });

  it("silently discards an in-flight response from an older sort generation", async () => {
    let resolveStale;
    const staleResponse = new Promise((resolve) => {
      resolveStale = resolve;
    });
    getMock
      .mockReturnValueOnce(staleResponse)
      .mockResolvedValueOnce(sessionResponse({ rows: [row(9)] }));
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const staleParams = makeParams();
    const staleRead = gridState.props.serverSideDatasource.getRows(staleParams);
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(1));

    const currentParams = makeParams({
      sortModel: [{ colId: "started_at", sort: "desc" }],
    });
    await getRows(currentParams);
    resolveStale(sessionResponse({ rows: [row(1)] }));
    await act(async () => staleRead);

    expect(currentParams.success).toHaveBeenCalledTimes(1);
    expect(staleParams.fail).toHaveBeenCalledOnce();
    expect(staleParams.success).not.toHaveBeenCalled();
    expect(enqueueSnackbarMock).not.toHaveBeenCalled();
  });

  it("drops a completed request after the grid is destroyed", async () => {
    let resolveResponse;
    getMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveResponse = resolve;
        }),
    );
    renderGrid();
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const params = makeParams();
    let destroyed = false;
    params.api.isDestroyed = () => destroyed;
    const read = gridState.props.serverSideDatasource.getRows(params);
    await waitFor(() => expect(resolveResponse).toBeTypeOf("function"));

    destroyed = true;
    resolveResponse(sessionResponse({ rows: [row(1)] }));
    await act(async () => read);

    expect(params.success).not.toHaveBeenCalled();
    expect(params.fail).toHaveBeenCalledOnce();
    expect(enqueueSnackbarMock).not.toHaveBeenCalled();
  });
});

describe("SessionGrid opened from a topic", () => {
  const TOPIC_ID = "8f3a51c2-0000-4000-8000-0000000000a1";
  const TOPIC = `want:${TOPIC_ID}`;
  beforeEach(() => {
    getMock.mockReset();
    enqueueSnackbarMock.mockReset();
    gridState.props = null;
    gridState.api = null;
    useTopicFilterMeta.setState({ sessions: null, traces: null });
  });
  afterEach(() => {
    window.history.replaceState(null, "", "/");
  });

  it("reads only the topic's sessions and keeps what the server says of it", async () => {
    window.history.replaceState(null, "", `/?topic=${TOPIC}`);
    const response = sessionResponse({
      rows: [row(1)],
      hasMore: false,
      nextCursor: null,
    });
    response.data.result.metadata.topic_filter = {
      topic_id: TOPIC_ID,
      lens: "want",
      name: "Refund status",
      matched: 1,
      share: 0.1,
      total_sorted: 10,
      sorting: false,
    };
    getMock.mockResolvedValueOnce(response);
    renderGrid();
    await getRows(makeParams());
    expect(getMock.mock.calls[0][1].params.topic).toBe(TOPIC);
    expect(useTopicFilterMeta.getState().sessions).toMatchObject({
      topicId: TOPIC_ID,
      name: "Refund status",
      matched: 1,
      share: 0.1,
    });
  });

  it("reads every session when the address names no topic", async () => {
    getMock.mockResolvedValueOnce(
      sessionResponse({ rows: [row(1)], hasMore: false, nextCursor: null }),
    );
    renderGrid();
    await getRows(makeParams());
    expect(getMock.mock.calls[0][1].params).not.toHaveProperty("topic");
    expect(useTopicFilterMeta.getState().sessions).toBeNull();
  });
});

describe("SessionGrid opening a session", () => {
  const known = {
    ...row(1),
    project_id: "project-9",
    start_time: "2026-12-01T10:00:00Z",
    duration: 12,
    total_cost: 0.5,
    total_tokens: 40,
    total_traces_count: 3,
    user_id: "user-1",
  };
  // The row as the grid holds it: its list is known by that very object.
  let held;
  const press = (event = {}) =>
    act(async () => gridState.props.onRowClicked({ data: held, event }));
  const loaded = async (props) => {
    getMock.mockResolvedValueOnce(
      sessionResponse({ rows: [known], hasMore: false, nextCursor: null }),
    );
    renderGrid(props);
    const params = makeParams();
    await getRows(params);
    [held] = params.success.mock.calls[0][0].rowData;
  };

  beforeEach(() => {
    getMock.mockReset();
    gridState.drawer = null;
  });

  it("hands over what the row knows and the list it stands in", async () => {
    await loaded();
    await press();
    expect(gridState.drawer).toMatchObject({
      open: true,
      projectId: "project-1",
      rowData: { session_id: "session-1" },
      facts: {
        startedAt: "2026-12-01T10:00:00Z",
        durationMs: 12_000,
        traces: 3,
        cost: 0.5,
        tokens: 40,
        userId: "user-1",
        observed: false,
      },
      navigationContext: { workspace_id: "workspace-1" },
    });
  });

  it("opens with Enter on a cell as with a click, and leaves every other key and a control's own Enter alone", async () => {
    await loaded();
    const cell = document.createElement("div");
    const chip = cell.appendChild(document.createElement("a"));
    const type = (key, target = cell) =>
      act(async () =>
        gridState.props.onCellKeyDown?.({ data: held, event: { key, target } }),
      );
    await type(" ");
    await type("ArrowDown");
    await type("Enter", chip);
    expect(gridState.drawer).toBeNull();
    await type("Enter");
    expect(gridState.drawer).toMatchObject({
      open: true,
      rowData: { session_id: "session-1" },
      navigationContext: { workspace_id: "workspace-1" },
    });
  });

  it("counts every press, for the same row opens again after Next", async () => {
    await loaded();
    await press();
    const first = gridState.drawer.rowData.opened;
    await press();
    expect(gridState.drawer.rowData.opened).toBe(first + 1);
  });

  it("marks the row of the session that is shown, for as long as it is", async () => {
    await loaded();
    const box = screen.getByTestId("session-grid").parentElement.parentElement;
    const marks = () =>
      [...document.styleSheets]
        .flatMap((sheet) => [...sheet.cssRules])
        .map((rule) => rule.selectorText ?? "")
        .filter(
          (rule) =>
            rule.includes("row-id") &&
            [...box.classList].some((name) => rule.includes(`.${name} `)),
        );
    const row1 = expect.stringContaining('.ag-row[row-id="session-1"]');
    const row2 = expect.stringContaining('.ag-row[row-id="session-2"]');
    expect(marks()).toEqual([]);
    await press();
    expect(marks()).toEqual([row1]);
    act(() => gridState.drawer.onShow("session-2"));
    expect(marks()).toEqual([row2]);
    act(() => gridState.drawer.onClose());
    expect(marks()).toEqual([]);
  });

  it("opens the row's own project where the list holds several", async () => {
    await loaded({ projectId: undefined });
    await press();
    expect(gridState.drawer.projectId).toBe("project-9");
  });

  it.each(["metaKey", "ctrlKey"])(
    "opens the session's address beside with %s",
    async (key) => {
      const open = vi.spyOn(window, "open").mockReturnValue(null);
      await loaded();
      await press({ [key]: true });
      expect(open).toHaveBeenCalledWith(
        "/dashboard/observe/project-1/session/session-1",
        "_blank",
        "noopener",
      );
      expect(gridState.drawer).toBeNull();
      open.mockRestore();
    },
  );
});

describe("SessionGrid custom columns", () => {
  const base = [{ id: "session_id", isVisible: true }];
  const custom = (id, isVisible = true) => ({
    id,
    groupBy: "Custom Columns",
    isVisible,
  });
  const element = (columns) => (
    <SessionGrid
      updateObj={{ session_id: true }}
      columns={columns}
      setColumns={vi.fn()}
      filters={[{ column_id: "created_at" }]}
      projectId="project-1"
      cellHeight="Short"
      onSelectionChanged={vi.fn()}
      className=""
      onGridReady={vi.fn()}
    />
  );

  beforeEach(() => {
    getMock.mockReset();
    gridState.props = null;
    gridState.api = null;
    getMock.mockResolvedValue(
      sessionResponse({ rows: [row(1)], hasMore: false, nextCursor: null }),
    );
  });

  it("asks the list for the visible custom columns only", async () => {
    render(
      element([...base, custom("custom.child_tag"), custom("hidden", false)]),
    );
    await getRows(makeParams());
    expect(getMock.mock.calls[0][1].params.attribute_keys).toBe(
      JSON.stringify(["custom.child_tag"]),
    );
  });

  it("sends no attribute keys without custom columns", async () => {
    render(element(base));
    await getRows(makeParams());
    expect(getMock.mock.calls[0][1].params).not.toHaveProperty(
      "attribute_keys",
    );
  });

  it("reads the list again from the start when a custom column is hidden or shown", async () => {
    const shown = [...base, custom("custom.child_tag")];
    const view = render(element(shown));
    await getRows(makeParams());

    const before = gridState.props.serverSideDatasource;
    view.rerender(element([...base, custom("custom.child_tag", false)]));
    expect(gridState.props.serverSideDatasource).not.toBe(before);
    await getRows(makeParams());
    expect(getMock.mock.calls[1][1].params).not.toHaveProperty(
      "attribute_keys",
    );

    const hidden = gridState.props.serverSideDatasource;
    view.rerender(element(shown));
    expect(gridState.props.serverSideDatasource).not.toBe(hidden);
    await getRows(makeParams());
    expect(getMock).toHaveBeenCalledTimes(3);
    expect(getMock.mock.calls[2][1].params.attribute_keys).toBe(
      JSON.stringify(["custom.child_tag"]),
    );
    expect(getMock.mock.calls[2][1].params).not.toHaveProperty("cursor");
  });

  it("says the custom columns are over budget instead of the generic failure", async () => {
    enqueueSnackbarMock.mockReset();
    getMock.mockReset();
    getMock.mockRejectedValue({
      response: {
        status: 400,
        data: { code: ATTRIBUTE_KEY_BUDGET.overBudgetCode },
      },
    });
    render(element([...base, custom("custom.child_tag")]));
    const params = makeParams();
    await getRows(params);
    expect(params.fail).toHaveBeenCalledOnce();
    expect(params.success).not.toHaveBeenCalled();
    expect(enqueueSnackbarMock).toHaveBeenCalledWith(
      ATTRIBUTE_KEY_BUDGET_MESSAGE,
      { variant: "error" },
    );
    expect(enqueueSnackbarMock).not.toHaveBeenCalledWith(
      "Session data could not be loaded. Please retry.",
      expect.anything(),
    );
  });
});
