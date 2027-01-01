import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "@testing-library/react";
import { render } from "src/utils/test-utils";

// While an alert is open its issues grid polls the first page every 10s. A
// newly fired alert has to reach the grid as an added row (an update only
// touches rows the grid already holds), each poll is one request however far
// the user scrolled, and a hidden tab does not poll.

const mocks = vi.hoisted(() => {
  // What the server-side row model does with these calls, for a grid whose
  // loaded rows run from the first one down.
  const grid = { rows: [], count: 0, columnState: [] };
  const api = {
    getCacheBlockState: () =>
      Object.fromEntries(
        grid.rows.filter((_, i) => i % 10 === 0).map((_, i) => [i, {}]),
      ),
    getColumnState: () => grid.columnState,
    getDisplayedRowCount: () => grid.count,
    getRowNode: (id) => grid.rows.find((row) => row.id === id),
    applyServerSideTransaction: vi.fn(({ add = [], addIndex, update = [] }) => {
      grid.rows = grid.rows.map(
        (row) => update.find(({ id }) => id === row.id) ?? row,
      );
      grid.rows.splice(addIndex ?? grid.count, 0, ...add);
      grid.count += add.length;
    }),
    refreshServerSide: vi.fn(() => {
      grid.rows = [];
    }),
    setRowCount: vi.fn((count) => {
      grid.count = count;
    }),
    deselectAll: vi.fn(),
  };
  return {
    api,
    grid,
    gridRef: { current: { api } },
    gridProps: null,
    alertStore: null,
    filters: {
      activeFilters: [],
      hasValidFilters: false,
      setActiveFilters: () => {},
    },
    sheetView: null,
  };
});

vi.mock("src/components/ag-grid/AgGridReact", () => ({
  AgGridReact: (props) => {
    mocks.gridProps = props;
    return null;
  },
}));
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    project: { getAlertDetails: (id) => `/monitors/${id}/details/` },
  },
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/filter", () => ({ ObjectFilterPanel: () => null }));
vi.mock("src/components/ColumnDropdown/ColumnDropdown", () => ({
  default: () => null,
}));
vi.mock("../store/useAlertStore", () => ({
  useAlertStore: () => mocks.alertStore,
}));
vi.mock("../store/useAlertSheetFilterStore", () => ({
  useAlertSheetFilterShallow: () => mocks.filters,
}));
vi.mock("../store/useAlertSheetView", () => ({
  useAlertSheetView: () => mocks.sheetView,
}));

import axios from "src/utils/axios";
import Issues from "../components/AlertsSheetView/Issues";

const noop = () => {};
const { api, grid } = mocks;

// Rows log-<count> down to log-1, newest first like the details endpoint.
const makeLogs = (count) =>
  Array.from({ length: count }, (_, i) => ({
    id: `log-${count - i}`,
    resolved: false,
  }));

let server;
let visibilityState;
let visibilitySpy;

const respond = ({ page_number, page_size }) => {
  const start = page_number * page_size;
  return {
    data: {
      result: {
        logs: {
          results: server.slice(start, start + page_size),
          metadata: { total_rows: server.length },
        },
      },
    },
  };
};

const openPanel = (logs) => {
  server = logs;
  grid.rows = [...logs];
  grid.count = logs.length;
  return render(<Issues />);
};

const wait = (ms) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });

const setVisibility = (state) =>
  act(async () => {
    visibilityState = state;
    document.dispatchEvent(new Event("visibilitychange"));
  });

const createDeferred = () => {
  let resolve;
  const promise = new Promise((res) => {
    resolve = res;
  });
  return { promise, resolve };
};

beforeEach(() => {
  vi.clearAllMocks();
  visibilityState = "visible";
  visibilitySpy = vi
    .spyOn(document, "visibilityState", "get")
    .mockImplementation(() => visibilityState);
  grid.columnState = [];
  mocks.alertStore = { openSheetView: "alert-1", handleProjectChange: noop };
  mocks.sheetView = {
    columnDefs: [],
    columns: [],
    gridRef: mocks.gridRef,
    selectedRows: [],
    selectedAll: false,
    excludingIds: [],
    totalRows: 0,
    searchQuery: "",
    onSearchQueryChange: noop,
    setColumns: noop,
    setColumnDefs: noop,
    setSelectedAll: noop,
    setExcludingIds: noop,
    handleClearSelection: noop,
    setSelectedRows: noop,
    setTotalRows: vi.fn(),
    setAlertRuleDetails: noop,
    setGridRef: noop,
    canManageAlerts: true,
  };
  axios.get.mockReset();
  axios.get.mockImplementation(async (_url, { params }) => respond(params));
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  // Restore only local spies: restoreAllMocks also wipes the global
  // window.matchMedia mock from setupTests.js needed by MUI useMediaQuery.
  visibilitySpy?.mockRestore();
  visibilitySpy = null;
});

