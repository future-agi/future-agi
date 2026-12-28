import { readFileSync } from "node:fs";
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, userEvent, waitFor } from "src/utils/test-utils";

const storedValues = new Map();
vi.stubGlobal("localStorage", {
  clear: () => storedValues.clear(),
  getItem: (key) => storedValues.get(key) ?? null,
  removeItem: (key) => storedValues.delete(key),
  setItem: (key, value) => storedValues.set(key, String(value)),
});

const {
  getMock,
  gridState,
  navigateMock,
  routeState,
  storeListeners,
  storeState,
  validated,
} = vi.hoisted(() => {
  const validated = [
    {
      column_id: "created_at",
      filter_config: {
        filter_type: "datetime",
        filter_op: "between",
        filter_value: [
          "2026-03-01T00:00:00.000Z",
          "2026-06-01T00:00:00.000Z",
        ],
      },
    },
  ];
  return {
    getMock: vi.fn(),
    navigateMock: vi.fn(),
    gridState: { props: null, api: null },
    routeState: { observeId: "proj-1" },
    validated,
    storeListeners: new Set(),
    storeState: {
      setGridApi: vi.fn(),
      searchQuery: "",
      selectedAll: false,
      selectedRowsData: [],
      setSelectedAll: vi.fn(),
      setSelectedRowsData: vi.fn(),
      clearSelection: vi.fn(),
      columns: [],
      setColumns: vi.fn(),
      filters: validated,
      setFilters: vi.fn(),
    },
  };
});

vi.mock("ag-grid-react", async () => {
  const ReactModule = await import("react");
  const AgGridReact = ReactModule.forwardRef(
    function MockAgGridReact(props, _ref) {
      gridState.props = props;
      ReactModule.useImperativeHandle(
        _ref,
        () => ({
          get api() {
            return gridState.api;
          },
        }),
        [],
      );
      return (
        <div data-testid="ag-grid">{props.noRowsOverlayComponent?.()}</div>
      );
    },
  );
  return { AgGridReact };
});
vi.mock("src/styles/clean-data-table.css", () => ({}));
vi.mock("../Store/usersStore", async () => {
  const { useSyncExternalStore } = await import("react");
  const subscribe = (listener) => {
    storeListeners.add(listener);
    return () => storeListeners.delete(listener);
  };
  storeState.setFilters.mockImplementation((filters) => {
    storeState.filters = filters;
    storeListeners.forEach((listener) => listener());
  });
  const useUsersStore = () => {
    // Zustand filter or column updates must reach React.memo without changing props.
    useSyncExternalStore(subscribe, () => storeState.filters);
    useSyncExternalStore(subscribe, () => storeState.columns);
    return storeState;
  };
  useUsersStore.setState = vi.fn();
  return { default: useUsersStore };
});
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (value) => value }));
vi.mock("../common", () => ({
  getUsersColumnConfig: () => [
    { field: "last_active", headerName: "Last Active" },
    { field: "total_cost", headerName: "Total Cost" },
    { field: "num_sessions", headerName: "No. of Sessions" },
    { field: "avg_trace_latency", headerName: "Avg Latency" },
    { field: "eval_score", headerName: "Evals Pass Rate" },
  ],
  userTraceRowHeightMapping: { Short: { height: 40 } },
  buildUsersRequestFilters: (filters) => filters,
}));
vi.mock("../../LLMTracing/common", () => ({
  mergeCellStyle: () => () => ({}),
}));
vi.mock("src/sections/project-detail/CompareDrawer/NoRowsOverlay", () => ({
  default: (content) => content,
}));
vi.mock("react-router", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    // Record each call, then let the real router move.
    useNavigate: () => {
      const navigate = actual.useNavigate();
      return (...args) => {
        navigateMock(...args);
        return navigate(...args);
      };
    },
    useParams: () => ({ observeId: routeState.observeId }),
  };
});
vi.mock("src/utils/axios", () => ({
  readQuery: (...args) => getMock(...args),
  default: { get: (...args) => getMock(...args) },
  endpoints: { project: { getUsersList: () => "/projects/users/" } },
}));

import UsersGrid from "../UsersGrid";
import * as listCursorPagination from "../../LLMTracing/listCursorPagination";
import {
  OBSERVE_LIST_REFRESH_EVENT,
  OBSERVE_PAGE_CHANGED_EVENT,
} from "../../observeEvents";

const usersResponse = ({
  rows = [],
  totalCount = rows.length,
  countIsLowerBound = false,
  hasMore = false,
  nextCursor = null,
  queryComplete = !hasMore,
  queryStatus = queryComplete ? "complete" : "degraded",
} = {}) => ({
  data: {
    result: {
      table: rows,
      total_count: totalCount,
      count_is_lower_bound: countIsLowerBound,
      total_count_is_lower_bound: countIsLowerBound,
      has_more: hasMore,
      next_cursor: nextCursor,
      query_complete: queryComplete,
      query_status: queryStatus,
    },
  },
});

const row = (number) => ({
  user_id: `user-${number}`,
  end_user_id: `end-user-${number}`,
});

const makeGridParams = ({ startRow = 0, endRow = 25, sortModel = [] } = {}) => {
  let context = {};
  const api = {
    hideOverlay: vi.fn(),
    showNoRowsOverlay: vi.fn(),
    applyColumnState: vi.fn(),
    getGridOption: vi.fn(() => context),
    setGridOption: vi.fn((key, value) => {
      if (key === "context") context = value;
    }),
    refreshServerSide: vi.fn(),
    retryServerSideLoads: vi.fn(),
  };
  return {
    request: { startRow, endRow, sortModel },
    api,
    success: vi.fn(),
    fail: vi.fn(),
  };
};

const renderGrid = (overrides = {}) => {
  const props = {
    hasActiveFilter: false,
    setHasData: vi.fn(),
    setIsLoading: vi.fn(),
    setSearchState: vi.fn(),
    cellHeight: "Short",
    ...overrides,
  };
  render(<UsersGrid {...props} />);
  return props;
};

const readPage = async (params) => {
  gridState.api = params.api;
  await act(async () => {
    await gridState.props.serverSideDatasource.getRows(params);
  });
};

// AG Grid 35 LazyCache, reduced to whole blocks. A success with rowCount N
// drops every block at or beyond N. A failure marks a block failed. A retry
// re-stubs failed blocks, but the loader only requests rendered ones and
// never a block that is still loading. One request runs at a time
// (maxConcurrentDatasourceRequests is 1). The real load check runs on a
// timer, so tests call loadCheck() or settle() explicitly.
const createLazyCacheGrid = ({
  datasource = () => gridState.props.serverSideDatasource,
  pageSize = 25,
  blockSize = 25,
} = {}) => {
  const grid = {
    blocks: new Map(),
    rowCount: 5, // serverSideInitialRowCount
    page: 0,
    inFlight: null,
    requested: [],
  };
  const { api } = makeGridParams();
  const renderedBlocks = () => {
    const first = grid.page * pageSize;
    const last = Math.min(first + pageSize, grid.rowCount);
    const starts = [];
    const firstBlock = first - (first % blockSize);
    for (let start = firstBlock; start < last; start += blockSize) {
      starts.push(start);
    }
    return starts;
  };
  const request = (startRow) => {
    grid.blocks.set(startRow, "loading");
    grid.requested.push(startRow);
    const params = {
      request: { startRow, endRow: startRow + blockSize, sortModel: [] },
      api,
      success: vi.fn(({ rowCount }) => {
        grid.blocks.set(startRow, "loaded");
        grid.rowCount = rowCount;
        grid.blocks.forEach((_, start) => {
          if (start >= rowCount) grid.blocks.delete(start);
        });
      }),
      fail: vi.fn(() => {
        if (startRow < grid.rowCount) grid.blocks.set(startRow, "failed");
        else grid.blocks.delete(startRow);
      }),
    };
    gridState.api = api;
    grid.inFlight = datasource()
      .getRows(params)
      .finally(() => {
        grid.inFlight = null;
      });
    return params;
  };
  grid.loadCheck = () => {
    if (grid.inFlight) return undefined;
    const rendered = renderedBlocks().find((start) =>
      [undefined, "retry", "refresh"].includes(grid.blocks.get(start)),
    );
    const refresh = [...grid.blocks.keys()].find(
      (start) => grid.blocks.get(start) === "refresh",
    );
    const next = rendered ?? refresh;
    return next === undefined ? undefined : request(next);
  };
  grid.settle = async () => {
    let loading = true;
    while (loading) {
      await act(async () => {
        loading = Boolean(grid.loadCheck() || grid.inFlight);
        await grid.inFlight;
      });
    }
  };
  grid.goToPage = async (page) => {
    grid.page = page;
    await grid.settle();
  };
  grid.evict = (startRow) => grid.blocks.delete(startRow);
  Object.assign(api, {
    paginationGetPageSize: () => pageSize,
    paginationGetCurrentPage: () => grid.page,
    paginationGoToFirstPage: vi.fn(() => {
      grid.page = 0;
    }),
    paginationGoToPage: vi.fn((page) => {
      grid.page = page;
    }),
    ensureIndexVisible: vi.fn(),
    refreshServerSide: vi.fn(() => {
      grid.blocks.forEach((state, start) => {
        if (state === "loaded") grid.blocks.set(start, "refresh");
      });
    }),
    retryServerSideLoads: vi.fn(() => {
      grid.blocks.forEach((state, start) => {
        if (state === "failed") grid.blocks.set(start, "retry");
      });
    }),
  });
  grid.api = api;
  return grid;
};

