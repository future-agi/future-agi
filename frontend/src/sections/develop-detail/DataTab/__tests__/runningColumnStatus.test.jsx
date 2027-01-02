import React from "react";
import {
  QueryClient,
  QueryClientProvider,
  QueryObserver,
  useQuery,
} from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  isRunningPromptOrEvalColumn,
  needsColumnRefresh,
  summarizeRunningColumns,
  syncAndCheckRefresh,
} from "../runningColumnStatus";

const { mockApi } = vi.hoisted(() => ({
  mockApi: {
    getGridOption: () => ({ totalRowCount: 12, filteredRowCount: 12 }),
    getDisplayedRowCount: () => 12,
    getLastDisplayedRowIndex: () => 11,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    isDestroyed: () => false,
  },
}));

vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ gridApi: { current: mockApi } }),
}));
vi.mock("../../states", () => ({
  useDevelopSelectedRowsStoreShallow: () => ({
    selectAll: false,
    toggledNodes: {},
  }),
}));
vi.mock("../Versions/changeSetStore", () => ({
  useChangeSetStore: () => null,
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
    latestOf: () => ({ number: 2 }),
    useDatasetVersions: () => ({ data: [{ number: 2, row_count: 12 }] }),
    versionByNumber: (_v, n) => ({ number: n, row_count: 12 }),
  };
});
vi.mock("src/sections/common/Collab/CollabFooterLinks", () => ({
  default: () => null,
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: vi.fn() } };
});

import axios from "src/utils/axios";
import {
  getDatasetQueryKey,
  getDatasetQueryOptions,
} from "src/api/develop/develop-detail";
import { FailedOnlyChip } from "../DataGrid/ToolbarControls";
import DataTabStatusBar from "../DataTabStatusBar";

afterEach(() => {
  cleanup();
  axios.get.mockReset();
});

describe("summarizeRunningColumns", () => {
  it("returns null when no prompt or eval column is active", () => {
    expect(summarizeRunningColumns([])).toBeNull();
    expect(
      summarizeRunningColumns([
        { id: "c1", name: "question", origin_type: "variable", status: "Completed" },
        { id: "c2", name: "answer", origin_type: "run_prompt", status: "Completed" },
        { id: "c3", name: "faithfulness", origin_type: "evaluation", status: "Failed" },
      ]),
    ).toBeNull();
  });

  it("summarizes running prompt and eval columns and ignores reason/hidden columns", () => {
    const columns = [
      { id: "c1", name: "Prompt A", origin_type: "run_prompt", status: "Running" },
      { id: "c2", name: "Faithfulness", origin_type: "evaluation", status: "Running" },
      { id: "c3", name: "Faithfulness reason", origin_type: "evaluation_reason", status: "Running" },
      { id: "c4", name: "Toxicity", origin_type: "optimisation_evaluation", status: "Queued" },
      { id: "c5", name: "Hidden eval", origin_type: "evaluation", status: "Running", is_visible: false },
    ];

    expect(isRunningPromptOrEvalColumn(columns[0])).toBe(true);
    expect(isRunningPromptOrEvalColumn(columns[2])).toBe(false);
    expect(isRunningPromptOrEvalColumn(columns[4])).toBe(false);

    const summary = summarizeRunningColumns(columns);
    expect(summary).toMatchObject({
      total: 3,
      prompts: 1,
      evals: 2,
      running: 2,
      queued: 1,
      isQueuedOnly: false,
      role: "info",
      label: "Running 1 prompt, 2 evals",
    });
    expect(summary.tooltip).toContain("Prompt A (Running)");
    expect(summary.tooltip).toContain("Faithfulness (Running)");
    expect(summary.tooltip).toContain("Toxicity (Queued)");
  });

  it("formats queued-only state with neutral role", () => {
    const summary = summarizeRunningColumns([
      { id: "c1", name: "Prompt A", origin_type: "run_prompt", status: "Queued" },
    ]);
    expect(summary).toMatchObject({
      total: 1,
      prompts: 1,
      evals: 0,
      queued: 1,
      running: 0,
      isQueuedOnly: true,
      role: "neutral",
      label: "Queued: 1 prompt",
    });
  });
});

