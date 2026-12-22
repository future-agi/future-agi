import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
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

import { getDatasetQueryKey } from "src/api/develop/develop-detail";
import DataTabStatusBar from "../DataTabStatusBar";

afterEach(() => {
  cleanup();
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