// Serve each Users read by its cursor so a page the cursor cache answers
// without a network read doesn't shift later responses.
const serveUsersByCursor = (routes) =>
  getMock.mockImplementation(async (_url, { params }) => {
    const route = routes[params.cursor ?? "initial"];
    if (!route) throw new Error(`Unexpected users cursor ${params.cursor}`);
    return typeof route === "function" ? route() : route;
  });

const usersPage = (start, nextCursor = null) =>
  usersResponse({
    rows: Array.from({ length: 25 }, (_, index) => row(start + index)),
    hasMore: nextCursor !== null,
    nextCursor,
  });

// Thirteen empty checkpoints exhaust one bounded read and pause it at
// `${prefix}12`.
const emptyCheckpoints = (prefix) =>
  Object.fromEntries(
    Array.from({ length: 12 }, (_, index) => [
      `${prefix}${index}`,
      usersResponse({ hasMore: true, nextCursor: `${prefix}${index + 1}` }),
    ]),
  );

const resetGridTestState = () => {
  getMock.mockReset();
  navigateMock.mockReset();
  window.history.replaceState(null, "", "/dashboard/users");
  gridState.props = null;
  gridState.api = null;
  routeState.observeId = "proj-1";
  storeState.searchQuery = "";
  storeState.filters = validated;
  storeState.columns = [];
  storeState.clearSelection.mockReset();
  localStorage.clear();
};