describe("Alert Issues grid poll", () => {
  it("adds a newly fired alert at the top of the grid", async () => {
    const logs = makeLogs(3);
    openPanel(logs);
    const fired = { id: "log-4", resolved: false };
    server = [fired, ...logs];

    await wait(10000);

    expect(api.applyServerSideTransaction).toHaveBeenCalledTimes(1);
    expect(api.applyServerSideTransaction).toHaveBeenCalledWith({
      update: logs,
      add: [fired],
      addIndex: 0,
    });
    expect(grid.rows).toEqual(server);
    expect(mocks.sheetView.setTotalRows).toHaveBeenCalledWith(4);
    expect(api.refreshServerSide).not.toHaveBeenCalled();
  });

  it("adds the first alert to an empty grid", async () => {
    openPanel([]);
    server = makeLogs(1);

    await wait(10000);

    expect(grid.rows).toEqual(server);
    expect(api.refreshServerSide).not.toHaveBeenCalled();
  });

  it("updates an alert that someone else resolved in place", async () => {
    const logs = makeLogs(3);
    openPanel(logs);
    server = logs.map((log) =>
      log.id === "log-2" ? { ...log, resolved: true } : log,
    );

    await wait(10000);

    expect(api.applyServerSideTransaction).toHaveBeenCalledTimes(1);
    expect(api.applyServerSideTransaction).toHaveBeenCalledWith({
      update: server,
    });
    expect(grid.rows).toEqual(server);
    expect(mocks.sheetView.setTotalRows).not.toHaveBeenCalled();
  });

  it("adds a new alert where the user's sort puts it", async () => {
    grid.columnState = [{ colId: "message", sort: "asc" }];
    const logs = makeLogs(3);
    openPanel(logs);
    const fired = { id: "log-4", resolved: false };
    server = [logs[0], fired, logs[1], logs[2]];

    await wait(10000);

    expect(axios.get.mock.calls[0][1].params).toMatchObject({
      sort_by: "message",
      sort_direction: "asc",
    });
    expect(api.applyServerSideTransaction).toHaveBeenCalledWith(
      expect.objectContaining({ add: [fired], addIndex: 1 }),
    );
    expect(grid.rows).toEqual(server);
  });

  it("sends one request per poll when four blocks are loaded", async () => {
    openPanel(makeLogs(40));
    expect(Object.keys(api.getCacheBlockState())).toHaveLength(4);

    await wait(10000);
    expect(axios.get).toHaveBeenCalledTimes(1);

    await wait(20000);
    expect(axios.get).toHaveBeenCalledTimes(3);
    axios.get.mock.calls.forEach(([, { params }]) => {
      expect(params).toMatchObject({ page_number: 0, page_size: 10 });
    });
  });

  it("reloads once when more alerts fired than the first page holds", async () => {
    openPanel(makeLogs(40));
    server = makeLogs(52);

    await wait(10000);

    expect(api.refreshServerSide).toHaveBeenCalledTimes(1);
    expect(api.refreshServerSide).toHaveBeenCalledWith({ purge: true });
    expect(api.setRowCount).toHaveBeenCalledWith(52, true);
    expect(mocks.sheetView.setTotalRows).toHaveBeenCalledWith(52);

    // Scrolled down, the grid does not load the first block again. That must
    // not look like ten more new alerts to the next polls.
    await wait(20000);
    expect(api.refreshServerSide).toHaveBeenCalledTimes(1);
    expect(api.applyServerSideTransaction).not.toHaveBeenCalled();
  });

  it("does not poll in a hidden tab and refreshes once when shown", async () => {
    openPanel(makeLogs(3));
    await setVisibility("hidden");

    await wait(30000);
    expect(axios.get).not.toHaveBeenCalled();

    await setVisibility("visible");
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it("waits for a slow poll instead of sending another", async () => {
    const slow = createDeferred();
    axios.get.mockReturnValueOnce(slow.promise);
    openPanel(makeLogs(3));

    await wait(20000);
    expect(axios.get).toHaveBeenCalledTimes(1);

    await act(async () => {
      slow.resolve(respond({ page_number: 0, page_size: 10 }));
    });
    await wait(10000);
    expect(axios.get).toHaveBeenCalledTimes(2);
  });

  it("drops a slow poll once another alert is opened", async () => {
    const slow = createDeferred();
    axios.get.mockReturnValueOnce(slow.promise);
    const { rerender } = openPanel(makeLogs(3));
    await wait(10000);
    const { signal } = axios.get.mock.calls[0][1];
    expect(signal.aborted).toBe(false);

    mocks.alertStore = { ...mocks.alertStore, openSheetView: "alert-2" };
    rerender(<Issues />);
    expect(signal.aborted).toBe(true);

    server = makeLogs(4);
    await act(async () => {
      slow.resolve(respond({ page_number: 0, page_size: 10 }));
    });
    expect(api.applyServerSideTransaction).not.toHaveBeenCalled();
  });

  it("gives way to a block the grid is loading", async () => {
    const slowPoll = createDeferred();
    const slowBlock = createDeferred();
    axios.get
      .mockReturnValueOnce(slowPoll.promise)
      .mockReturnValueOnce(slowBlock.promise);
    openPanel(makeLogs(12));
    await wait(10000);
    const { signal } = axios.get.mock.calls[0][1];

    const success = vi.fn();
    const load = mocks.gridProps.serverSideDatasource.getRows({
      request: { startRow: 10, endRow: 20, sortModel: [] },
      success,
      fail: vi.fn(),
      api: { forEachNode: noop },
    });
    expect(signal.aborted).toBe(true);

    await wait(10000);
    expect(axios.get).toHaveBeenCalledTimes(2);

    await act(async () => {
      slowBlock.resolve(respond({ page_number: 1, page_size: 10 }));
      await load;
    });
    expect(success).toHaveBeenCalledTimes(1);

    await wait(10000);
    expect(axios.get).toHaveBeenCalledTimes(3);
  });

  it("stops the interval and the visibility listener on unmount", async () => {
    const added = vi.spyOn(document, "addEventListener");
    const removed = vi.spyOn(document, "removeEventListener");
    try {
      const handlers = (spy) =>
        spy.mock.calls
          .filter(([type]) => type === "visibilitychange")
          .map(([, handler]) => handler);
      const { unmount } = openPanel(makeLogs(3));

      unmount();
      expect(handlers(removed)).toHaveLength(1);
      expect(handlers(added)).toContain(handlers(removed)[0]);

      await wait(30000);
      await setVisibility("visible");
      expect(axios.get).not.toHaveBeenCalled();
    } finally {
      added.mockRestore();
      removed.mockRestore();
    }
  });
});