describe("DataTabStatusBar live running status", () => {
  const renderBar = (queryClient, initialPath = "/datasets/ds-1") =>
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={[initialPath]}>
          <DataTabStatusBar datasetId="ds-1" versioned />
        </MemoryRouter>
      </QueryClientProvider>,
    );

  it("shows live running badge and clears it reactively when columns complete", async () => {
    const queryClient = new QueryClient();
    const key = getDatasetQueryKey("ds-1", 0, [], [], "");
    queryClient.setQueryData(key, {
      data: {
        result: {
          metadata: { total_rows: 12, version: { number: 2 } },
          column_config: [
            { id: "c1", name: "Prompt v1", origin_type: "run_prompt", status: "Running" },
            { id: "c2", name: "Relevance", origin_type: "evaluation", status: "Running" },
          ],
          table: [],
        },
      },
    });

    renderBar(queryClient);

    const badge = screen.getByTestId("dataset-running-columns-status");
    expect(badge.textContent).toContain("Running 1 prompt, 1 eval");

    act(() => {
      queryClient.setQueryData(key, {
        data: {
          result: {
            metadata: { total_rows: 12, version: { number: 2 } },
            column_config: [
              { id: "c1", name: "Prompt v1", origin_type: "run_prompt", status: "Completed" },
              { id: "c2", name: "Relevance", origin_type: "evaluation", status: "Completed" },
            ],
            table: [],
          },
        },
      });
    });

    await waitFor(() => {
      expect(
        screen.queryByTestId("dataset-running-columns-status"),
      ).toBeNull();
    });
  });

  it("hides live running status on read-only as-of version snapshots", () => {
    const queryClient = new QueryClient();
    const key = getDatasetQueryKey("ds-1", 0, [], [], "");
    queryClient.setQueryData(key, {
      data: {
        result: {
          metadata: { total_rows: 12, version: { number: 2 } },
          column_config: [
            { id: "c1", name: "Prompt v1", origin_type: "run_prompt", status: "Running" },
          ],
          table: [],
        },
      },
    });

    renderBar(queryClient, "/datasets/ds-1?version=1");

    expect(
      screen.queryByTestId("dataset-running-columns-status"),
    ).toBeNull();
  });

  it("updates page-0 cache and clears eval badge via syncAndCheckRefresh when evals finish", async () => {
    const queryClient = new QueryClient();
    const key = getDatasetQueryKey("ds-1", 0, [], [], "");
    queryClient.setQueryData(key, {
      data: {
        result: {
          metadata: { total_rows: 12, version: { number: 2 } },
          column_config: [
            { id: "e1", name: "Faithfulness", origin_type: "evaluation", status: "Running" },
            { id: "e2", name: "Toxicity", origin_type: "optimisation_evaluation", status: "Queued" },
          ],
          table: [],
        },
      },
    });

    renderBar(queryClient);
    expect(
      screen.getByTestId("dataset-running-columns-status").textContent,
    ).toContain("Running 2 evals");

    // First poll: Faithfulness finishes, Toxicity is still Queued -> polling stays active
    let stillRefreshing;
    act(() => {
      const before = queryClient.getQueryState(key);
      stillRefreshing = syncAndCheckRefresh(queryClient, key, before, [
        { id: "e1", name: "Faithfulness", origin_type: "evaluation", status: "Completed" },
        { id: "e2", name: "Toxicity", origin_type: "optimisation_evaluation", status: "Queued" },
      ]);
    });
    expect(stillRefreshing).toBe(true);
    await waitFor(() => {
      expect(
        screen.getByTestId("dataset-running-columns-status").textContent,
      ).toContain("Queued: 1 eval");
    });

    // Second poll: Toxicity fails/stops -> badge clears and polling stops
    act(() => {
      const before = queryClient.getQueryState(key);
      stillRefreshing = syncAndCheckRefresh(queryClient, key, before, [
        { id: "e1", name: "Faithfulness", origin_type: "evaluation", status: "Completed" },
        { id: "e2", name: "Toxicity", origin_type: "optimisation_evaluation", status: "Failed" },
      ]);
    });
    expect(stillRefreshing).toBe(false);
    await waitFor(() => {
      expect(
        screen.queryByTestId("dataset-running-columns-status"),
      ).toBeNull();
    });
  });

  it("keeps polling for queued eval columns via needsColumnRefresh", () => {
    expect(
      needsColumnRefresh({
        id: "e1",
        origin_type: "evaluation",
        status: "Queued",
      }),
    ).toBe(true);
    expect(
      needsColumnRefresh({
        id: "e1",
        origin_type: "evaluation",
        status: "Completed",
      }),
    ).toBe(false);
  });

  it("appends newly started eval and reason columns to page-0 cache while rows are still running", async () => {
    const queryClient = new QueryClient();
    const key = getDatasetQueryKey("ds-1", 0, [], [], "");
    queryClient.setQueryData(key, {
      data: {
        result: {
          metadata: { total_rows: 10, version: { number: 1 } },
          column_config: [
            { id: "c1", name: "input", origin_type: "user", status: "Completed" },
          ],
          table: [],
        },
      },
    });

    renderBar(queryClient);
    expect(
      screen.queryByTestId("dataset-running-columns-status"),
    ).toBeNull();

    let stillRefreshing;
    act(() => {
      const before = queryClient.getQueryState(key);
      stillRefreshing = syncAndCheckRefresh(queryClient, key, before, [
        { id: "c1", name: "input", origin_type: "user", status: "Completed" },
        {
          id: "e-new",
          name: "Faithfulness",
          origin_type: "evaluation",
          source_id: "eval-1",
          status: "Running",
        },
        {
          id: "e-new-reason",
          name: "Faithfulness-reason",
          origin_type: "evaluation_reason",
          source_id: "eval-1",
          status: "Running",
        },
      ]);
    });

    expect(stillRefreshing).toBe(true);
    const cachedCols =
      queryClient.getQueryData(key)?.data?.result?.column_config ?? [];
    expect(cachedCols.map((c) => c.id)).toEqual([
      "c1",
      "e-new",
      "e-new-reason",
    ]);
    await waitFor(() => {
      expect(
        screen.getByTestId("dataset-running-columns-status").textContent,
      ).toContain("Running 1 eval");
    });
  });

  it("appends a second newly started eval column alongside an existing completed eval", () => {
    const queryClient = new QueryClient();
    const key = getDatasetQueryKey("ds-1", 0, [], [], "");
    queryClient.setQueryData(key, {
      data: {
        result: {
          metadata: { total_rows: 10, version: { number: 1 } },
          column_config: [
            { id: "c1", name: "input", origin_type: "user", status: "Completed" },
            { id: "e1", name: "Tone", origin_type: "evaluation", status: "Completed" },
          ],
          table: [],
        },
      },
    });

    const before = queryClient.getQueryState(key);
    const stillRefreshing = syncAndCheckRefresh(queryClient, key, before, [
      { id: "c1", name: "input", origin_type: "user", status: "Completed" },
      { id: "e1", name: "Tone", origin_type: "evaluation", status: "Completed" },
      { id: "e2", name: "Toxicity", origin_type: "evaluation", status: "Queued" },
    ]);

    expect(stillRefreshing).toBe(true);
    const cachedCols =
      queryClient.getQueryData(key)?.data?.result?.column_config ?? [];
    expect(cachedCols.map((c) => c.id)).toEqual(["c1", "e1", "e2"]);
    expect(cachedCols[2].status).toBe("Queued");
  });

  it("does not throw and still reports refresh needed when page-0 cache is empty", () => {
    const queryClient = new QueryClient();
    const key = getDatasetQueryKey("ds-empty", 0, [], [], "");
    expect(queryClient.getQueryState(key)).toBeUndefined();

    const stillRefreshing = syncAndCheckRefresh(queryClient, key, undefined, [
      {
        id: "e1",
        name: "Faithfulness",
        origin_type: "evaluation",
        status: "Running",
      },
    ]);

    expect(stillRefreshing).toBe(true);
    expect(queryClient.getQueryState(key)).toBeUndefined();
  });
});