describe("UsersGrid row click opens user detail with the list window", () => {
  const octWindow = JSON.stringify({
    dateFilter: ["2026-10-01 00:00:00", "2026-10-31 23:59:59"],
    dateOption: "Custom",
  });
  const novWindow = JSON.stringify({
    dateFilter: ["2026-11-01 00:00:00", "2026-11-30 23:59:59"],
    dateOption: "Custom",
  });
  const listUrl = (dateWindow) =>
    `/dashboard/users?${new URLSearchParams({ userDateFilter: dateWindow })}`;
  const clickRow = (handler, colId = "last_active") =>
    act(() => {
      handler({ colDef: { colId }, data: { user_id: "u 1" } });
    });
  const navigatedParams = () =>
    new URLSearchParams(navigateMock.mock.calls[0][0].split("?")[1]);

  beforeEach(() => {
    resetGridTestState();
    getMock.mockResolvedValue(usersResponse());
  });

  it("navigates to the detail page with the list's date window", async () => {
    window.history.replaceState(null, "", listUrl(octWindow));
    renderGrid();

    clickRow(gridState.props.onCellClicked);

    await waitFor(() =>
      expect(window.location.pathname).toBe("/dashboard/users/u%201"),
    );
    const current = new URLSearchParams(window.location.search);
    expect(current.get("userTab")).toBe("sessions");
    expect(current.get("sessionDateFilter")).toBe(octWindow);
    expect(current.get("primaryTraceDateFilter")).toBe(octWindow);
  });

  it("forwards the default Past 7D window when none is in the URL", () => {
    renderGrid();

    clickRow(gridState.props.onCellClicked);

    const params = navigatedParams();
    expect(JSON.parse(params.get("sessionDateFilter")).dateOption).toBe("7D");
    expect(params.get("primaryTraceDateFilter")).toBe(
      params.get("sessionDateFilter"),
    );
  });

  it("reads the window at click time from the first-render handler", () => {
    window.history.replaceState(null, "", listUrl(octWindow));
    renderGrid();
    const handler = gridState.props.onCellClicked;

    act(() => {
      window.history.pushState(null, "", listUrl(novWindow));
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    clickRow(handler);

    expect(navigatedParams().get("sessionDateFilter")).toBe(novWindow);
  });

  it("does not navigate from the actions column", () => {
    renderGrid();

    clickRow(gridState.props.onCellClicked, "actions");

    expect(navigateMock).not.toHaveBeenCalled();
  });
});

describe("UsersGrid deterministic pagination", () => {
  beforeEach(resetGridTestState);

  it("uses project and end-user identity for cross-project AG Grid rows", () => {
    renderGrid();

    const sharedUser = {
      user_id: "shared@example.com",
      end_user_id: "shared-end-user-id",
    };
    const firstId = gridState.props.getRowId({
      data: { ...sharedUser, project_id: "project-a" },
    });
    const secondId = gridState.props.getRowId({
      data: { ...sharedUser, project_id: "project-b" },
    });

    expect(firstId).toBe("project-a:shared-end-user-id");
    expect(secondId).toBe("project-b:shared-end-user-id");
    expect(firstId).not.toBe(secondId);
  });

  it("bounds retained blocks and concurrent server-side reads", () => {
    renderGrid();

    expect(gridState.props.pagination).toBe(true);
    expect(gridState.props.paginationPageSize).toBe(25);
    expect(gridState.props.paginationPageSizeSelector).toEqual([
      10, 25, 50, 100,
    ]);
    expect(gridState.props.cacheBlockSize).toBe(25);
    expect(gridState.props.maxBlocksInCache).toBe(5);
    expect(gridState.props.maxConcurrentDatasourceRequests).toBe(1);
  });

  it("preserves visible users on auto refresh and reports page navigation", () => {
    renderGrid();
    const params = makeGridParams();
    params.api.paginationGetCurrentPage = vi.fn(() => 0);
    gridState.api = params.api;
    const pageChanged = vi.fn();
    window.addEventListener(OBSERVE_PAGE_CHANGED_EVENT, pageChanged);

    act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));
    expect(params.api.refreshServerSide).toHaveBeenCalledWith({ purge: false });

    params.api.refreshServerSide.mockClear();
    params.api.paginationGetCurrentPage.mockReturnValue(1);
    act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));
    expect(params.api.refreshServerSide).not.toHaveBeenCalled();
    expect(pageChanged.mock.calls[0][0].detail).toEqual({ page: 2 });

    gridState.props.onPaginationChanged({
      api: { paginationGetCurrentPage: () => 1 },
    });
    expect(pageChanged).toHaveBeenCalledTimes(2);
    expect(pageChanged.mock.calls[1][0].detail).toEqual({ page: 2 });
    window.removeEventListener(OBSERVE_PAGE_CHANGED_EVENT, pageChanged);
  });

  it("does not stack user auto refreshes while a read is pending", async () => {
    let resolveResponse;
    getMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveResponse = resolve;
        }),
    );
    renderGrid();
    const params = makeGridParams();
    gridState.api = params.api;
    let pendingRead;
    act(() => {
      pendingRead = gridState.props.serverSideDatasource.getRows(params);
    });
    await waitFor(() => expect(resolveResponse).toBeTypeOf("function"));

    act(() => window.dispatchEvent(new Event(OBSERVE_LIST_REFRESH_EVENT)));
    expect(params.api.refreshServerSide).not.toHaveBeenCalled();

    await act(async () => {
      resolveResponse(usersResponse());
      await pendingRead;
    });
  });

  it("manual refresh discards later-page cursors and restarts on page one", async () => {
    const firstRows = Array.from({ length: 25 }, (_, index) => row(index));
    getMock
      .mockResolvedValueOnce(
        usersResponse({
          rows: firstRows,
          totalCount: 26,
          hasMore: true,
          nextCursor: "old-page-two",
        }),
      )
      .mockResolvedValueOnce(usersResponse({ rows: [row(25)], totalCount: 26 }))
      .mockResolvedValueOnce(usersResponse({ rows: [row(100)] }));
    const gridRef = React.createRef();
    renderGrid({ ref: gridRef });
    const firstPage = makeGridParams();
    await readPage(firstPage);
    const secondPage = makeGridParams({ startRow: 25, endRow: 50 });
    secondPage.api.paginationGoToFirstPage = vi.fn();
    await readPage(secondPage);
    expect(getMock.mock.calls[1][1].params.cursor).toBe("old-page-two");

    act(() => gridRef.current.refresh());
    expect(secondPage.api.paginationGoToFirstPage).toHaveBeenCalledOnce();
    expect(secondPage.api.refreshServerSide).toHaveBeenCalledWith({
      purge: false,
    });
    const freshPage = makeGridParams();
    await readPage(freshPage);
    expect(getMock).toHaveBeenCalledTimes(3);
    expect(getMock.mock.calls[2][1].params).not.toHaveProperty("cursor");
    expect(getMock.mock.calls[2][1].params.current_page_index).toBe(0);
    expect(freshPage.success).toHaveBeenCalledWith({
      rowData: [row(100)],
      rowCount: 1,
    });
  });

  it("retries a retained block with the fresh first page's cursor, even if the block was requested first", async () => {
    const pageRows = (start) =>
      Array.from({ length: 25 }, (_, index) => row(start + index));
    let resolveStale;
    getMock
      .mockResolvedValueOnce(
        usersResponse({
          rows: pageRows(0),
          totalCount: 80,
          hasMore: true,
          nextCursor: "old-page-two",
        }),
      )
      .mockResolvedValueOnce(
        usersResponse({
          rows: pageRows(25),
          totalCount: 80,
          hasMore: true,
          nextCursor: "old-page-three",
        }),
      )
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveStale = resolve;
          }),
      )
      .mockResolvedValueOnce(
        usersResponse({
          rows: pageRows(200),
          totalCount: 50,
          hasMore: true,
          nextCursor: "fresh-page-two",
        }),
      )
      .mockResolvedValueOnce(
        usersResponse({ rows: pageRows(225), totalCount: 50 }),
      );
    const gridRef = React.createRef();
    const props = renderGrid({ ref: gridRef });

    // Pages one and two are loaded, so page two is cached with a cursor for
    // page three; a page-three read is still in flight on that cursor.
    await readPage(makeGridParams());
    const cachedPageTwo = makeGridParams({ startRow: 25, endRow: 50 });
    cachedPageTwo.api.paginationGoToFirstPage = vi.fn();
    await readPage(cachedPageTwo);
    expect(getMock.mock.calls[1][1].params.cursor).toBe("old-page-two");
    const staleParams = makeGridParams({ startRow: 50, endRow: 75 });
    gridState.api = staleParams.api;
    staleParams.api.paginationGoToFirstPage = vi.fn();
    let staleRead;
    act(() => {
      staleRead = gridState.props.serverSideDatasource.getRows(staleParams);
    });
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(3));
    expect(getMock.mock.calls[2][1].params.cursor).toBe("old-page-three");

    await act(async () => {
      gridRef.current.refresh();
      await staleRead;
    });
    expect(staleParams.api.refreshServerSide).toHaveBeenCalledWith({
      purge: false,
    });

    const deferred = makeGridParams({ startRow: 25, endRow: 50 });
    await readPage(deferred);
    expect(deferred.fail).toHaveBeenCalledOnce();
    expect(deferred.success).not.toHaveBeenCalled();
    expect(getMock).toHaveBeenCalledTimes(3);

    const freshPageOne = makeGridParams();
    const freshPageTwo = {
      ...makeGridParams({ startRow: 25, endRow: 50 }),
      api: freshPageOne.api,
    };
    let retriedRead;
    freshPageOne.api.retryServerSideLoads.mockImplementation(() => {
      retriedRead = gridState.props.serverSideDatasource.getRows(freshPageTwo);
    });
    await readPage(freshPageOne);
    await act(async () => retriedRead);
    expect(freshPageOne.success).toHaveBeenCalledWith({
      rowData: pageRows(200),
      rowCount: 26,
    });
    expect(getMock.mock.calls[3][1].params).not.toHaveProperty("cursor");
    expect(freshPageOne.api.retryServerSideLoads).toHaveBeenCalledOnce();
    expect(getMock.mock.calls[4][1].params.cursor).toBe("fresh-page-two");
    expect(freshPageTwo.success).toHaveBeenCalledWith({
      rowData: pageRows(225),
      rowCount: 50,
    });
    expect(props.setIsLoading).toHaveBeenLastCalledWith(false);

    // The pre-refresh generation's late response is dropped.
    resolveStale(usersResponse({ rows: pageRows(50) }));
    await act(async () => staleRead);
    expect(staleParams.success).not.toHaveBeenCalled();
    expect(staleParams.fail).toHaveBeenCalledTimes(1);
  });

  it("does not read a missing predecessor for a block beyond the fresh row count", async () => {
    const pageRows = (start) =>
      Array.from({ length: 25 }, (_, index) => row(start + index));
    getMock
      .mockResolvedValueOnce(
        usersResponse({
          rows: pageRows(0),
          totalCount: 75,
          hasMore: true,
          nextCursor: "old-page-two",
        }),
      )
      .mockResolvedValueOnce(
        usersResponse({
          rows: pageRows(25),
          totalCount: 75,
          hasMore: true,
          nextCursor: "old-page-three",
        }),
      )
      .mockResolvedValueOnce(
        usersResponse({ rows: pageRows(50), totalCount: 75 }),
      )
      .mockResolvedValueOnce(
        usersResponse({
          rows: pageRows(100),
          totalCount: 75,
          hasMore: true,
          nextCursor: "fresh-page-two",
        }),
      )
      .mockResolvedValueOnce(
        usersResponse({
          rows: pageRows(125),
          totalCount: 75,
          hasMore: true,
          nextCursor: "fresh-page-three",
        }),
      );
    const gridRef = React.createRef();
    renderGrid({ ref: gridRef });

    await readPage(makeGridParams());
    await readPage(makeGridParams({ startRow: 25, endRow: 50 }));
    await readPage(makeGridParams({ startRow: 50, endRow: 75 }));
    act(() => gridRef.current.refresh());

    const freshPageOne = makeGridParams();
    const deferredPageTwo = {
      ...makeGridParams({ startRow: 50, endRow: 75 }),
      api: freshPageOne.api,
    };
    await readPage(deferredPageTwo);
    expect(deferredPageTwo.fail).toHaveBeenCalledOnce();
    expect(getMock).toHaveBeenCalledTimes(3);

    await readPage(freshPageOne);
    expect(freshPageOne.success).toHaveBeenCalledWith({
      rowData: pageRows(100),
      rowCount: 26,
    });
    // Rows 50-74 are gone after the count shrinks. Don't re-request them or
    // read rows 25-49 until the grid actually needs that block.
    expect(getMock).toHaveBeenCalledTimes(4);
    expect(getMock.mock.calls[3][1].params).not.toHaveProperty("cursor");
    expect(freshPageOne.api.retryServerSideLoads).not.toHaveBeenCalled();

    const next = makeGridParams({ startRow: 25, endRow: 50 });
    await readPage(next);
    expect(getMock).toHaveBeenCalledTimes(5);
    expect(getMock.mock.calls[4][1].params.cursor).toBe("fresh-page-two");
    expect(next.success).toHaveBeenCalledWith({
      rowData: pageRows(125),
      rowCount: 51,
    });
  });

  it.each([25, 50])(
    "continues the paused first block from a deferred block with pagination size %i",
    async (paginationPageSize) => {
      const gridRef = React.createRef();
      const props = renderGrid({ ref: gridRef });
      const pageTwo = { startRow: 25, endRow: 50 };
      getMock
        .mockResolvedValueOnce(
          usersResponse({
            rows: Array.from({ length: 25 }, (_, index) => row(index)),
            hasMore: true,
            nextCursor: "old-page-two",
          }),
        )
        .mockResolvedValueOnce(usersResponse({ rows: [row(25)] }));
      await readPage(makeGridParams());
      await readPage(makeGridParams(pageTwo));
      act(() => gridRef.current.refresh());

      // Sparse matches exhaust the bounded attempt without proving page two.
      for (let i = 0; i < 13; i += 1) {
        getMock.mockResolvedValueOnce(
          usersResponse({ hasMore: true, nextCursor: `checkpoint-${i}` }),
        );
      }
      const first = makeGridParams();
      await readPage(first);
      expect(first.fail).toHaveBeenCalledOnce();
      expect(getMock).toHaveBeenCalledTimes(15);

      const retained = makeGridParams(pageTwo);
      await readPage(retained);
      expect(getMock).toHaveBeenCalledTimes(15);
      expect(retained.fail).toHaveBeenCalledOnce();
      expect(retained.api.retryServerSideLoads).not.toHaveBeenCalled();
      expect(retained.success).not.toHaveBeenCalled();
      expect(props.setIsLoading).toHaveBeenLastCalledWith(false);
      expect(props.setSearchState).not.toHaveBeenCalledWith("error");
      expect(
        screen.getByRole("button", { name: "Continue search" }),
      ).toBeVisible();

      // Retry queues only rendered failed stubs. The later block can be on
      // another pagination page, or scrolled into view on the same larger page.
      const api = retained.api;
      let currentPage = Math.floor(
        retained.request.startRow / paginationPageSize,
      );
      let firstVisibleRow = retained.request.startRow;
      api.paginationGetPageSize = () => paginationPageSize;
      api.paginationGoToPage = (page) => {
        if (page !== currentPage) firstVisibleRow = page * paginationPageSize;
        currentPage = page;
      };
      api.ensureIndexVisible = (index) => {
        if (Math.floor(index / paginationPageSize) === currentPage) {
          firstVisibleRow = index;
        }
      };
      let queued;
      api.retryServerSideLoads.mockImplementation(() => {
        const startRow = Math.floor(firstVisibleRow / 25) * 25;
        queued = {
          ...makeGridParams({ startRow, endRow: startRow + 25 }),
          api,
        };
      });

      await userEvent.click(
        screen.getByRole("button", { name: "Continue search" }),
      );
      expect(queued.request.startRow).toBe(0);
      expect(getMock).toHaveBeenCalledTimes(15);
      expect(
        screen.getByRole("button", { name: "Continue search" }),
      ).toBeVisible();

      getMock.mockResolvedValueOnce(usersResponse({ rows: [row(88)] }));
      await readPage(queued);
      expect(getMock).toHaveBeenCalledTimes(16);
      expect(getMock.mock.calls[15][1].params.cursor).toBe("checkpoint-12");
      expect(queued.success).toHaveBeenCalledWith({
        rowData: [row(88)],
        rowCount: 1,
      });
      expect(screen.queryByRole("status")).not.toBeInTheDocument();
    },
  );

  it("models AG Grid 35 LazyCache block drops and loading blocks in its test double", async () => {
    const reads = [];
    const grid = createLazyCacheGrid({
      datasource: () => ({
        getRows: (params) =>
          new Promise((resolve) => reads.push({ params, resolve })),
      }),
    });
    const finish = async (outcome) => {
      const { params, resolve } = reads.at(-1);
      outcome(params);
      resolve();
      await act(async () => grid.inFlight);
    };

    grid.loadCheck();
    expect(grid.loadCheck()).toBeUndefined();
    expect(grid.requested).toEqual([0]);
    await finish((params) => params.success({ rowData: [], rowCount: 76 }));

    grid.page = 2;
    grid.loadCheck();
    await finish((params) => params.fail());
    expect(grid.blocks.get(50)).toBe("failed");

    // A retry loads a failed block only once it's rendered, and never
    // requests a block that is still loading.
    grid.page = 0;
    grid.api.retryServerSideLoads();
    expect(grid.loadCheck()).toBeUndefined();
    grid.page = 2;
    grid.loadCheck();
    grid.api.retryServerSideLoads();
    expect(grid.loadCheck()).toBeUndefined();
    expect(grid.requested).toEqual([0, 50, 50]);
    await finish((params) => params.success({ rowData: [], rowCount: 76 }));

    // A smaller rowCount drops every block at or beyond it.
    grid.evict(0);
    grid.page = 0;
    grid.loadCheck();
    await finish((params) => params.success({ rowData: [], rowCount: 26 }));
    expect([...grid.blocks.keys()]).toEqual([0]);
    expect(grid.rowCount).toBe(26);
  });

  it("keeps the largest row count when an evicted earlier block is read again", async () => {
    let resumeRead;
    serveUsersByCursor({
      initial: usersPage(0, "p1"),
      p1: usersPage(25, "p2"),
      p2: usersPage(50, "p3"),
      p3: usersResponse({ hasMore: true, nextCursor: "c0" }),
      ...emptyCheckpoints("c"),
      c12: () =>
        new Promise((resolve) => {
          resumeRead = resolve;
        }),
    });
    renderGrid();
    const grid = createLazyCacheGrid();
    await grid.settle();
    await grid.goToPage(1);
    await grid.goToPage(2);
    await grid.goToPage(3);
    expect(grid.blocks.get(75)).toBe("failed");
    expect(screen.getByRole("status")).toBeVisible();

    // maxBlocksInCache evicts page one; going back reads it again.
    grid.evict(0);
    await grid.goToPage(0);
    const revisit = grid.requested.length;
    expect(grid.requested.at(-1)).toBe(0);
    expect(grid.blocks.get(0)).toBe("loaded");
    expect(grid.rowCount).toBe(76);
    expect(grid.blocks.get(75)).toBe("failed");
    expect(screen.getByRole("status")).toBeVisible();

    await userEvent.click(
      screen.getByRole("button", { name: "Continue search" }),
    );
    expect(grid.api.paginationGoToPage).toHaveBeenLastCalledWith(3);
    act(() => {
      grid.loadCheck();
    });
    expect(grid.requested.slice(revisit)).toEqual([75]);
    expect(grid.blocks.get(75)).toBe("loading");
    await waitFor(() =>
      expect(getMock.mock.lastCall[1].params.cursor).toBe("c12"),
    );

    resumeRead(
      usersResponse({
        rows: Array.from({ length: 5 }, (_, index) => row(75 + index)),
      }),
    );
    await grid.settle();
    expect(grid.blocks.get(75)).toBe("loaded");
    expect(grid.rowCount).toBe(80);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("keeps a read in flight when Continue is clicked from a deferred later page", async () => {
    let fresh = false;
    let resumeRead;
    serveUsersByCursor({
      initial: () =>
        fresh
          ? usersResponse({ hasMore: true, nextCursor: "c0" })
          : usersPage(0, "old-p1"),
      "old-p1": usersPage(25, "old-p2"),
      ...emptyCheckpoints("c"),
      c12: () =>
        new Promise((resolve) => {
          resumeRead = resolve;
        }),
      "fresh-p1": usersPage(125),
    });
    const gridRef = React.createRef();
    renderGrid({ ref: gridRef });
    const grid = createLazyCacheGrid();
    await grid.settle();
    await grid.goToPage(1);

    fresh = true;
    act(() => gridRef.current.refresh());
    await grid.settle();
    // The fresh page one paused. Its retained successor was deferred
    // without a read.
    expect(getMock).toHaveBeenCalledTimes(15);
    expect(grid.blocks.get(0)).toBe("failed");
    expect(grid.blocks.get(25)).toBe("failed");
    await grid.goToPage(1);
    expect(getMock).toHaveBeenCalledTimes(15);

    await userEvent.click(
      screen.getByRole("button", { name: "Continue search" }),
    );
    expect(grid.api.paginationGoToPage).toHaveBeenLastCalledWith(0);
    act(() => {
      grid.loadCheck();
    });
    expect(grid.blocks.get(0)).toBe("loading");
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(16));
    expect(getMock.mock.calls[15][1].params.cursor).toBe("c12");
    expect(
      screen.getByRole("button", { name: "Continue search" }),
    ).toBeVisible();

    resumeRead(usersPage(100, "fresh-p1"));
    await grid.settle();
    expect(grid.blocks.get(0)).toBe("loaded");
    expect(grid.rowCount).toBe(26);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();

    await grid.goToPage(1);
    expect(getMock).toHaveBeenCalledTimes(17);
    expect(getMock.mock.calls[16][1].params.cursor).toBe("fresh-p1");
    expect(grid.blocks.get(25)).toBe("loaded");
    expect(grid.rowCount).toBe(50);
  });

  it("continues the earliest paused block first, then the next one", async () => {
    serveUsersByCursor({
      initial: usersPage(0, "p1"),
      p1: usersPage(25, "p2"),
      p2: usersPage(50, "p3"),
      p3: usersPage(75, "p4"),
    });
    const loadExactPage = listCursorPagination.loadExactListPage;
    const limitCode =
      listCursorPagination.LIST_CURSOR_CONTINUATION_LIMIT_ERROR_CODE;
    const pausing = new Set();
    const loadPage = vi
      .spyOn(listCursorPagination, "loadExactListPage")
      .mockImplementation((options) =>
        pausing.has(options.pageNumber)
          ? Promise.reject(
              Object.assign(new Error("paused"), { code: limitCode }),
            )
          : loadExactPage(options),
      );
    try {
      renderGrid();
      const grid = createLazyCacheGrid();
      await grid.settle();
      await grid.goToPage(1);
      await grid.goToPage(2);
      await grid.goToPage(3);
      expect(grid.rowCount).toBe(101);

      // Both evicted blocks pause when read again. The later block pauses
      // first, so Continue must pick the earliest block, not the first pause.
      pausing.add(1).add(3);
      grid.evict(25);
      grid.evict(75);
      await grid.goToPage(3);
      await grid.goToPage(1);
      expect(grid.blocks.get(75)).toBe("failed");
      expect(grid.blocks.get(25)).toBe("failed");
      pausing.clear();
      // Leave the user on another page so Continue has to move.
      await grid.goToPage(2);
      const pausedReads = grid.requested.length;

      const continueSearch = () =>
        userEvent.click(
          screen.getByRole("button", { name: "Continue search" }),
        );
      await continueSearch();
      expect(grid.api.paginationGoToPage).toHaveBeenLastCalledWith(1);
      await grid.settle();
      expect(grid.requested.at(-1)).toBe(25);
      expect(grid.blocks.get(25)).toBe("loaded");
      expect(grid.rowCount).toBe(101);
      expect(screen.getByRole("status")).toBeVisible();

      await continueSearch();
      expect(grid.api.paginationGoToPage).toHaveBeenLastCalledWith(3);
      await grid.settle();
      expect(grid.requested.slice(pausedReads)).toEqual([25, 75]);
      expect(grid.blocks.get(75)).toBe("loaded");
      expect(screen.queryByRole("status")).not.toBeInTheDocument();
    } finally {
      loadPage.mockRestore();
    }
  });

  it("opts the first unsorted request into cursor mode with the active filters", async () => {
    getMock.mockResolvedValue(usersResponse());
    renderGrid();

    const params = makeGridParams();
    await readPage(params);

    expect(getMock).toHaveBeenCalledTimes(1);
    const [url, config] = getMock.mock.calls[0];
    expect(url).toBe("/projects/users/");
    expect(config.params).toEqual(
      expect.objectContaining({
        project_id: "proj-1",
        filters: JSON.stringify(validated),
        current_page_index: 0,
        cursor_mode: true,
        page_size: 25,
        requested_columns: JSON.stringify([
          "avg_trace_latency",
          "eval_score",
          "last_active",
          "num_sessions",
          "total_cost",
        ]),
        attribute_keys: "[]",
      }),
    );
    expect(config.params).not.toHaveProperty("cursor");
    expect(params.success).toHaveBeenCalledWith({ rowData: [], rowCount: 0 });
  });

  it("uses the opaque cursor for page N and never sends a numbered page with it", async () => {
    const firstRows = Array.from({ length: 25 }, (_, index) => row(index));
    getMock
      .mockResolvedValueOnce(
        usersResponse({
          rows: firstRows,
          totalCount: 26,
          countIsLowerBound: true,
          hasMore: true,
          nextCursor: "signed-users-page-2",
        }),
      )
      .mockResolvedValueOnce(usersResponse({ rows: [row(25)] }));
    renderGrid();

    const firstPage = makeGridParams();
    await readPage(firstPage);
    const secondPage = makeGridParams({ startRow: 25, endRow: 50 });
    await readPage(secondPage);

    expect(getMock).toHaveBeenCalledTimes(2);
    expect(getMock.mock.calls[1][1].params).toEqual(
      expect.objectContaining({
        cursor_mode: true,
        cursor: "signed-users-page-2",
        page_size: 25,
      }),
    );
    expect(getMock.mock.calls[1][1].params).not.toHaveProperty(
      "current_page_index",
    );
    expect(secondPage.success).toHaveBeenCalledWith({
      rowData: [row(25)],
      rowCount: 26,
    });
  });

  it("follows sparse empty checkpoints before publishing a visible page", async () => {
    getMock
      .mockResolvedValueOnce(
        usersResponse({
          hasMore: true,
          nextCursor: "checkpoint-1",
          countIsLowerBound: true,
        }),
      )
      .mockResolvedValueOnce(
        usersResponse({
          rows: [row(20)],
          totalCount: 2,
          countIsLowerBound: true,
          hasMore: true,
          nextCursor: "signed-users-page-2",
        }),
      )
      .mockResolvedValueOnce(usersResponse({ rows: [row(21)] }));
    renderGrid();

    const firstPage = makeGridParams();
    await readPage(firstPage);

    expect(firstPage.success).toHaveBeenCalledTimes(1);
    expect(firstPage.success).toHaveBeenCalledWith({
      rowData: [row(20), row(21)],
      rowCount: 2,
    });
    expect(getMock.mock.calls[1][1].params).toEqual(
      expect.objectContaining({ cursor_mode: true, cursor: "checkpoint-1" }),
    );
    expect(getMock.mock.calls[1][1].params).not.toHaveProperty(
      "current_page_index",
    );

    expect(getMock.mock.calls[2][1].params.cursor).toBe("signed-users-page-2");
  });

  it("stops automatic retries at the bound and preserves the manual retry cursor", async () => {
    Array.from({ length: 13 }, (_, index) =>
      usersResponse({
        hasMore: true,
        nextCursor: `checkpoint-${index}`,
        countIsLowerBound: true,
      }),
    ).forEach((response) => getMock.mockResolvedValueOnce(response));
    getMock.mockResolvedValueOnce(usersResponse({ rows: [row(88)] }));
    const props = renderGrid();

    const boundedRound = makeGridParams();
    const getLocaleText = gridState.props.getLocaleText;
    boundedRound.fail.mockImplementation(() => {
      // The grid reads these labels inside fail(), before React renders the
      // continuation banner. CSS cannot replace the failed-row ARIA label.
      expect(getLocaleText({ key: "loadingError", defaultValue: "ERR" })).toBe(
        "Preparing exact results. Refresh or retry to continue.",
      );
      expect(
        getLocaleText({
          key: "ariaSkeletonCellLoadingFailed",
          defaultValue: "Row failed to load",
        }),
      ).toBe("Preparing exact results. Refresh or retry to continue.");
    });
    await readPage(boundedRound);

    expect(getMock).toHaveBeenCalledTimes(13);
    expect(boundedRound.success).not.toHaveBeenCalled();
    expect(boundedRound.api.showNoRowsOverlay).not.toHaveBeenCalled();
    expect(boundedRound.fail).toHaveBeenCalledTimes(1);
    expect(boundedRound.api.retryServerSideLoads).not.toHaveBeenCalled();
    expect(props.setHasData).not.toHaveBeenCalledWith(false);
    expect(props.setIsLoading).toHaveBeenCalledWith(false);
    expect(props.setSearchState).not.toHaveBeenCalledWith("error");
    expect(screen.getByRole("status")).toHaveTextContent(
      "Preparing exact results. Refresh or retry to continue.",
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(gridState.props.className).toContain("ag-grid-cursor-paused");
    expect(gridState.props.noRowsOverlayComponent()).toBeNull();
    expect(gridState.props.getLocaleText).toBe(getLocaleText);
    expect(
      getLocaleText({ key: "noRowsToShow", defaultValue: "No Rows" }),
    ).toBe("No Rows");

    await userEvent.click(
      screen.getByRole("button", { name: "Continue search" }),
    );
    expect(boundedRound.api.retryServerSideLoads).toHaveBeenCalledOnce();
    expect(boundedRound.api.refreshServerSide).not.toHaveBeenCalled();
    expect(
      screen.getByRole("button", { name: "Continue search" }),
    ).toBeVisible();

    // A deliberate retry resumes the retained exact checkpoint. The bounded
    // automatic read itself never spins or publishes a false empty page.
    const resumedPage = makeGridParams();
    await readPage(resumedPage);

    expect(
      screen.queryByRole("button", { name: "Continue search" }),
    ).not.toBeInTheDocument();
    expect(gridState.props.className).not.toContain("ag-grid-cursor-paused");
    expect(
      getLocaleText({
        key: "ariaSkeletonCellLoadingFailed",
        defaultValue: "Row failed to load",
      }),
    ).toBe("Row failed to load");

    expect(getMock.mock.calls[13][1].params).toEqual(
      expect.objectContaining({
        cursor_mode: true,
        cursor: "checkpoint-12",
      }),
    );
    expect(resumedPage.success).toHaveBeenCalledWith({
      rowData: [row(88)],
      rowCount: 1,
    });
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("retains a short intermediate block and overflow across a continuation pause", async () => {
    Array.from({ length: 13 }, (_, index) =>
      usersResponse({
        rows: [row(index)],
        totalCount: index + 1,
        countIsLowerBound: true,
        hasMore: true,
        nextCursor: `checkpoint-${index}`,
      }),
    ).forEach((response) => getMock.mockResolvedValueOnce(response));
    getMock
      .mockResolvedValueOnce(
        usersResponse({
          // Include the boundary row again to exercise buffered deduplication.
          rows: Array.from({ length: 14 }, (_, index) => row(index + 12)),
          totalCount: 26,
          countIsLowerBound: true,
          hasMore: true,
          nextCursor: "after-user-25",
        }),
      )
      .mockResolvedValueOnce(
        usersResponse({ rows: [row(26)], totalCount: 27 }),
      );
    const props = renderGrid();
    const boundedRound = makeGridParams();

    await readPage(boundedRound);

    expect(getMock).toHaveBeenCalledTimes(13);
    expect(boundedRound.success).not.toHaveBeenCalled();
    expect(boundedRound.api.setGridOption).not.toHaveBeenCalled();
    expect(boundedRound.api.showNoRowsOverlay).not.toHaveBeenCalled();
    expect(storeState.clearSelection).not.toHaveBeenCalled();
    expect(props.setHasData).not.toHaveBeenCalledWith(false);

    await userEvent.click(
      screen.getByRole("button", { name: "Continue search" }),
    );
    const resumedPage = makeGridParams();
    await readPage(resumedPage);

    expect(getMock.mock.calls[13][1].params.cursor).toBe("checkpoint-12");
    expect(getMock.mock.calls[13][1].params).not.toHaveProperty(
      "current_page_index",
    );
    expect(resumedPage.success).toHaveBeenCalledWith({
      rowData: Array.from({ length: 25 }, (_, index) => row(index)),
      rowCount: 26,
    });

    const secondPage = makeGridParams({ startRow: 25, endRow: 50 });
    await readPage(secondPage);

    expect(getMock).toHaveBeenCalledTimes(15);
    expect(getMock.mock.calls[14][1].params.cursor).toBe("after-user-25");
    expect(secondPage.success).toHaveBeenCalledWith({
      rowData: [row(25), row(26)],
      rowCount: 27,
    });
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it.each(["complete", "failure"])(
    "renders a real AG Grid continuation pause as preparing before a %s retry",
    async (outcome) => {
      const { createGrid, ModuleRegistry } = await import("ag-grid-community");
      const { AllEnterpriseModule } = await import("ag-grid-enterprise");
      ModuleRegistry.registerModules([AllEnterpriseModule]);
      Array.from({ length: 13 }, (_, index) =>
        usersResponse({
          hasMore: true,
          nextCursor: `checkpoint-${index}`,
          countIsLowerBound: true,
        }),
      ).forEach((response) => getMock.mockResolvedValueOnce(response));
      let finishRetry;
      getMock.mockImplementationOnce(
        () =>
          new Promise((resolve, reject) => {
            finishRetry = () =>
              outcome === "complete"
                ? resolve(usersResponse({ rows: [row(88)] }))
                : reject({ response: { status: 500 } });
          }),
      );
      renderGrid();
      const host = document.createElement("div");
      document.body.appendChild(host);
      // Apply the real paused-grid stylesheet to the grid's own class names.
      const style = document.createElement("style");
      style.textContent = readFileSync(
        "src/styles/clean-data-table.css",
        "utf8",
      );
      document.head.appendChild(style);
      let api;
      try {
        act(() => {
          api = createGrid(host, {
            theme: "legacy",
            domLayout: "autoHeight",
            columnDefs: [{ field: "user_id" }],
            rowModelType: "serverSide",
            cacheBlockSize: 25,
            maxConcurrentDatasourceRequests: 1,
            serverSideInitialRowCount: 5,
            suppressServerSideFullWidthLoadingRow: true,
            getLocaleText: gridState.props.getLocaleText,
            serverSideDatasource: gridState.props.serverSideDatasource,
          });
          gridState.api = api;
        });

        await waitFor(() => {
          expect(
            host.querySelector(
              '[aria-label="Preparing exact results. Refresh or retry to continue."]',
            ),
          ).not.toBeNull();
        });
        expect(
          host.querySelector('[aria-label="Row failed to load"]'),
        ).toBeNull();
        expect(host.textContent).not.toContain("ERR");
        expect(getMock).toHaveBeenCalledTimes(13);
        host.className = gridState.props.className;
        expect(host.className).toContain("ag-grid-cursor-paused");
        expect(
          getComputedStyle(host.querySelector(".ag-skeleton-container"))
            .visibility,
        ).toBe("hidden");

        await userEvent.click(
          screen.getByRole("button", { name: "Continue search" }),
        );
        // While the retried read is in flight, the paused grid still shows
        // AG Grid's loading skeleton rather than a blank row.
        await waitFor(() => expect(getMock).toHaveBeenCalledTimes(14));
        const skeleton = await waitFor(() => {
          const effect = host.querySelector(".ag-skeleton-effect");
          expect(effect).not.toBeNull();
          return effect;
        });
        host.className = gridState.props.className;
        expect(host.className).toContain("ag-grid-cursor-paused");
        expect(getComputedStyle(skeleton).visibility).toBe("visible");
        await act(async () => finishRetry());
        if (outcome === "complete") {
          await waitFor(() =>
            expect(api.getDisplayedRowAtIndex(0)?.data).toEqual(row(88)),
          );
          expect(api.getDisplayedRowCount()).toBe(1);
        } else {
          await waitFor(() =>
            expect(
              host.querySelector('[aria-label="Row failed to load"]'),
            ).not.toBeNull(),
          );
          expect(screen.getByRole("alert")).toHaveTextContent(
            "We couldn't load this data. Please retry in a moment.",
          );
        }
        expect(getMock).toHaveBeenCalledTimes(14);
        expect(getMock.mock.calls[13][1].params.cursor).toBe("checkpoint-12");
        expect(screen.queryByRole("status")).not.toBeInTheDocument();
      } finally {
        act(() => api?.destroy());
        host.remove();
        style.remove();
      }
    },
  );

  it("clears explicit sorts and keeps deterministic cursor pagination", async () => {
    getMock
      .mockResolvedValueOnce(
        usersResponse({
          hasMore: true,
          nextCursor: "signed-users-page-2",
          countIsLowerBound: true,
        }),
      )
      .mockResolvedValueOnce(usersResponse());
    renderGrid();

    const sortModel = [{ colId: "total_cost", sort: "desc" }];
    const firstPage = makeGridParams({ sortModel });
    await readPage(firstPage);
    const secondPage = makeGridParams({ startRow: 25, endRow: 50, sortModel });
    await readPage(secondPage);

    expect(getMock.mock.calls[0][1].params).toEqual(
      expect.objectContaining({
        current_page_index: 0,
        sort_params: "[]",
        cursor_mode: true,
      }),
    );
    expect(getMock.mock.calls[1][1].params).toEqual(
      expect.objectContaining({
        sort_params: "[]",
        cursor_mode: true,
        cursor: "signed-users-page-2",
      }),
    );
    expect(getMock.mock.calls[1][1].params).not.toHaveProperty(
      "current_page_index",
    );
  });

  it("disables every global sort control until a bounded sort exists", () => {
    storeState.columns = [
      { id: "last_active", isVisible: true },
      { id: "total_cost", isVisible: true },
      { id: "num_sessions", isVisible: true },
      { id: "avg_trace_latency", isVisible: true },
      { id: "eval_score", isVisible: true },
      {
        id: "customer_tier",
        name: "Customer tier",
        isVisible: true,
        groupBy: "Custom Columns",
      },
    ];

    renderGrid();

    const sortability = Object.fromEntries(
      gridState.props.columnDefs.map(({ colId, sortable }) => [
        colId,
        sortable,
      ]),
    );
    expect(sortability).toEqual({
      last_active: false,
      total_cost: false,
      num_sessions: false,
      avg_trace_latency: false,
      eval_score: false,
      customer_tier: false,
    });
  });

  it("clears a stale unsupported stored sort without sending it to the API", async () => {
    localStorage.setItem(
      "ag-grid-sort-model-proj-1",
      JSON.stringify([{ colId: "num_sessions", sort: "desc" }]),
    );
    getMock.mockResolvedValue(usersResponse());
    renderGrid();

    const params = makeGridParams({
      sortModel: [{ colId: "num_sessions", sort: "desc" }],
    });
    await readPage(params);

    expect(localStorage.getItem("ag-grid-sort-model-proj-1")).toBeNull();
    expect(params.api.applyColumnState).toHaveBeenLastCalledWith({
      state: [],
      defaultState: { sort: null },
    });
    expect(getMock.mock.calls[0][1].params).toEqual(
      expect.objectContaining({
        sort_params: "[]",
        cursor_mode: true,
      }),
    );
  });

  it("clears all stored sorts from the previously unbounded contract", async () => {
    localStorage.setItem(
      "ag-grid-sort-model-proj-1",
      JSON.stringify([
        { colId: "num_sessions", sort: "desc" },
        { colId: "total_cost", sort: "asc" },
      ]),
    );
    getMock.mockResolvedValue(usersResponse());
    renderGrid();

    const params = makeGridParams();
    await readPage(params);

    expect(localStorage.getItem("ag-grid-sort-model-proj-1")).toBeNull();
    expect(params.api.applyColumnState).toHaveBeenCalledWith({
      state: [],
      defaultState: { sort: null },
    });
  });

  it("fails closed on a repeated checkpoint instead of returning a false empty page", async () => {
    getMock
      .mockResolvedValueOnce(
        usersResponse({ hasMore: true, nextCursor: "same-checkpoint" }),
      )
      .mockResolvedValueOnce(
        usersResponse({ hasMore: true, nextCursor: "same-checkpoint" }),
      );
    const props = renderGrid();
    const params = makeGridParams();

    await readPage(params);

    expect(params.fail).toHaveBeenCalledTimes(1);
    expect(params.success).not.toHaveBeenCalled();
    expect(props.setSearchState).toHaveBeenCalledWith("error");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "We couldn't load this data. Please retry in a moment.",
    );
  });

  it.each([
    {
      status: 500,
      detail: "Code: 159. DB::Exception: Timeout exceeded. private stack trace",
    },
    {
      status: 422,
      detail: "user_sort_unsupported: internal derived sort details",
    },
  ])(
    "sanitizes HTTP $status and preserves selection instead of accepting an empty result",
    async ({ status, detail }) => {
      getMock.mockRejectedValue({
        response: {
          status,
          data: { detail },
        },
      });
      renderGrid();
      const params = makeGridParams();

      await readPage(params);

      expect(params.fail).toHaveBeenCalledTimes(1);
      expect(params.success).not.toHaveBeenCalled();
      expect(storeState.clearSelection).not.toHaveBeenCalled();
      expect(await screen.findByRole("alert")).toHaveTextContent(
        "We couldn't load this data. Please retry in a moment.",
      );
      expect(screen.queryByText(/DB::Exception/i)).not.toBeInTheDocument();
      expect(
        screen.queryByText(/user_sort_unsupported/i),
      ).not.toBeInTheDocument();
    },
  );

  it("treats a superseded request cancellation as neutral", async () => {
    getMock.mockRejectedValueOnce(
      Object.assign(new Error("canceled"), { code: "ERR_CANCELED" }),
    );
    const props = renderGrid();
    const params = makeGridParams();

    await readPage(params);

    expect(params.fail).toHaveBeenCalledTimes(1);
    expect(params.success).not.toHaveBeenCalled();
    expect(props.setSearchState).not.toHaveBeenCalledWith("error");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it.each(["success", "failure"])(
    "releases the real concurrency-one scheduler before a cancelled transport's late %s",
    async (outcome) => {
      const { createGrid, ModuleRegistry } = await import("ag-grid-community");
      const { AllEnterpriseModule } = await import("ag-grid-enterprise");
      ModuleRegistry.registerModules([AllEnterpriseModule]);
      let finishOld;
      let finishCurrent;
      getMock
        .mockImplementationOnce(
          () => new Promise((resolve, reject) => {
            finishOld = () => outcome === "success"
              ? resolve(usersResponse({ rows: [row(1)] }))
              : reject(new Error("obsolete transport failure"));
          }),
        )
        .mockImplementationOnce(
          () => new Promise((resolve) => {
            finishCurrent = () => resolve(usersResponse({ rows: [row(99)] }));
          }),
        );
      const mixedFilter = (values, types) => [
        ...validated,
        {
          column_id: "mixed",
          property_id: "custom_attribute:mixed",
          filter_config: {
            filter_type: "text",
            filter_op: "in",
            filter_value: values,
            col_type: "SPAN_ATTRIBUTE",
            attribute_value_types: types,
          },
        },
      ];
      storeState.filters = mixedFilter(["7"], ["string"]);
      const props = renderGrid();
      const reads = [];
      const trackDatasource = (datasource) => ({
        getRows(params) {
          const tracked = {
            ...params,
            success: vi.fn(params.success),
            fail: vi.fn(params.fail),
          };
          reads.push(tracked);
          tracked.settled = datasource.getRows(tracked);
        },
      });
      const host = document.createElement("div");
      document.body.appendChild(host);
      let api;
      try {
        act(() => {
          api = createGrid(host, {
            theme: "legacy",
            domLayout: "autoHeight",
            columnDefs: [{ field: "user_id" }],
            rowModelType: "serverSide",
            cacheBlockSize: 25,
            maxConcurrentDatasourceRequests: 1,
            serverSideInitialRowCount: 5,
            suppressServerSideFullWidthLoadingRow: true,
            serverSideDatasource: trackDatasource(gridState.props.serverSideDatasource),
          });
          gridState.api = api;
        });
        await waitFor(() => expect(getMock).toHaveBeenCalledTimes(1));
        const oldSignal = getMock.mock.calls[0][1].signal;
        act(() => {
          storeState.setFilters(mixedFilter(["7", 7], ["string", "number"]));
        });
        act(() => {
          // AG Grid queues the replacement cache itself. Do not call getRows:
          // its real loader must regain the sole slot via an old callback.
          api.setGridOption(
            "serverSideDatasource",
            trackDatasource(gridState.props.serverSideDatasource),
          );
        });
        await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2));
        expect(oldSignal.aborted).toBe(true);
        expect(reads[0].fail).toHaveBeenCalledTimes(1);
        expect(reads[0].success).not.toHaveBeenCalled();
        expect(JSON.parse(getMock.mock.calls[1][1].params.filters)).toEqual(
          mixedFilter(["7", 7], ["string", "number"]),
        );

        await act(async () => {
          finishOld();
          await reads[0].settled;
        });
        expect(props.setIsLoading).toHaveBeenLastCalledWith(true);
        expect(props.setIsLoading).not.toHaveBeenCalledWith(false);
        expect(props.setHasData).not.toHaveBeenCalled();
        expect(props.setSearchState).not.toHaveBeenCalled();
        expect(storeState.clearSelection).not.toHaveBeenCalled();
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();
        expect(api.getDisplayedRowAtIndex(0)?.data).toBeUndefined();
        expect(host.querySelector('[aria-label="Row failed to load"]')).toBeNull();
        expect(reads[1].success).not.toHaveBeenCalled();
        expect(reads[1].fail).not.toHaveBeenCalled();

        await act(async () => {
          finishCurrent();
          await reads[1].settled;
        });
        expect(api.getDisplayedRowAtIndex(0)?.data).toEqual(row(99));
        expect(api.getDisplayedRowCount()).toBe(1);
        expect(reads[1].success).toHaveBeenCalledTimes(1);
        expect(reads[1].fail).not.toHaveBeenCalled();
        expect(reads[0].fail).toHaveBeenCalledTimes(1);
        expect(reads[0].success).not.toHaveBeenCalled();
        expect(props.setIsLoading).toHaveBeenLastCalledWith(false);
      } finally {
        act(() => api?.destroy());
        await act(async () => {
          finishOld?.();
          finishCurrent?.();
          await Promise.all(reads.map((read) => read.settled));
        });
        host.remove();
      }
    },
  );

  it("fails a degraded HTTP 200 instead of accepting a false empty Users page", async () => {
    getMock.mockResolvedValueOnce(
      usersResponse({
        queryComplete: false,
        queryStatus: "degraded",
      }),
    );
    const props = renderGrid();
    const params = makeGridParams();

    await readPage(params);

    expect(params.fail).toHaveBeenCalledTimes(1);
    expect(params.success).not.toHaveBeenCalled();
    // The Users grid owns a custom no-rows overlay which renders readError as
    // an alert, so showing it here exposes the failure rather than a false
    // empty state.
    expect(params.api.showNoRowsOverlay).toHaveBeenCalledOnce();
    expect(props.setHasData).not.toHaveBeenCalledWith(false);
    expect(storeState.clearSelection).not.toHaveBeenCalled();
    expect(props.setSearchState).toHaveBeenCalledWith("error");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "We couldn't load this data. Please retry in a moment.",
    );
  });

  it.each(["success", "failure"])(
    "completes a stale page %s without publishing obsolete state",
    async (outcome) => {
      let finish;
      // Exercise the generation guard independently of transport cancellation.
      const loadPage = vi.spyOn(listCursorPagination, "loadExactListPage")
        .mockImplementationOnce(() => new Promise((resolve, reject) => {
          finish = () => outcome === "success"
            ? resolve({ response: usersResponse(), rows: [], isLastPage: true })
            : reject(new Error("obsolete page failure"));
        }));
      try {
        const props = renderGrid();
        const params = makeGridParams();
        let read;
        act(() => { read = gridState.props.serverSideDatasource.getRows(params); });
        act(() => { storeState.setFilters([...validated]); });
        await act(async () => { finish(); await read; });

        expect(params.fail).toHaveBeenCalledTimes(1);
        expect(params.success).not.toHaveBeenCalled();
        expect(params.api.setGridOption).not.toHaveBeenCalled();
        expect(params.api.showNoRowsOverlay).not.toHaveBeenCalled();
        expect(props.setHasData).not.toHaveBeenCalled();
        expect(props.setSearchState).not.toHaveBeenCalled();
        expect(props.setIsLoading).not.toHaveBeenCalledWith(false);
        expect(storeState.clearSelection).not.toHaveBeenCalled();
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      } finally {
        loadPage.mockRestore();
      }
    },
  );

  it.each(["current", "superseded", "destroyed"])(
    "completes a pending continuation exactly once when its grid is %s",
    async (state) => {
      const loadPage = vi.spyOn(listCursorPagination, "loadExactListPage")
        .mockResolvedValueOnce({ pending: true });
      const originalResume = listCursorPagination.resumePendingListPage;
      let queuedResume;
      const resumePage = vi.spyOn(listCursorPagination, "resumePendingListPage")
        .mockImplementationOnce((options) => originalResume({
          ...options,
          schedule: (resume) => { queuedResume = resume; },
        }));
      try {
        const props = renderGrid();
        const params = makeGridParams();
        await readPage(params);
        expect(queuedResume).toBeTypeOf("function");
        expect(params.fail).not.toHaveBeenCalled();
        expect(params.success).not.toHaveBeenCalled();
        if (state === "superseded") {
          act(() => { storeState.setFilters([...validated]); });
        } else if (state === "destroyed") {
          params.api.isDestroyed = () => true;
        }
        act(() => { queuedResume(); });

        expect(params.fail).toHaveBeenCalledTimes(1);
        expect(params.success).not.toHaveBeenCalled();
        expect(params.api.retryServerSideLoads).toHaveBeenCalledTimes(
          state === "current" ? 1 : 0,
        );
        expect(params.api.refreshServerSide).not.toHaveBeenCalled();
        expect(params.api.showNoRowsOverlay).not.toHaveBeenCalled();
        expect(props.setHasData).not.toHaveBeenCalled();
        expect(props.setSearchState).not.toHaveBeenCalled();
        expect(props.setIsLoading).not.toHaveBeenCalledWith(false);
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      } finally {
        loadPage.mockRestore();
        resumePage.mockRestore();
      }
    },
  );

  it.each(["success", "failure"])(
    "safely completes real AG Grid callbacks after destruction and late %s",
    async (outcome) => {
      const { createGrid, ModuleRegistry } = await import("ag-grid-community");
      const { AllEnterpriseModule } = await import("ag-grid-enterprise");
      ModuleRegistry.registerModules([AllEnterpriseModule]);
      let finish;
      getMock.mockImplementationOnce(() => new Promise((resolve, reject) => {
        finish = () => outcome === "success"
          ? resolve(usersResponse({ rows: [row(1)] }))
          : reject(new Error("destroyed request failure"));
      }));
      const props = renderGrid();
      const datasource = gridState.props.serverSideDatasource;
      const host = document.createElement("div");
      document.body.appendChild(host);
      let api;
      let params;
      let read;
      try {
        act(() => {
          api = createGrid(host, {
            theme: "legacy",
            domLayout: "autoHeight",
            columnDefs: [{ field: "user_id" }],
            rowModelType: "serverSide",
            cacheBlockSize: 25,
            maxConcurrentDatasourceRequests: 1,
            serverSideDatasource: {
              getRows(request) {
                params = {
                  ...request,
                  success: vi.fn(request.success),
                  fail: vi.fn(request.fail),
                };
                read = datasource.getRows(params);
              },
            },
          });
        });
        await waitFor(() => expect(finish).toBeTypeOf("function"));
        act(() => { api.destroy(); });
        await act(async () => { finish(); await read; });
        expect(params.fail).toHaveBeenCalledTimes(1);
        expect(params.success).not.toHaveBeenCalled();
        expect(props.setHasData).not.toHaveBeenCalled();
        expect(props.setSearchState).not.toHaveBeenCalled();
        // Drain the loader check scheduled by the real late fail callback.
        await act(async () => new Promise((resolve) => setTimeout(resolve, 0)));
      } finally {
        if (api && !api.isDestroyed()) act(() => { api.destroy(); });
        await act(async () => { finish?.(); await read; });
        host.remove();
      }
    },
  );

  it.each(["success", "failure"])(
    "keeps replacement-filter loading active after stale request %s",
    async (outcome) => {
      let finishStale;
      let finishCurrent;
      getMock
        .mockImplementationOnce(
          () =>
            new Promise((resolve, reject) => {
              finishStale = () =>
                outcome === "success"
                  ? resolve(usersResponse({ rows: [row(1)] }))
                  : reject(new Error("obsolete request failure"));
            }),
        )
        .mockImplementationOnce(
          () =>
            new Promise((resolve) => {
              finishCurrent = () => resolve(usersResponse({ rows: [row(99)] }));
            }),
        );
      const props = {
        setHasData: vi.fn(),
        setIsLoading: vi.fn(),
        setSearchState: vi.fn(),
        cellHeight: "Short",
      };
      const view = render(<UsersGrid {...props} />);
      const staleParams = makeGridParams();
      const staleRead =
        gridState.props.serverSideDatasource.getRows(staleParams);
      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(1));
      const staleSignal = getMock.mock.calls[0][1].signal;

      await act(async () => {
        storeState.setFilters([
          ...validated,
          {
            column_id: "company_id",
            property_id: "custom_attribute:company_id",
            filter_config: {
              filter_type: "text",
              filter_op: "in",
              filter_value: ["001", "002"],
              col_type: "SPAN_ATTRIBUTE",
              attribute_value_types: ["string", "string"],
            },
          },
        ]);
      });
      view.rerender(<UsersGrid {...props} />);
      // Cancellation can settle before AG Grid starts the replacement read.
      // The obsolete generation must not clear loading during that handoff.
      expect(props.setIsLoading).toHaveBeenLastCalledWith(true);
      const currentParams = makeGridParams();
      const currentRead =
        gridState.props.serverSideDatasource.getRows(currentParams);
      await act(async () => {
        finishStale();
        await staleRead;
      });
      const loadingWhileCurrentPending = props.setIsLoading.mock.lastCall[0];
      await act(async () => {
        finishCurrent();
        await currentRead;
      });

      expect(staleSignal.aborted).toBe(true);
      expect(loadingWhileCurrentPending).toBe(true);
      expect(props.setIsLoading).toHaveBeenLastCalledWith(false);
      expect(JSON.parse(getMock.mock.calls[1][1].params.filters)).toEqual(
        storeState.filters,
      );
      expect(staleParams.success).not.toHaveBeenCalled();
      expect(staleParams.fail).toHaveBeenCalledTimes(1);
      expect(props.setSearchState).not.toHaveBeenCalledWith("error");
      expect(currentParams.success).toHaveBeenCalledWith({
        rowData: [row(99)],
        rowCount: 1,
      });
    },
  );

  it("settles cancelled user reads without releasing the replacement loading owner", async () => {
    let resolveOld;
    let resolveCurrent;
    getMock
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveOld = resolve;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveCurrent = resolve;
          }),
      );
    const props = renderGrid();
    const oldParams = makeGridParams();
    const settled = vi.fn();
    let oldRead;
    act(() => {
      oldRead = gridState.props.serverSideDatasource
        .getRows(oldParams)
        .then(settled);
    });
    await waitFor(() => expect(resolveOld).toBeTypeOf("function"));
    const oldSignal = getMock.mock.calls[0][1].signal;
    const currentParams = makeGridParams({ endRow: 50 });
    let currentRead;
    act(() => {
      currentRead = gridState.props.serverSideDatasource.getRows(currentParams);
    });
    await waitFor(() => expect(resolveCurrent).toBeTypeOf("function"));
    try {
      await waitFor(() => expect(settled).toHaveBeenCalledOnce());
      expect(oldSignal.aborted).toBe(true);
      expect(props.setIsLoading).toHaveBeenLastCalledWith(true);
      expect(oldParams.success).not.toHaveBeenCalled();
      expect(oldParams.fail).toHaveBeenCalledTimes(1);
      expect(currentParams.success).not.toHaveBeenCalled();
      expect(props.setHasData).not.toHaveBeenCalledWith(false);
      expect(props.setSearchState).not.toHaveBeenCalledWith("error");
      expect(currentParams.api.showNoRowsOverlay).not.toHaveBeenCalled();
      await act(async () => {
        resolveCurrent(usersResponse({ rows: [row(99)] }));
        await currentRead;
      });
      expect(props.setIsLoading).toHaveBeenLastCalledWith(false);
      expect(currentParams.success).toHaveBeenCalledWith({
        rowData: [row(99)],
        rowCount: 1,
      });
    } finally {
      await act(async () => {
        resolveOld(usersResponse({ rows: [row(1)] }));
        resolveCurrent(usersResponse({ rows: [row(99)] }));
        await Promise.all([oldRead, currentRead]);
      });
    }
    expect(oldParams.success).not.toHaveBeenCalled();
    expect(oldParams.fail).toHaveBeenCalledTimes(1);
  });

  it("invalidates an in-flight page when a changed query starts a new generation", async () => {
    let resolveStale;
    const staleResponse = new Promise((resolve) => {
      resolveStale = resolve;
    });
    getMock
      .mockReturnValueOnce(staleResponse)
      .mockResolvedValueOnce(usersResponse({ rows: [row(99)] }));
    renderGrid();

    const staleParams = makeGridParams();
    const staleRead = gridState.props.serverSideDatasource.getRows(staleParams);
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(1));

    // A different page size changes the request identity even though every
    // client-side sort is intentionally cleared by the bounded contract.
    const currentParams = makeGridParams({ endRow: 50 });
    await readPage(currentParams);
    resolveStale(usersResponse({ rows: [row(1)] }));
    await act(async () => staleRead);

    expect(currentParams.success).toHaveBeenCalledTimes(1);
    expect(staleParams.fail).toHaveBeenCalledTimes(1);
    expect(staleParams.success).not.toHaveBeenCalled();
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

    const params = makeGridParams();
    let destroyed = false;
    params.api.isDestroyed = () => destroyed;
    const read = gridState.props.serverSideDatasource.getRows(params);
    await waitFor(() => expect(resolveResponse).toBeTypeOf("function"));

    destroyed = true;
    resolveResponse(usersResponse({ rows: [row(1)] }));
    await act(async () => read);

    expect(params.success).not.toHaveBeenCalled();
    expect(params.fail).toHaveBeenCalledTimes(1);
    expect(params.api.showNoRowsOverlay).not.toHaveBeenCalled();
  });

  it("does not let a destroyed-grid callback release another read's loading", async () => {
    let finishCurrent;
    getMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishCurrent = resolve;
        }),
    );
    const props = renderGrid();
    const currentParams = makeGridParams();
    const currentRead =
      gridState.props.serverSideDatasource.getRows(currentParams);
    await waitFor(() => expect(finishCurrent).toBeTypeOf("function"));
    const destroyedParams = makeGridParams();
    destroyedParams.api.isDestroyed = () => true;
    await readPage(destroyedParams);
    const loadingWhileCurrentPending = props.setIsLoading.mock.lastCall[0];
    await act(async () => {
      finishCurrent(usersResponse({ rows: [row(99)] }));
      await currentRead;
    });

    expect(loadingWhileCurrentPending).toBe(true);
    expect(getMock).toHaveBeenCalledTimes(1);
    expect(destroyedParams.success).not.toHaveBeenCalled();
    expect(destroyedParams.fail).toHaveBeenCalledTimes(1);
    expect(currentParams.success).toHaveBeenCalledOnce();
    expect(props.setIsLoading).toHaveBeenLastCalledWith(false);
  });

  it("ignores passive observe-list-refresh events when polling is off", async () => {
    renderGrid();
    await readPage(makeGridParams());
    expect(getMock).toHaveBeenCalledTimes(1);

    act(() => {
      window.dispatchEvent(
        new CustomEvent(OBSERVE_LIST_REFRESH_EVENT, {
          detail: { observeId: "project-1", passive: true, reason: "interval" },
        }),
      );
    });
    expect(gridState.api.refreshServerSide).not.toHaveBeenCalled();
  });

  it("column reorder keeps the datasource and cursor page", async () => {
    const initialCols = [
      { id: "last_active", isVisible: true, groupBy: null },
      { id: "total_cost", isVisible: true, groupBy: null },
      { id: "num_sessions", isVisible: true, groupBy: null },
      { id: "avg_trace_latency", isVisible: true, groupBy: null },
      { id: "eval_score", isVisible: true, groupBy: null },
    ];
    storeState.columns = initialCols;
    const page1Rows = Array.from({ length: 25 }, (_, i) => row(i));
    const page2Rows = Array.from({ length: 25 }, (_, i) => row(25 + i));
    getMock
      .mockResolvedValueOnce(
        usersResponse({
          rows: page1Rows,
          totalCount: 75,
          countIsLowerBound: true,
          hasMore: true,
          nextCursor: "cursor-page-2",
        }),
      )
      .mockResolvedValueOnce(
        usersResponse({
          rows: page2Rows,
          totalCount: 75,
          countIsLowerBound: true,
          hasMore: true,
          nextCursor: "cursor-page-3",
        }),
      )
      .mockResolvedValueOnce(usersResponse({ rows: [row(50)] }));

    const props = {
      hasActiveFilter: false,
      setHasData: vi.fn(),
      setIsLoading: vi.fn(),
      setSearchState: vi.fn(),
      cellHeight: "Short",
    };
    render(<UsersGrid {...props} />);
    await readPage(makeGridParams({ startRow: 0, endRow: 25 }));
    await readPage(makeGridParams({ startRow: 25, endRow: 50 }));

    const datasourceBefore = gridState.props.serverSideDatasource;
    expect(getMock).toHaveBeenCalledTimes(2);

    // Reorder the exact same visible columns (total_cost first).
    act(() => {
      storeState.columns = [
        initialCols[1],
        initialCols[0],
        initialCols[2],
        initialCols[3],
        initialCols[4],
      ];
      storeListeners.forEach((listener) => listener());
    });

    expect(gridState.props.serverSideDatasource).toBe(datasourceBefore);
    expect(getMock).toHaveBeenCalledTimes(2);

    // Next page still uses the stored cursor and does not reset to page 0.
    await readPage(makeGridParams({ startRow: 50, endRow: 75 }));
    expect(getMock).toHaveBeenCalledTimes(3);
    const [, config] = getMock.mock.calls[2];
    expect(config.params.cursor).toBe("cursor-page-3");
    expect(config.params).not.toHaveProperty("current_page_index");
  });

  it("hiding a column rebuilds the datasource and refetches without that column", async () => {
    const initialCols = [
      { id: "last_active", isVisible: true, groupBy: null },
      { id: "total_cost", isVisible: true, groupBy: null },
      { id: "num_sessions", isVisible: true, groupBy: null },
    ];
    storeState.columns = initialCols;
    getMock.mockResolvedValue(usersResponse());

    const props = {
      hasActiveFilter: false,
      setHasData: vi.fn(),
      setIsLoading: vi.fn(),
      setSearchState: vi.fn(),
      cellHeight: "Short",
    };
    render(<UsersGrid {...props} />);
    await readPage(makeGridParams());
    const datasourceBefore = gridState.props.serverSideDatasource;

    act(() => {
      storeState.columns = [
        initialCols[0],
        { ...initialCols[1], isVisible: false },
        initialCols[2],
      ];
      storeListeners.forEach((listener) => listener());
    });

    expect(gridState.props.serverSideDatasource).not.toBe(datasourceBefore);
    await readPage(makeGridParams());
    const [, config] = getMock.mock.calls.at(-1);
    expect(config.params.requested_columns).toBe(
      JSON.stringify(["last_active", "num_sessions"]),
    );
  });
});
