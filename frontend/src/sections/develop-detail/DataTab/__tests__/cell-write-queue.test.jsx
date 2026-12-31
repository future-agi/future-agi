import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { mockPost, mockEnqueueSnackbar, mockGridApi } = vi.hoisted(() => ({
  mockPost: vi.fn(),
  mockEnqueueSnackbar: vi.fn(),
  mockGridApi: {
    getGridOption: () => ({ totalRowCount: 5, filteredRowCount: 5 }),
    getDisplayedRowCount: () => 5,
    getLastDisplayedRowIndex: () => 4,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    isDestroyed: () => false,
  },
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, post: (...args) => mockPost(...args) },
    endpoints: {
      ...actual.endpoints,
      develop: {
        ...actual.endpoints?.develop,
        updateCellValue: (id) => `/model-hub/develops/${id}/update_cell_value/`,
      },
    },
  };
});

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ gridApi: { current: mockGridApi } }),
}));
vi.mock("../../states", () => ({
  useDevelopSelectedRowsStoreShallow: () => ({
    selectAll: false,
    toggledNodes: {},
  }),
}));
vi.mock("../Versions/changeSetStore", () => ({
  useChangeSetStore: Object.assign(() => null, {
    getState: () => ({ getOps: () => [], revert: vi.fn() }),
  }),
  cellIndex: () => ({}),
}));
vi.mock("../DataGrid/useDataGridView", () => ({
  useDataGridView: () => ({ failedOnly: false, setFailedOnly: vi.fn() }),
}));
vi.mock("src/sections/common/Datasets/datasetKind", () => ({
  useDatasetKind: () => ({ kind: "rows" }),
}));
vi.mock("src/api/develop/dataset-versions", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    latestOf: () => ({ number: 1 }),
    useDatasetVersions: () => ({ data: [{ number: 1, row_count: 5 }] }),
    versionByNumber: (_v, n) => ({ number: n, row_count: 5 }),
  };
});
vi.mock("src/sections/common/Collab/CollabFooterLinks", () => ({
  default: () => null,
}));

import {
  computeRetryDelayMs,
  createCellWriteQueue,
  getCellWriteQueueStatus,
  isRetryableCellWriteError,
  resetCellWriteQueueForTests,
  retryFailedCellWrites,
} from "../cellWriteQueue";
import { cellWriteDisplay } from "../cellWriteDisplay";
import { onCellValueChangedWrapper } from "../common";
import { writeCellClassic } from "../Versions/classicWrites";
import DataTabStatusBar from "../DataTabStatusBar";

const DS = "ds-429-queue";

const makeCellEditParams = ({
  rowId = "r1",
  colId = "c1",
  oldValue = "old",
  newValue = "typed",
  node,
}) => {
  const rowNode = node ?? {
    data: { row_id: rowId, [colId]: { cell_value: newValue } },
  };
  if (node) {
    node.data[colId].cell_value = newValue;
  }
  return {
    rowNode,
    params: {
      type: "cellValueChanged",
      source: "edit",
      api: {
        getRowNode: (id) => (id === rowId ? rowNode : null),
        refreshCells: vi.fn(),
        isDestroyed: () => false,
      },
      column: { colId, colDef: { dataType: "text" } },
      data: rowNode.data,
      oldValue,
      newValue,
    },
  };
};

const flushMicrotasks = async () => {
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
};

beforeEach(() => {
  vi.clearAllMocks();
  resetCellWriteQueueForTests();
});

afterEach(() => {
  cleanup();
  resetCellWriteQueueForTests();
  vi.useRealTimers();
});

