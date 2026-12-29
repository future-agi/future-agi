import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, waitFor } from "src/utils/test-utils";

const storedValues = new Map();
vi.stubGlobal("localStorage", {
  clear: () => storedValues.clear(),
  getItem: (key) => storedValues.get(key) ?? null,
  removeItem: (key) => storedValues.delete(key),
  setItem: (key, value) => storedValues.set(key, String(value)),
});

const { getMock, gridState } = vi.hoisted(() => ({
  getMock: vi.fn(),
  gridState: { props: null, api: null },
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
      return <div data-testid="users-ag-grid" />;
    },
  );
  return { AgGridReact };
});
vi.mock("src/styles/clean-data-table.css", () => ({}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (value) => value }));
vi.mock("src/utils/axios", () => ({
  readQuery: (...args) => getMock(...args),
  default: { get: (...args) => getMock(...args) },
  endpoints: {
    project: {
      getUsersList: () => "/tracer/users/",
    },
  },
}));
vi.mock("react-router", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useParams: () => ({ observeId: "proj-1" }),
    useNavigate: () => vi.fn(),
    useSearchParams: () => [new URLSearchParams()],
  };
});

import UsersGrid from "../UsersGrid";
import useUsersStore from "../Store/usersStore";
import { getUsersColumnConfig, UsersFilterDefinition } from "../common";

const emptyResponse = () => ({
  data: {
    result: {
      table: [],
      total_count: 0,
      count_is_lower_bound: false,
      total_count_is_lower_bound: false,
      has_more: false,
      next_cursor: null,
      query_complete: true,
      query_status: "complete",
    },
  },
});

const makeGridParams = () => {
  let context = {};
  return {
    request: { startRow: 0, endRow: 25, sortModel: [] },
    api: {
      hideOverlay: vi.fn(),
      showNoRowsOverlay: vi.fn(),
      applyColumnState: vi.fn(),
      deselectAll: vi.fn(),
      getGridOption: vi.fn(() => context),
      setGridOption: vi.fn((key, value) => {
        if (key === "context") context = value;
      }),
      refreshServerSide: vi.fn(),
      retryServerSideLoads: vi.fn(),
      isDestroyed: () => false,
    },
    success: vi.fn(),
    fail: vi.fn(),
  };
};

describe("Users active-day and error-trace columns (TH-16809)", () => {
  beforeEach(() => {
    getMock.mockReset();
    getMock.mockResolvedValue(emptyResponse());
    gridState.props = null;
    gridState.api = null;
    storedValues.clear();
    useUsersStore.getState().resetStore();
    useUsersStore.getState().setColumns([]);
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("exposes num_active_days and num_traces_with_errors in column config and filters", () => {
    for (const includeProject of [false, true]) {
      const columns = getUsersColumnConfig({ includeProject });
      const activeDays = columns.find(
        (column) => column.field === "num_active_days",
      );
      const errorTraces = columns.find(
        (column) => column.field === "num_traces_with_errors",
      );
      expect(activeDays).toMatchObject({
        headerName: "Active Days",
        field: "num_active_days",
        hide: true,
      });
      expect(errorTraces).toMatchObject({
        headerName: "Traces with Errors",
        field: "num_traces_with_errors",
        hide: true,
      });
    }

    const filterIds = UsersFilterDefinition().map(
      (filter) => filter.propertyId,
    );
    expect(filterIds).toContain("num_active_days");
    expect(filterIds).toContain("num_traces_with_errors");
  });

  it("requests num_active_days and num_traces_with_errors once unhidden while keeping default reads bounded", async () => {
    render(
      <UsersGrid
        hasActiveFilter={false}
        setHasData={vi.fn()}
        setIsLoading={vi.fn()}
        setSearchState={vi.fn()}
        cellHeight="Short"
      />,
    );

    await waitFor(() =>
      expect(useUsersStore.getState().columns.length).toBeGreaterThan(0),
    );

    // Default visible columns keep span metrics off the initial request.
    const initialParams = makeGridParams();
    gridState.api = initialParams.api;
    await act(async () => {
      await gridState.props.serverSideDatasource.getRows(initialParams);
    });
    const initialRequested = JSON.parse(
      getMock.mock.calls.at(-1)[1].params.requested_columns,
    );
    expect(initialRequested).not.toContain("num_active_days");
    expect(initialRequested).not.toContain("num_traces_with_errors");
    expect(initialRequested).not.toContain("avg_trace_latency");

    // Showing all columns (Display -> View columns -> Select all) requests them.
    act(() => {
      const allVisible = Object.fromEntries(
        useUsersStore.getState().columns.map((column) => [column.id, true]),
      );
      useUsersStore.getState().updateColumnVisibility(allVisible);
    });

    const allParams = makeGridParams();
    gridState.api = allParams.api;
    await act(async () => {
      await gridState.props.serverSideDatasource.getRows(allParams);
    });
    const allRequested = JSON.parse(
      getMock.mock.calls.at(-1)[1].params.requested_columns,
    );
    expect(allRequested).toContain("avg_trace_latency");
    expect(allRequested).toContain("num_active_days");
    expect(allRequested).toContain("num_traces_with_errors");
  });
});