describe("cached dataset pages when a run ends", () => {
  const evalColumn = (id, status) => ({
    id,
    origin_type: "evaluation",
    status,
  });
  const page = (columns) => ({
    data: { result: { column_config: columns, table: [] } },
  });
  const sort = [{ column_id: "c1", type: "descending" }];
  const filters = [{ column_id: "c1" }];
  const firstPage = getDatasetQueryKey("ds-1", 0, [], [], "");
  const pages = {
    first: firstPage,
    second: getDatasetQueryKey("ds-1", 1, [], [], ""),
    sorted: getDatasetQueryKey("ds-1", 0, [], sort, ""),
    searched: getDatasetQueryKey("ds-1", 0, [], [], "parcel"),
    filtered: getDatasetQueryKey("ds-1", 0, filters, [], ""),
  };
  const otherDataset = getDatasetQueryKey("ds-2", 0, [], [], "");

  const clientWith = (columns) => {
    const client = new QueryClient();
    [...Object.values(pages), otherDataset].forEach((key) =>
      client.setQueryData(key, page(columns)),
    );
    return client;
  };
  const stalePages = (client) =>
    Object.keys(pages).filter(
      (name) => client.getQueryState(pages[name]).isInvalidated,
    );
  const sync = (client, columns, ...rest) =>
    syncAndCheckRefresh(
      client,
      firstPage,
      client.getQueryState(firstPage),
      columns,
      ...rest,
    );

  it.each(["Completed", "Failed"])(
    "marks the pages of every sort, search and filter stale on %s",
    (status) => {
      const client = clientWith([evalColumn("e1", "Running")]);
      expect(sync(client, [evalColumn("e1", status)])).toBe(false);
      expect(stalePages(client)).toEqual(Object.keys(pages));
      expect(client.getQueryState(otherDataset).isInvalidated).toBe(false);
    },
  );

  it("marks them stale when one run ends while another goes on", () => {
    const client = clientWith([
      evalColumn("e1", "Running"),
      evalColumn("e2", "Running"),
    ]);
    const refreshing = sync(client, [
      evalColumn("e1", "Completed"),
      evalColumn("e2", "Running"),
    ]);
    expect(refreshing).toBe(true);
    expect(stalePages(client)).toEqual(Object.keys(pages));
  });

  it("leaves versions, preview samples and other datasets fresh", () => {
    const running = [evalColumn("e1", "Running")];
    const client = clientWith(running);
    const saved = ["dataset-detail", "ds-1", "version", 5, "since", null];
    const keys = [
      [...saved, 0, [], [], ""],
      [
        "dataset-detail",
        "ds-1",
        "as-of-selection",
        "v5",
        "in",
        null,
        [],
        "",
        [],
      ],
      ["dataset-detail", "ds-1", "preview-sample", 200, []],
      getDatasetQueryKey("ds-1", "1", [], [], ""),
      otherDataset,
    ];
    const historical = [...saved, 1, [], [], ""];
    client.setQueryData(historical, page(running));
    const queryFn = vi.fn(async () => page(running));
    const watch = (queryKey) =>
      new QueryObserver(client, {
        queryKey,
        queryFn,
        staleTime: Infinity,
      }).subscribe(() => {});
    keys.forEach((key) => client.setQueryData(key, page(running)));
    const stops = keys.map(watch);
    try {
      sync(client, [evalColumn("e1", "Completed")]);
      expect(stalePages(client)).toEqual(Object.keys(pages));
      // Invalidation alone does not fetch. Reopen the inactive page and
      // focus the active readers: any wider stale mark now causes a read.
      stops.push(watch(historical));
      client.getQueryCache().onFocus();
      expect(queryFn).not.toHaveBeenCalled();
      for (const key of [...keys, historical]) {
        expect(client.getQueryState(key).isInvalidated).toBe(false);
      }
    } finally {
      stops.forEach((stop) => stop());
    }
  });

  const bothRunning = [evalColumn("a", "Running"), evalColumn("b", "Running")];
  const oneRunning = [evalColumn("a", "Completed"), bothRunning[1]];
  const rows = Array.from({ length: 30 }, (_, row_id) => ({ row_id }));
  const countedPage = (columns, table, failed) => ({
    data: {
      result: {
        column_config: columns,
        table,
        metadata: {
          page_size: table.length,
          total_rows: 48,
          counts: {
            failed_rows: failed,
            failed_by_eval: [{ column_id: "a", name: "Tone", count: failed }],
          },
        },
      },
    },
  });

  it("updates Failed only and the footer while a run remains", async () => {
    const client = new QueryClient();
    client.setQueryData(firstPage, countedPage(bothRunning, rows, 0));
    // A normal page can reuse counts for 30s. The one-row read counts now.
    axios.get.mockImplementation(async (_url, { params }) =>
      params.page_size === 1
        ? countedPage(oneRunning, [rows[0]], 7)
        : countedPage(oneRunning, rows, 0),
    );
    const Toolbar = () => {
      const { data } = useQuery(getDatasetQueryOptions("ds-1", 0, [], [], ""));
      const counts = data.data.result.metadata.counts;
      return (
        <FailedOnlyChip
          datasetId="ds-1"
          count={counts.failed_rows}
          evals={counts.failed_by_eval}
        />
      );
    };
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <Toolbar />
          <DataTabStatusBar datasetId="ds-1" versioned />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const chip = () => screen.getByRole("button", { name: /Failed only/ });
    expect(chip()).toHaveTextContent("· 0");
    expect(screen.queryByText("7 fail")).toBeNull();
    expect(axios.get).not.toHaveBeenCalled();

    act(() => {
      expect(sync(client, oneRunning)).toBe(true);
    });
    await waitFor(() => expect(chip()).toHaveTextContent("· 7"));
    expect(chip()).toBeEnabled();
    expect(screen.getByTestId("data-grid-footer")).toHaveTextContent("7 fail");
    expect(
      screen.getByTestId("dataset-running-columns-status"),
    ).toHaveTextContent("Running 1 eval");
    const { result } = client.getQueryData(firstPage).data;
    expect(result.table).toBe(rows);
    expect(result.metadata.page_size).toBe(30);
    expect(result.metadata.counts.failed_by_eval[0].count).toBe(7);
    expect(client.getQueryState(firstPage).isInvalidated).toBe(false);

    // Another poll of the same columns must not recount.
    expect(sync(client, oneRunning)).toBe(true);
    expect(
      axios.get.mock.calls.map(([, { params }]) => params.page_size),
    ).toEqual([30, 1]);
    expect(axios.get.mock.calls[1][1].params).toEqual({
      current_page_index: 0,
      page_size: 1,
      sort: "[]",
      filters: "[]",
    });
  });

  it("uses the poll start time at the 30-second count boundary", async () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      client.setQueryData(firstPage, countedPage(bothRunning, rows, 0));
      axios.get.mockResolvedValueOnce(countedPage(oneRunning, [rows[0]], 2));
      await act(async () => {
        sync(client, oneRunning);
      });
      const failed = () =>
        client.getQueryData(firstPage).data.result.metadata.counts.failed_rows;
      expect(failed()).toBe(2);
      const mergedAt = Date.now();
      await vi.advanceTimersByTimeAsync(31_000);
      // Both arrive after expiry. Only the second was sent after the wait.
      sync(client, oneRunning, false, true, {
        counts: { failed_rows: 0 },
        startedAt: mergedAt + 29_999,
      });
      expect(failed()).toBe(2);
      sync(client, oneRunning, false, true, {
        counts: { failed_rows: 3 },
        startedAt: mergedAt + 30_000,
      });
      expect(failed()).toBe(3);
      expect(axios.get).toHaveBeenCalledOnce();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(["invalidation", "rerun"])(
    "preserves a newer %s while the one-row count is pending",
    async (change) => {
      const client = new QueryClient();
      client.setQueryData(firstPage, countedPage(bothRunning, rows, 0));
      let release;
      axios.get.mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            release = resolve;
          }),
      );
      sync(client, oneRunning);
      await waitFor(() => expect(axios.get).toHaveBeenCalledOnce());
      const rerun = change === "rerun";
      if (rerun) {
        client.setQueryData(firstPage, countedPage(bothRunning, rows, 3));
      }
      await client.invalidateQueries({
        queryKey: firstPage,
        exact: true,
        refetchType: "none",
      });
      const before = client.getQueryState(firstPage);
      await act(async () => {
        release(countedPage(oneRunning, [rows[0]], 7));
      });
      const after = client.getQueryState(firstPage);
      expect(after.isInvalidated).toBe(true);
      expect(after.dataUpdatedAt).toBe(before.dataUpdatedAt);
      const { result } = after.data.data;
      expect(result.column_config).toEqual(rerun ? bothRunning : oneRunning);
      expect(result.table).toBe(rows);
      expect(result.metadata.counts.failed_rows).toBe(rerun ? 3 : 7);
    },
  );

  it("marks them stale when a new column arrives already finished", () => {
    const client = clientWith([{ id: "c1", status: "Completed" }]);
    sync(client, [
      { id: "c1", status: "Completed" },
      evalColumn("e1", "Completed"),
    ]);
    expect(stalePages(client)).toEqual(Object.keys(pages));
  });

  it("marks them stale when the first page saw the end before the poll did", () => {
    const client = clientWith([evalColumn("e1", "Completed")]);
    const columns = [evalColumn("e1", "Completed")];
    expect(sync(client, columns, false, true)).toBe(false);
    expect(stalePages(client)).toEqual(Object.keys(pages));
  });

  it("keeps them while the run goes on and after it has ended", () => {
    const running = clientWith([evalColumn("e1", "Queued")]);
    expect(sync(running, [evalColumn("e1", "Running")], false, true)).toBe(
      true,
    );
    expect(stalePages(running)).toEqual([]);

    const ended = clientWith([evalColumn("e1", "Completed")]);
    expect(sync(ended, [evalColumn("e1", "Completed")])).toBe(false);
    expect(stalePages(ended)).toEqual([]);
  });

  it("keeps them for a cached response and for one from before a rerun", () => {
    const client = clientWith([evalColumn("e1", "Running")]);
    expect(sync(client, [evalColumn("e1", "Completed")], true)).toBe(true);
    expect(stalePages(client)).toEqual([]);

    const before = client.getQueryState(firstPage);
    client.setQueryData(firstPage, page([evalColumn("e1", "Queued")]));
    const refreshing = syncAndCheckRefresh(client, firstPage, before, [
      evalColumn("e1", "Completed"),
    ]);
    expect(refreshing).toBe(true);
    expect(stalePages(client)).toEqual([]);
  });

  it("reads the observed first page, with its failed count, again", async () => {
    const client = clientWith([evalColumn("e1", "Running")]);
    const queryFn = vi.fn(async () => ({
      data: {
        result: {
          column_config: [evalColumn("e1", "Completed")],
          metadata: { counts: { failed_rows: 20 } },
          table: [],
        },
      },
    }));
    const observer = new QueryObserver(client, {
      queryKey: firstPage,
      queryFn,
      staleTime: Infinity,
    });
    const unsubscribe = observer.subscribe(() => {});
    expect(queryFn).not.toHaveBeenCalled();

    sync(client, [evalColumn("e1", "Completed")]);
    await waitFor(() =>
      expect(
        client.getQueryData(firstPage).data.result.metadata?.counts.failed_rows,
      ).toBe(20),
    );
    expect(queryFn).toHaveBeenCalledOnce();
    unsubscribe();
  });

  it("syncs status transitions for non-job (OTHERS/media/dynamic) columns into page-0 cache", () => {
    const othersCol = (id, status) => ({
      id,
      name: "Column 1",
      origin_type: "OTHERS",
      data_type: "document",
      status,
    });
    const client = clientWith([othersCol("c1", "Running")]);

    const refreshing = sync(client, [othersCol("c1", "Completed")]);

    expect(refreshing).toBe(false);
    expect(
      client.getQueryData(firstPage).data.result.column_config[0].status,
    ).toBe("Completed");
    expect(stalePages(client)).toEqual(Object.keys(pages));
  });

  it("syncs Uploading -> Failed transition for media OTHERS column without tracked job columns", () => {
    const mediaCol = (status) => ({
      id: "m1",
      name: "image_url",
      origin_type: "OTHERS",
      data_type: "image",
      status,
    });
    const client = clientWith([mediaCol("Uploading")]);

    const refreshing = sync(client, [mediaCol("Failed")]);

    expect(refreshing).toBe(false);
    expect(
      client.getQueryData(firstPage).data.result.column_config[0].status,
    ).toBe("Failed");
  });
});