describe("cellWriteQueue core pacing, coalescing, and backoff", () => {
  it("classifies 429, 5xx, and transport failures as retryable, not 400 or plain Error", () => {
    expect(isRetryableCellWriteError({ statusCode: 429 })).toBe(true);
    expect(isRetryableCellWriteError({ response: { status: 429 } })).toBe(true);
    expect(isRetryableCellWriteError({ statusCode: 503 })).toBe(true);
    expect(isRetryableCellWriteError({ transportCode: "ERR_NETWORK" })).toBe(
      true,
    );
    expect(isRetryableCellWriteError({ statusCode: 400 })).toBe(false);
    expect(isRetryableCellWriteError(new Error("Network Error"))).toBe(false);
  });

  it("honors Retry-After seconds (with bounded jitter) and exponential backoff fallback", () => {
    expect(
      computeRetryDelayMs({
        error: { statusCode: 429, retryAfterSeconds: 4 },
        attempt: 1,
        random: () => 0.5,
      }),
    ).toBe(4250);

    expect(
      computeRetryDelayMs({
        error: { response: { status: 429, headers: { "retry-after": "3" } } },
        attempt: 1,
        random: () => 0,
      }),
    ).toBe(3000);

    expect(
      computeRetryDelayMs({
        error: { statusCode: 429 },
        attempt: 1,
        random: () => 0.5,
        baseBackoffMs: 1000,
      }),
    ).toBe(1000);

    expect(
      computeRetryDelayMs({
        error: { statusCode: 429 },
        attempt: 3,
        random: () => 0.5,
        baseBackoffMs: 1000,
      }),
    ).toBe(4000);
  });

  it("coalesces repeated queued edits to the same cell so only the latest edit is sent", async () => {
    const queue = createCellWriteQueue({
      maxConcurrent: 2,
      burstCapacity: 10,
      refillIntervalMs: 900,
    });
    const sent = [];
    const deferreds = [];
    const makeWrite = (value) => () => {
      sent.push(value);
      return new Promise((resolve) => {
        deferreds.push(resolve);
      });
    };

    const p1 = queue.enqueue({
      datasetId: DS,
      rowId: "r1",
      columnId: "c1",
      write: makeWrite("v1"),
    });
    const superseded = vi.fn();
    const p2 = queue.enqueue({
      datasetId: DS,
      rowId: "r1",
      columnId: "c1",
      write: makeWrite("v2"),
      onSuperseded: superseded,
    });
    const p3 = queue.enqueue({
      datasetId: DS,
      rowId: "r1",
      columnId: "c1",
      write: makeWrite("v3"),
    });

    expect(sent).toEqual(["v1"]);
    expect(superseded).toHaveBeenCalledTimes(1);
    expect(await p2).toEqual({ coalesced: true });

    deferreds[0]({ data: { ok: 1 } });
    await p1;
    await flushMicrotasks();

    expect(sent).toEqual(["v1", "v3"]);
    deferreds[1]({ data: { ok: 3 } });
    await p3;
    expect(queue.getStatus(DS).pendingCount).toBe(0);
  });

  it("caps concurrency and paces bursts below 100 req/min via the token bucket", async () => {
    vi.useFakeTimers();
    const queue = createCellWriteQueue({
      maxConcurrent: 2,
      burstCapacity: 4,
      refillIntervalMs: 900,
    });

    let active = 0;
    let peakActive = 0;
    const dispatched = [];
    const resolvers = [];

    const promises = [];
    for (let i = 0; i < 8; i += 1) {
      promises.push(
        queue.enqueue({
          datasetId: DS,
          rowId: `r${i}`,
          columnId: "c1",
          write: () => {
            active += 1;
            if (active > peakActive) peakActive = active;
            dispatched.push(i);
            return new Promise((resolve) => {
              resolvers.push(() => {
                active -= 1;
                resolve({ data: { i } });
              });
            });
          },
        }),
      );
    }

    // Only 2 concurrent requests start immediately; the rest stay queued.
    expect(dispatched).toEqual([0, 1]);
    expect(peakActive).toBe(2);
    expect(queue.getStatus(DS)).toMatchObject({
      pendingCount: 8,
      inFlightCount: 2,
      queuedCount: 6,
    });

    // Resolve first 4 burst requests; token #5 must wait for 900 ms refill.
    resolvers[0]();
    resolvers[1]();
    await flushMicrotasks();
    expect(dispatched).toEqual([0, 1, 2, 3]);
    expect(peakActive).toBe(2);

    resolvers[2]();
    resolvers[3]();
    await flushMicrotasks();
    expect(dispatched).toEqual([0, 1, 2, 3]);

    // Advance 899 ms: still waiting; 1 ms later token refills for edit 4.
    await vi.advanceTimersByTimeAsync(899);
    expect(dispatched).toEqual([0, 1, 2, 3]);
    await vi.advanceTimersByTimeAsync(1);
    expect(dispatched).toEqual([0, 1, 2, 3, 4]);

    // Drain remaining edits at 900 ms intervals.
    for (let idx = 4; idx < 8; idx += 1) {
      resolvers[idx]();
      await vi.advanceTimersByTimeAsync(900);
    }
    await Promise.all(promises);
    expect(dispatched).toEqual([0, 1, 2, 3, 4, 5, 6, 7]);
    expect(peakActive).toBe(2);
    expect(queue.getStatus(DS).pendingCount).toBe(0);
  });

  it("drops retry of a stale in-flight edit on 429 when a newer edit for the same cell is queued", async () => {
    vi.useFakeTimers();
    const queue = createCellWriteQueue({
      maxConcurrent: 2,
      burstCapacity: 4,
      refillIntervalMs: 900,
      random: () => 0,
    });

    let rejectFirst;
    const calls = [];
    const p1 = queue.enqueue({
      datasetId: DS,
      rowId: "r1",
      columnId: "c1",
      write: () => {
        calls.push("stale");
        return new Promise((_resolve, reject) => {
          rejectFirst = reject;
        });
      },
    });
    const p2 = queue.enqueue({
      datasetId: DS,
      rowId: "r1",
      columnId: "c1",
      write: () => {
        calls.push("latest");
        return Promise.resolve({ data: { saved: "latest" } });
      },
    });

    rejectFirst({ statusCode: 429, retryAfterSeconds: 2 });
    expect(await p1).toEqual({ coalesced: true });
    expect(calls).toEqual(["stale"]);

    await vi.advanceTimersByTimeAsync(1999);
    expect(calls).toEqual(["stale"]);
    await vi.advanceTimersByTimeAsync(1);
    expect(await p2).toEqual({ data: { saved: "latest" } });
    expect(calls).toEqual(["stale", "latest"]);
  });
});

