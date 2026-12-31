import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { mockGet, mockPost, mockEnqueueSnackbar } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
  mockEnqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => mockGet(...args),
      post: (...args) => mockPost(...args),
    },
  };
});

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

import { getDatasetQueryOptions } from "src/api/develop/develop-detail";
import { useDevelopSearchStore } from "../../states";
import {
  getCellWriteQueueStatus,
  resetCellWriteQueueForTests,
  retryFailedCellWrites,
} from "../cellWriteQueue";
import { onCellValueChangedWrapper } from "../common";
import { getDataSource } from "../DevelopDataV2";

const DS = "ds-search-fresh";

const flushMicrotasks = async (turns = 6) => {
  for (let i = 0; i < turns; i += 1) {
    await Promise.resolve();
  }
};

function createDatasetServer(initialRows) {
  const table = initialRows.map((row) => ({
    row_id: row.row_id,
    c1: { cell_value: row.c1 },
    tag: { cell_value: row.tag },
  }));
  const pendingPosts = [];
  const pendingGets = [];
  let holdGets = false;

  const queryRows = (searchKey, pageIndex = 0, pageSize = 30) => {
    const q = (searchKey || "").toLowerCase();
    const matched = q
      ? table.filter(
          (row) =>
            String(row.c1.cell_value).toLowerCase().includes(q) ||
            String(row.tag.cell_value).toLowerCase().includes(q),
        )
      : table;
    const start = pageIndex * pageSize;
    const pageRows = matched.slice(start, start + pageSize);
    return {
      data: {
        result: {
          table: JSON.parse(JSON.stringify(pageRows)),
          metadata: { total_rows: matched.length },
          column_config: [],
        },
      },
    };
  };

  mockGet.mockImplementation((_url, config) => {
    const rawSearch = config?.params?.search;
    const searchKey = rawSearch ? JSON.parse(rawSearch).key : "";
    const pageIndex = config?.params?.current_page_index ?? 0;
    const pageSize = config?.params?.page_size ?? 30;
    const snapshot = queryRows(searchKey, pageIndex, pageSize);
    if (!holdGets) return Promise.resolve(snapshot);
    return new Promise((resolve) => {
      pendingGets.push({
        searchKey,
        resolve: () => resolve(snapshot),
      });
    });
  });

  mockPost.mockImplementation((_url, payload) => {
    return new Promise((resolve, reject) => {
      pendingPosts.push({
        payload,
        resolve: () => {
          const row = table.find((r) => r.row_id === payload.row_id);
          if (row) row[payload.column_id].cell_value = payload.new_value;
          resolve({ data: { status: true } });
        },
        reject: (err) => reject(err),
      });
    });
  });

  return {
    table,
    pendingPosts,
    pendingGets,
    setHoldGets: (value) => {
      holdGets = value;
    },
    resolveNextPost: async () => {
      const next = pendingPosts.shift();
      if (!next) throw new Error("No pending POST to resolve");
      next.resolve();
      await flushMicrotasks();
    },
    rejectNextPost: async (error) => {
      const next = pendingPosts.shift();
      if (!next) throw new Error("No pending POST to reject");
      next.reject(error);
      await flushMicrotasks();
    },
    resolveAllPosts: async () => {
      while (pendingPosts.length > 0) {
        pendingPosts.shift().resolve();
        await flushMicrotasks();
      }
    },
    resolveNextGet: async () => {
      const next = pendingGets.shift();
      if (!next) throw new Error("No pending GET to resolve");
      next.resolve();
      await flushMicrotasks();
    },
  };
}

function createGridHarness(queryClient) {
  const listeners = new Map();
  let currentNodes = new Map();
  let editingCells = [];
  let refreshCount = 0;

  const source = getDataSource(
    queryClient,
    DS,
    vi.fn(),
    vi.fn(),
    vi.fn(),
    { current: null },
    true,
  );

  const api = {
    getRowNode: (id) => currentNodes.get(String(id)) ?? null,
    refreshCells: vi.fn(),
    setGridOption: vi.fn(),
    isDestroyed: () => false,
    getEditingCells: () => editingCells,
    addEventListener: (event, fn) => {
      if (!listeners.has(event)) listeners.set(event, new Set());
      listeners.get(event).add(fn);
    },
    removeEventListener: (event, fn) => {
      listeners.get(event)?.delete(fn);
    },
    refreshServerSide: vi.fn(() => {
      refreshCount += 1;
      void loadPage();
    }),
  };

  const loadPage = () =>
    new Promise((resolve) => {
      source.getRows({
        api,
        request: { startRow: 0, sortModel: [] },
        success: (page) => {
          const nextNodes = new Map();
          for (const row of page.rowData) {
            nextNodes.set(String(row.row_id), { id: row.row_id, data: row });
          }
          currentNodes = nextNodes;
          resolve(page.rowData);
        },
        fail: vi.fn(),
      });
    });

  const editCell = (rowId, newValue) => {
    const node = currentNodes.get(String(rowId));
    if (!node) throw new Error(`Missing row ${rowId}`);
    const oldValue = node.data.c1.cell_value;
    node.data.c1.cell_value = newValue;
    onCellValueChangedWrapper(queryClient, DS)({
      type: "cellValueChanged",
      source: "edit",
      api,
      column: { colId: "c1", colDef: { dataType: "text" } },
      data: node.data,
      oldValue,
      newValue,
    });
  };

  const shownValues = () =>
    Object.fromEntries(
      [...currentNodes.entries()].map(([id, node]) => [
        id,
        node.data.c1.cell_value,
      ]),
    );

  const emitEvent = (event) => {
    for (const fn of [...(listeners.get(event) ?? [])]) {
      fn();
    }
  };

  return {
    api,
    source,
    loadPage,
    editCell,
    shownValues,
    setEditingCells: (cells) => {
      editingCells = cells;
    },
    emitEvent,
    getRefreshCount: () => refreshCount,
  };
}