describe("onCellValueChangedWrapper + DataTabStatusBar 429 resilience", () => {
  it("saves a normal single edit immediately with zero extra toasts", async () => {
    mockPost.mockResolvedValueOnce({ data: { status: true } });
    const { rowNode, params } = makeCellEditParams({
      oldValue: "old",
      newValue: "fresh",
    });

    onCellValueChangedWrapper({ invalidateQueries: vi.fn() }, DS)(params);
    expect(mockPost).toHaveBeenCalledTimes(1);
    await flushMicrotasks();

    expect(rowNode.data.c1.cell_value).toBe("fresh");
    expect(mockEnqueueSnackbar).not.toHaveBeenCalled();
    expect(getCellWriteQueueStatus(DS).pendingCount).toBe(0);
  });

  it("keeps typed value on 429 with Retry-After, retries cleanly, and notifies once", async () => {
    vi.useFakeTimers();
    mockPost
      .mockRejectedValueOnce({ statusCode: 429, retryAfterSeconds: 2 })
      .mockResolvedValueOnce({ data: { status: true } });

    const { rowNode, params } = makeCellEditParams({
      oldValue: "server-old",
      newValue: "customer-edit",
    });

    onCellValueChangedWrapper({ invalidateQueries: vi.fn() }, DS)(params);
    await flushMicrotasks();

    // Typed value MUST NOT be reverted on 429.
    expect(rowNode.data.c1.cell_value).toBe("customer-edit");
    expect(getCellWriteQueueStatus(DS)).toMatchObject({
      pendingCount: 1,
      retryingCount: 1,
      rateLimited: true,
      failedCount: 0,
    });
    expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      expect.stringContaining("Rate limit"),
      expect.objectContaining({ variant: "warning" }),
    );

    // Advance past Retry-After + max jitter (2500 ms).
    await vi.advanceTimersByTimeAsync(2600);
    await flushMicrotasks();

    expect(mockPost).toHaveBeenCalledTimes(2);
    expect(rowNode.data.c1.cell_value).toBe("customer-edit");
    expect(getCellWriteQueueStatus(DS).pendingCount).toBe(0);
    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      "All pending cell edits saved.",
      expect.objectContaining({ variant: "success" }),
    );
  });

  it("keeps typed value on transient 503 and retries automatically", async () => {
    vi.useFakeTimers();
    mockPost
      .mockRejectedValueOnce({ statusCode: 503 })
      .mockResolvedValueOnce({ data: { status: true } });

    const { rowNode, params } = makeCellEditParams({
      oldValue: "before",
      newValue: "kept-on-503",
    });

    onCellValueChangedWrapper({ invalidateQueries: vi.fn() }, DS)(params);
    await flushMicrotasks();

    expect(rowNode.data.c1.cell_value).toBe("kept-on-503");
    expect(getCellWriteQueueStatus(DS).retryingCount).toBe(1);

    await vi.advanceTimersByTimeAsync(2500);
    await flushMicrotasks();

    expect(mockPost).toHaveBeenCalledTimes(2);
    expect(rowNode.data.c1.cell_value).toBe("kept-on-503");
    expect(getCellWriteQueueStatus(DS).pendingCount).toBe(0);
  });

  it("keeps typed value when retries exhaust and lets the user click Retry in DataTabStatusBar", async () => {
    vi.useFakeTimers();
    // Initial attempt + 5 retries = 6 rejections, then 7th succeeds on manual Retry.
    for (let i = 0; i < 6; i += 1) {
      mockPost.mockRejectedValueOnce({ statusCode: 429, retryAfterSeconds: 1 });
    }
    mockPost.mockResolvedValueOnce({ data: { status: true } });

    const queryClient = new QueryClient();
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={[`/datasets/${DS}`]}>
          <DataTabStatusBar datasetId={DS} versioned />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const { rowNode, params } = makeCellEditParams({
      oldValue: "original",
      newValue: "important-customer-text",
    });

    await act(async () => {
      onCellValueChangedWrapper(queryClient, DS)(params);
      await flushMicrotasks();
    });

    // Status bar shows rate-limited retry progress while retrying.
    expect(
      screen.getByTestId("dataset-cell-save-status").textContent,
    ).toContain("Rate limited");

    // Exhaust all 5 automatic retries (1 s + <=500 ms jitter each).
    for (let i = 0; i < 5; i += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1600);
        await flushMicrotasks();
      });
    }

    expect(mockPost).toHaveBeenCalledTimes(6);
    // Typed value is STILL preserved after exhausted retries.
    expect(rowNode.data.c1.cell_value).toBe("important-customer-text");
    expect(getCellWriteQueueStatus(DS)).toMatchObject({
      pendingCount: 0,
      failedCount: 1,
    });

    const badge = screen.getByTestId("dataset-cell-save-status");
    expect(badge.textContent).toContain("1 edit not saved");
    const retryBtn = screen.getByRole("button", { name: "Retry" });

    // Click Retry in the status bar -> 7th POST succeeds and clears badge.
    await act(async () => {
      fireEvent.click(retryBtn);
      await flushMicrotasks();
    });

    expect(mockPost).toHaveBeenCalledTimes(7);
    expect(rowNode.data.c1.cell_value).toBe("important-customer-text");
    expect(getCellWriteQueueStatus(DS).failedCount).toBe(0);
    expect(screen.queryByTestId("dataset-cell-save-status")).toBeNull();
  });

  it("renders CellSaveStatusBadge, Retry, and beforeunload guard in classic non-versioned mode", async () => {
    vi.useFakeTimers();
    for (let i = 0; i < 6; i += 1) {
      mockPost.mockRejectedValueOnce({ statusCode: 429, retryAfterSeconds: 1 });
    }
    mockPost.mockResolvedValueOnce({ data: { status: true } });

    const queryClient = new QueryClient();
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={[`/datasets/${DS}`]}>
          <DataTabStatusBar datasetId={DS} />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(screen.getByText(/Showing Rows:/)).toBeInTheDocument();

    const { rowNode, params } = makeCellEditParams({
      oldValue: "classic-old",
      newValue: "classic-kept",
    });

    await act(async () => {
      onCellValueChangedWrapper(queryClient, DS)(params);
      await flushMicrotasks();
    });

    expect(
      screen.getByTestId("dataset-cell-save-status").textContent,
    ).toContain("Rate limited");

    const pendingUnload = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(pendingUnload);
    expect(pendingUnload.defaultPrevented).toBe(true);

    for (let i = 0; i < 5; i += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1600);
        await flushMicrotasks();
      });
    }

    expect(mockPost).toHaveBeenCalledTimes(6);
    expect(rowNode.data.c1.cell_value).toBe("classic-kept");
    expect(
      screen.getByTestId("dataset-cell-save-status").textContent,
    ).toContain("1 edit not saved");

    const failedUnload = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(failedUnload);
    expect(failedUnload.defaultPrevented).toBe(true);

    const retryBtn = screen.getByRole("button", { name: "Retry" });
    await act(async () => {
      fireEvent.click(retryBtn);
      await flushMicrotasks();
    });

    expect(mockPost).toHaveBeenCalledTimes(7);
    expect(rowNode.data.c1.cell_value).toBe("classic-kept");
    expect(getCellWriteQueueStatus(DS)).toMatchObject({
      pendingCount: 0,
      failedCount: 0,
    });
    expect(screen.queryByTestId("dataset-cell-save-status")).toBeNull();

    const settledUnload = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(settledUnload);
    expect(settledUnload.defaultPrevented).toBe(false);
  });

  it("still reverts immediately on permanent 400 schema_mismatch without retrying", async () => {
    mockPost.mockRejectedValueOnce({
      status: false,
      code: "schema_mismatch",
      result: "Row 1: value is required.",
      statusCode: 400,
    });

    const { rowNode, params } = makeCellEditParams({
      oldValue: "valid-before",
      newValue: "",
    });

    onCellValueChangedWrapper({ invalidateQueries: vi.fn() }, DS)(params);
    await flushMicrotasks();

    expect(mockPost).toHaveBeenCalledTimes(1);
    expect(rowNode.data.c1.cell_value).toBe("valid-before");
    expect(getCellWriteQueueStatus(DS)).toMatchObject({
      pendingCount: 0,
      failedCount: 0,
    });
    expect(retryFailedCellWrites(DS)).toBe(0);
  });

  it("reverts to the last saved value (never an unsent coalesced edit) on 400", async () => {
    const deferreds = [];
    mockPost.mockImplementation(
      () =>
        new Promise((resolve, reject) => {
          deferreds.push({ resolve, reject });
        }),
    );
    const node = { data: { row_id: "r1", c1: { cell_value: "before" } } };
    const write = onCellValueChangedWrapper({ invalidateQueries: vi.fn() }, DS);

    write(
      makeCellEditParams({ oldValue: "before", newValue: "v1", node }).params,
    );
    write(makeCellEditParams({ oldValue: "v1", newValue: "v2", node }).params);
    write(makeCellEditParams({ oldValue: "v2", newValue: "v3", node }).params);

    // Only v1 is in flight; v2 was coalesced away by v3.
    expect(mockPost).toHaveBeenCalledTimes(1);
    deferreds[0].resolve({ data: { status: true } });
    await flushMicrotasks();

    expect(mockPost).toHaveBeenCalledTimes(2);
    expect(mockPost.mock.calls[1][1].new_value).toBe("v3");
    deferreds[1].reject({
      status: false,
      code: "schema_mismatch",
      result: "Row 1: invalid.",
      statusCode: 400,
    });
    await flushMicrotasks();

    expect(node.data.c1.cell_value).toBe("v1");
  });

  it("routes writeCellClassic through the shared retry queue on 429", async () => {
    vi.useFakeTimers();
    mockPost
      .mockRejectedValueOnce({ statusCode: 429, retryAfterSeconds: 1 })
      .mockResolvedValueOnce({ data: { status: true } });

    const promise = writeCellClassic({
      datasetId: DS,
      rowId: "r-drawer",
      columnId: "c-drawer",
      value: "drawer-edit",
    });

    await flushMicrotasks();
    expect(mockPost).toHaveBeenCalledTimes(1);
    expect(getCellWriteQueueStatus(DS).rateLimited).toBe(true);

    await vi.advanceTimersByTimeAsync(1600);
    const res = await promise;
    expect(res).toEqual({ data: { status: true } });
    expect(mockPost).toHaveBeenCalledTimes(2);
    expect(getCellWriteQueueStatus(DS).pendingCount).toBe(0);
  });

  it("does not emit a spurious recovery toast after exhausted writeCellClassic", async () => {
    vi.useFakeTimers();
    for (let i = 0; i < 6; i += 1) {
      mockPost.mockRejectedValueOnce({ statusCode: 429, retryAfterSeconds: 1 });
    }
    mockPost.mockResolvedValueOnce({ data: { status: true } });

    const failedPromise = writeCellClassic({
      datasetId: DS,
      rowId: "r-classic",
      columnId: "c-classic",
      value: "exhausted",
    });
    // Attach handler before advancing timers so rejection is always caught.
    const settled = failedPromise.catch((err) => err);

    await flushMicrotasks();
    for (let i = 0; i < 5; i += 1) {
      await vi.advanceTimersByTimeAsync(1600);
      await flushMicrotasks();
    }
    expect(await settled).toMatchObject({ statusCode: 429 });
    expect(getCellWriteQueueStatus(DS)).toMatchObject({
      pendingCount: 0,
      failedCount: 0,
    });

    // Advance past cooldown; next normal grid edit must not trigger recovery toast.
    await vi.advanceTimersByTimeAsync(1600);
    mockEnqueueSnackbar.mockClear();
    const { params } = makeCellEditParams({ oldValue: "a", newValue: "b" });
    onCellValueChangedWrapper({ invalidateQueries: vi.fn() }, DS)(params);
    await flushMicrotasks();

    expect(mockPost).toHaveBeenCalledTimes(7);
    expect(mockEnqueueSnackbar).not.toHaveBeenCalled();
  });

  it("still shows a rate-limit toast after resetCellWriteQueueForTests", async () => {
    vi.useFakeTimers();
    mockPost.mockRejectedValueOnce({ statusCode: 429, retryAfterSeconds: 2 });
    const first = makeCellEditParams({ oldValue: "a", newValue: "b" });
    onCellValueChangedWrapper({ invalidateQueries: vi.fn() }, DS)(first.params);
    await flushMicrotasks();
    expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1);

    // Reset without recovery; next episode must still notify.
    resetCellWriteQueueForTests();
    mockEnqueueSnackbar.mockClear();
    mockPost.mockRejectedValueOnce({ statusCode: 429, retryAfterSeconds: 2 });
    const second = makeCellEditParams({ oldValue: "c", newValue: "d" });
    onCellValueChangedWrapper({ invalidateQueries: vi.fn() }, DS)(
      second.params,
    );
    await flushMicrotasks();
    expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1);
  });

  it("overlays queued, failed, in-flight, and mid-flight-saved values without mutating input rows", async () => {
    vi.useFakeTimers();
    const queue = createCellWriteQueue({
      maxConcurrent: 2,
      burstCapacity: 10,
      refillIntervalMs: 900,
      maxRetries: 0,
    });

    let resolveFirst;
    let rejectSecond;
    let resolveThird;

    const p1 = queue.enqueue({
      datasetId: DS,
      rowId: "r1",
      columnId: "c1",
      displayValue: "saved-during-read",
      write: () =>
        new Promise((resolve) => {
          resolveFirst = resolve;
        }),
    });
    const p2 = queue.enqueue({
      datasetId: DS,
      rowId: "r2",
      columnId: "c1",
      displayValue: "failed-preserved",
      write: () =>
        new Promise((_resolve, reject) => {
          rejectSecond = reject;
        }),
    });

    const versionBefore = queue.getWriteVersion(DS);
    expect(versionBefore).toBe(0);

    // r1 saves (bumps version 0 -> 1); r2 exhausts into failedByKey (version
    // stays 1 because retained 429 exhaustion does not change server state).
    resolveFirst({ data: { ok: true } });
    await p1;
    await flushMicrotasks();
    expect(queue.getWriteVersion(DS)).toBe(1);

    const p2Settled = p2.catch((e) => e);
    rejectSecond({ statusCode: 429, retryAfterSeconds: 1 });
    await p2Settled;
    await flushMicrotasks();
    expect(queue.getWriteVersion(DS)).toBe(1);

    // Advance past the 429 cooldown so p3 dispatches immediately into in-flight
    // while p4 stays queued for the same cell (p4 must win over p3).
    await vi.advanceTimersByTimeAsync(1600);
    const p3 = queue.enqueue({
      datasetId: DS,
      rowId: "r3",
      columnId: "c1",
      displayValue: "in-flight-val",
      write: () =>
        new Promise((resolve) => {
          resolveThird = resolve;
        }),
    });
    const p4 = queue.enqueue({
      datasetId: DS,
      rowId: "r3",
      columnId: "c1",
      displayValue: "newer-queued-val",
      write: () => Promise.resolve({ data: { ok: true } }),
    });
    // File upload without displayValue must not overwrite cell values.
    const p5 = queue.enqueue({
      datasetId: DS,
      rowId: "r4",
      columnId: "c1",
      write: () => Promise.resolve({ data: { ok: true } }),
    });

    const serverRows = [
      { row_id: "r1", c1: { cell_value: "old-1", meta: "keep" } },
      { row_id: "r2", c1: { cellValue: "old-2" } },
      { row_id: "r3", c1: { cell_value: "old-3" } },
      { row_id: "r4", c1: { cell_value: "old-4" } },
    ];

    const overlaid = queue.applyPendingValues(DS, serverRows, {
      sinceVersion: versionBefore,
    });

    expect(overlaid[0].c1).toEqual({
      cell_value: "saved-during-read",
      meta: "keep",
    });
    expect(overlaid[1].c1).toEqual({ cellValue: "failed-preserved" });
    expect(overlaid[2].c1).toEqual({ cell_value: "newer-queued-val" });
    expect(overlaid[3]).toBe(serverRows[3]);
    // Original cached server rows must remain unmutated.
    expect(serverRows[0].c1.cell_value).toBe("old-1");
    expect(serverRows[1].c1.cellValue).toBe("old-2");
    expect(serverRows[2].c1.cell_value).toBe("old-3");

    resolveThird({ data: { ok: true } });
    await vi.advanceTimersByTimeAsync(2000);
    await Promise.all([p3, p4, p5]);
  });

  it("updates or reverts the live replacement rowNode when search replaces the node", () => {
    const oldNode = { data: { row_id: "r1", c1: { cell_value: "v1" } } };
    const replacementNode = {
      data: { row_id: "r1", c1: { cell_value: "old-from-search" } },
    };
    const api = {
      getRowNode: (id) => (id === "r1" ? replacementNode : null),
      refreshCells: vi.fn(),
      isDestroyed: () => false,
    };

    const display = cellWriteDisplay(api, oldNode, "c1", "before");
    display.saved("v1");
    expect(replacementNode.data.c1.cell_value).toBe("v1");
    expect(api.refreshCells).toHaveBeenCalledWith({
      rowNodes: [replacementNode],
      columns: ["c1"],
      force: true,
    });

    // A permanent failure also reverts the live replacement node if no newer
    // write chain owns it.
    const oldNode2 = { data: { row_id: "r1", c1: { cell_value: "bad" } } };
    const liveNode2 = { data: { row_id: "r1", c1: { cell_value: "bad" } } };
    api.getRowNode = (id) => (id === "r1" ? liveNode2 : null);
    const display2 = cellWriteDisplay(api, oldNode2, "c1", "good");
    display2.failed();
    expect(liveNode2.data.c1.cell_value).toBe("good");

    // Must not overwrite a newer edit started on the live replacement node.
    const oldNode3 = { data: { row_id: "r1", c1: { cell_value: "stale" } } };
    const liveNode3 = { data: { row_id: "r1", c1: { cell_value: "newer" } } };
    api.getRowNode = (id) => (id === "r1" ? liveNode3 : null);
    const olderDisplay = cellWriteDisplay(api, oldNode3, "c1", "before");
    const newerDisplay = cellWriteDisplay(api, liveNode3, "c1", "stale");
    olderDisplay.failed();
    expect(liveNode3.data.c1.cell_value).toBe("newer");
    newerDisplay.saved("newer");
    expect(liveNode3.data.c1.cell_value).toBe("newer");
  });

  it("marks dataset-detail queries stale with refetchType none on cell save", async () => {
    mockPost.mockResolvedValueOnce({ data: { status: true } });
    const invalidateQueries = vi.fn();
    const { params } = makeCellEditParams({
      oldValue: "old",
      newValue: "saved",
    });

    onCellValueChangedWrapper({ invalidateQueries }, DS)(params);
    await flushMicrotasks();

    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ["dataset-detail", DS],
      refetchType: "none",
    });
  });

  it("clears recentlySavedByKey when a replacement write without displayValue is enqueued", async () => {
    const queue = createCellWriteQueue({
      maxConcurrent: 2,
      burstCapacity: 10,
      refillIntervalMs: 900,
    });
    const versionBefore = queue.getWriteVersion(DS);

    await queue.enqueue({
      datasetId: DS,
      rowId: "r1",
      columnId: "c1",
      displayValue: "stale-text",
      write: () => Promise.resolve({ data: { ok: true } }),
    });
    expect(queue.getWriteVersion(DS)).toBe(1);

    let resolveMedia;
    const mediaWrite = queue.enqueue({
      datasetId: DS,
      rowId: "r1",
      columnId: "c1",
      write: () =>
        new Promise((resolve) => {
          resolveMedia = resolve;
        }),
    });

    const serverRows = [{ row_id: "r1", c1: { cell_value: "server-url" } }];
    const overlaid = queue.applyPendingValues(DS, serverRows, {
      sinceVersion: versionBefore,
    });

    expect(overlaid).toBe(serverRows);
    expect(overlaid[0].c1.cell_value).toBe("server-url");

    resolveMedia({ data: { ok: true } });
    await mediaWrite;
  });
});