let client;
let activeSource;

beforeEach(() => {
  vi.clearAllMocks();
  resetCellWriteQueueForTests();
  useDevelopSearchStore.getState().setSearch("");
  client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  activeSource = null;
});

afterEach(() => {
  activeSource?.destroy();
  client.clear();
  resetCellWriteQueueForTests();
  useDevelopSearchStore.getState().setSearch("");
  vi.useRealTimers();
});

describe("dataset search stays fresh after paced cell edits", () => {
  it("shows new values immediately during search while paced edits are queued and keeps them after drain and re-search", async () => {
    const server = createDatasetServer([
      { row_id: "r1", c1: "old-1", tag: "group" },
      { row_id: "r2", c1: "old-2", tag: "group" },
      { row_id: "r3", c1: "old-3", tag: "group" },
      { row_id: "r4", c1: "old-4", tag: "group" },
      { row_id: "r5", c1: "old-5", tag: "group" },
    ]);
    const grid = createGridHarness(client);
    activeSource = grid.source;

    await grid.loadPage();

    // Five fast edits exceed maxConcurrent=2 so r3..r5 stay queued.
    grid.editCell("r1", "new-1");
    grid.editCell("r2", "new-2");
    grid.editCell("r3", "new-3");
    grid.editCell("r4", "new-4");
    grid.editCell("r5", "new-5");
    expect(getCellWriteQueueStatus(DS)).toMatchObject({
      pendingCount: 5,
      inFlightCount: 2,
      queuedCount: 3,
    });

    // Search while r1..r5 are still unsaved on the server.
    useDevelopSearchStore.getState().setSearch("group");
    await grid.loadPage();

    // Grid must immediately show the new values (never reverting to old-1..5).
    expect(grid.shownValues()).toEqual({
      r1: "new-1",
      r2: "new-2",
      r3: "new-3",
      r4: "new-4",
      r5: "new-5",
    });

    // Drain all queued cell edits -> datasource refreshes once with fresh rows.
    await server.resolveAllPosts();
    await flushMicrotasks();

    expect(getCellWriteQueueStatus(DS).pendingCount).toBe(0);
    expect(grid.api.refreshServerSide).toHaveBeenCalledTimes(1);
    expect(grid.api.refreshServerSide).toHaveBeenCalledWith({ purge: false });
    expect(grid.shownValues()).toEqual({
      r1: "new-1",
      r2: "new-2",
      r3: "new-3",
      r4: "new-4",
      r5: "new-5",
    });

    // Clearing and re-running the same search must still show the new values
    // (never stale cached pre-write server rows).
    useDevelopSearchStore.getState().setSearch("");
    await grid.loadPage();
    useDevelopSearchStore.getState().setSearch("group");
    await grid.loadPage();

    expect(grid.shownValues()).toEqual({
      r1: "new-1",
      r2: "new-2",
      r3: "new-3",
      r4: "new-4",
      r5: "new-5",
    });
  });

  it("refreshes search for the newly edited text once the queued edit saves", async () => {
    const server = createDatasetServer([
      { row_id: "r1", c1: "alpha", tag: "row-a" },
      { row_id: "r2", c1: "beta", tag: "row-b" },
    ]);
    const grid = createGridHarness(client);
    activeSource = grid.source;

    await grid.loadPage();
    grid.editCell("r1", "needle-value");

    // Search for the newly typed value before the POST finishes.
    useDevelopSearchStore.getState().setSearch("needle-value");
    const beforeSave = await grid.loadPage();
    expect(beforeSave).toHaveLength(0);

    // Once the POST commits, the grid automatically reloads the search and
    // shows the matching row without needing a page reload.
    await server.resolveNextPost();
    await flushMicrotasks();

    expect(grid.api.refreshServerSide).toHaveBeenCalledTimes(1);
    expect(grid.shownValues()).toEqual({ r1: "needle-value" });
  });

  it("re-reads immediately when a cell write commits while search GET is in flight", async () => {
    const server = createDatasetServer([
      { row_id: "r1", c1: "before", tag: "row-a" },
    ]);
    const grid = createGridHarness(client);
    activeSource = grid.source;

    await grid.loadPage();
    grid.editCell("r1", "midflight-target");

    // Hold the search GET snapshot taken BEFORE the POST commits.
    server.setHoldGets(true);
    useDevelopSearchStore.getState().setSearch("midflight-target");
    const searchLoad = grid.loadPage();
    await flushMicrotasks();
    expect(server.pendingGets).toHaveLength(1);

    // Commit the POST while GET #1 is still in flight, then allow GET #2.
    await server.resolveNextPost();
    server.setHoldGets(false);
    await server.resolveNextGet();

    const rows = await searchLoad;
    expect(rows).toHaveLength(1);
    expect(rows[0].c1.cell_value).toBe("midflight-target");
    expect(grid.shownValues()).toEqual({ r1: "midflight-target" });
  });

  it("invalidates previously cached search pages on cell save without eager background GETs", async () => {
    const server = createDatasetServer([
      { row_id: "r1", c1: "old-topic", tag: "topic" },
    ]);
    const grid = createGridHarness(client);
    activeSource = grid.source;

    // Mirror DevelopFilterBox keeping an enabled observer on unfiltered page 0.
    const observer = new QueryObserver(
      client,
      getDatasetQueryOptions(DS, 0, [], [], "", { enabled: true }),
    );
    const stopObserver = observer.subscribe(() => {});

    await grid.loadPage();

    // Populate and cache search="topic" with the old value.
    useDevelopSearchStore.getState().setSearch("topic");
    await grid.loadPage();
    expect(grid.shownValues()).toEqual({ r1: "old-topic" });

    // Clear search, edit r1, and finish saving.
    useDevelopSearchStore.getState().setSearch("");
    await grid.loadPage();
    const getsBeforeSave = mockGet.mock.calls.length;
    grid.editCell("r1", "updated-topic");
    await server.resolveNextPost();

    // Saving must not fire an eager background GET on the page-0 observer.
    expect(mockGet).toHaveBeenCalledTimes(getsBeforeSave);

    // Searching "topic" again must bypass the stale cached response and show
    // the new saved value.
    useDevelopSearchStore.getState().setSearch("topic");
    await grid.loadPage();
    expect(grid.shownValues()).toEqual({ r1: "updated-topic" });

    stopObserver();
  });

  it("keeps preserved 429-exhausted values visible across search and refreshes after Retry", async () => {
    vi.useFakeTimers();
    const server = createDatasetServer([
      { row_id: "r1", c1: "original", tag: "keep" },
    ]);
    const grid = createGridHarness(client);
    activeSource = grid.source;

    await grid.loadPage();
    grid.editCell("r1", "preserved-text");

    // Exhaust initial attempt + 5 retries on 429 so edit enters failedByKey.
    for (let i = 0; i < 6; i += 1) {
      await server.rejectNextPost({ statusCode: 429, retryAfterSeconds: 1 });
      if (i < 5) {
        await vi.advanceTimersByTimeAsync(1600);
        await flushMicrotasks();
      }
    }
    expect(getCellWriteQueueStatus(DS)).toMatchObject({
      pendingCount: 0,
      failedCount: 1,
    });

    // Searching while the edit is preserved in failedByKey must keep showing
    // the typed value instead of reverting to the server's old value.
    useDevelopSearchStore.getState().setSearch("keep");
    await grid.loadPage();
    expect(grid.shownValues()).toEqual({ r1: "preserved-text" });

    // Clicking Retry saves the edit and refreshes the grid cleanly.
    retryFailedCellWrites(DS);
    await flushMicrotasks();
    await server.resolveNextPost();
    await flushMicrotasks();

    expect(getCellWriteQueueStatus(DS)).toMatchObject({
      pendingCount: 0,
      failedCount: 0,
    });
    expect(grid.api.refreshServerSide).toHaveBeenCalledTimes(1);
    expect(grid.shownValues()).toEqual({ r1: "preserved-text" });
  });

  it("defers the drain refresh while a cell editor is open and runs it once editing ends", async () => {
    const server = createDatasetServer([
      { row_id: "r1", c1: "before-1", tag: "shared" },
      { row_id: "r2", c1: "before-2", tag: "shared" },
    ]);
    const grid = createGridHarness(client);
    activeSource = grid.source;

    await grid.loadPage();
    grid.editCell("r1", "after-1");

    useDevelopSearchStore.getState().setSearch("shared");
    await grid.loadPage();

    // User opens an editor on r2 before r1's POST finishes.
    grid.setEditingCells([{ rowIndex: 1, column: { colId: "c1" } }]);
    await server.resolveNextPost();

    // Drain refresh must not interrupt the open cell editor.
    expect(grid.getRefreshCount()).toBe(0);

    // Tabbing straight into another editor keeps it deferred.
    grid.emitEvent("cellEditingStopped");
    await flushMicrotasks();
    expect(grid.getRefreshCount()).toBe(0);

    // Closing the editor triggers the deferred refresh once.
    grid.setEditingCells([]);
    grid.emitEvent("cellEditingStopped");
    await flushMicrotasks();
    expect(grid.getRefreshCount()).toBe(1);
    expect(grid.shownValues().r1).toBe("after-1");
  });

  it("tears down the replaced datasource queue listener and makes destroy idempotent", async () => {
    const server = createDatasetServer([
      { row_id: "r1", c1: "old-1", tag: "group" },
    ]);
    const grid1 = createGridHarness(client);
    const grid2 = createGridHarness(client);
    activeSource = grid2.source;

    await grid1.loadPage();
    grid1.editCell("r1", "new-1");

    useDevelopSearchStore.getState().setSearch("group");
    await grid1.loadPage();

    // Simulate datasource replacement cleanup + double-destroy idempotency.
    grid1.source.destroy();
    expect(() => grid1.source.destroy()).not.toThrow();

    await grid2.loadPage();
    await server.resolveNextPost();
    await flushMicrotasks();

    expect(grid1.api.refreshServerSide).not.toHaveBeenCalled();
    expect(grid2.api.refreshServerSide).toHaveBeenCalledTimes(1);
    expect(grid2.shownValues()).toEqual({ r1: "new-1" });
  });

  it("schedules a post-drain refresh after exhausting inline write-race retries without looping", async () => {
    const server = createDatasetServer([
      { row_id: "r1", c1: "v0", tag: "row-1" },
      { row_id: "r2", c1: "v0", tag: "row-2" },
      { row_id: "r3", c1: "v0", tag: "row-3" },
    ]);
    const grid = createGridHarness(client);
    activeSource = grid.source;

    await grid.loadPage();

    // Drive 3 consecutive mid-flight write commits (> MAX_WRITE_RACE_READS=2).
    server.setHoldGets(true);
    grid.editCell("r1", "v1");
    useDevelopSearchStore.getState().setSearch("final-match");
    const searchLoad = grid.loadPage();
    await flushMicrotasks();
    expect(server.pendingGets).toHaveLength(1);

    // Race 1 during GET #1 -> triggers inline retry #1 (GET #2).
    await server.resolveNextPost();
    await server.resolveNextGet();
    expect(server.pendingGets).toHaveLength(1);

    // Race 2 during GET #2 -> triggers inline retry #2 (GET #3).
    grid.editCell("r2", "v2");
    await server.resolveNextPost();
    await server.resolveNextGet();
    expect(server.pendingGets).toHaveLength(1);

    // Race 3 during GET #3 hits MAX_WRITE_RACE_READS -> schedules post-drain
    // refreshServerSide({ purge: false }) so final-match still renders fresh.
    grid.editCell("r3", "final-match");
    await server.resolveNextPost();
    server.setHoldGets(false);
    await server.resolveNextGet();

    await searchLoad;
    await flushMicrotasks();

    expect(grid.api.refreshServerSide).toHaveBeenCalledTimes(1);
    expect(grid.api.refreshServerSide).toHaveBeenCalledWith({ purge: false });
    expect(grid.shownValues()).toEqual({ r3: "final-match" });

    // Once settled, no extra refresh loops should fire.
    const settledGets = mockGet.mock.calls.length;
    await flushMicrotasks();
    expect(mockGet).toHaveBeenCalledTimes(settledGets);
  });

  it("skips idle next-page prefetch when a cell edit begins before whenIdle runs", async () => {
    vi.useFakeTimers();
    const initialRows = Array.from({ length: 35 }, (_, idx) => ({
      row_id: `r${idx + 1}`,
      c1: `val-${idx + 1}`,
      tag: "page",
    }));
    const server = createDatasetServer(initialRows);
    const grid = createGridHarness(client);
    activeSource = grid.source;

    await grid.loadPage();
    const getsAfterPage0 = mockGet.mock.calls.length;

    // Start a cell edit after page 0 loaded but before the idle timer fires.
    grid.editCell("r1", "edited-before-idle");
    await vi.advanceTimersByTimeAsync(500);
    await flushMicrotasks();

    // Idle callback must re-check queue state and skip prefetching page 1.
    expect(mockGet).toHaveBeenCalledTimes(getsAfterPage0);

    await server.resolveNextPost();
    await flushMicrotasks();
  });
});
