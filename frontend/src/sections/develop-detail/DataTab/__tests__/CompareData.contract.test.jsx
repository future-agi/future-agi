import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { APP_CONSTANTS } from "src/utils/constants";
import CompareData from "../CompareData";

const MAX_UNCHANGED_COMPARE_TICKS = 24;

const { grid, drawer, post, deleteCompare } = vi.hoisted(() => ({
  grid: { props: null },
  drawer: { props: null },
  post: vi.fn(),
  deleteCompare: vi.fn(),
}));

vi.mock("ag-grid-react", async (importOriginal) => {
  const actual = await importOriginal();
  const { forwardRef } = await import("react");
  return {
    ...actual,
    AgGridReact: forwardRef(function ComparisonGrid(props, _ref) {
      grid.props = props;
      return null;
    }),
  };
});
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, post } };
});
vi.mock("src/api/develop/dataset-compare", async (importOriginal) => ({
  ...(await importOriginal()),
  useDeleteCompare: () => ({ mutate: deleteCompare }),
}));
vi.mock(
  "../CompareDatasetDetailDrawer/CompareDatasetDetailDrawer",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: (props) => {
      drawer.props = props;
      return null;
    },
  }),
);

const BASE_ID = "10000000-0000-4000-8000-000000000001";
const OTHER_ID = "10000000-0000-4000-8000-000000000002";
const COMPARE_ID = "20000000-0000-4000-8000-000000000001";
const questions = [
  "What is the capital of Japan?",
  "What is 2 + 2?",
  "Name a primary color.",
  "What is the opposite of hot?",
];
const columnConfig = [
  {
    id: "question-base",
    name: "question",
    data_type: "text",
    origin_type: "others",
    group: { id: "question-base", name: "question" },
  },
  ...["base", "other"].map((dataset) => ({
    id: `answer-${dataset}`,
    name: dataset === "base" ? "Original answers" : "Revised answers",
    data_type: "text",
    origin_type: "others",
    group: { id: "answer-base", name: "answer" },
  })),
];
const rows = questions.map((question, index) => ({
  row_id: `comparison-row-${index}`,
  "question-base": { cell_value: question },
  "answer-base": { cell_value: `Original ${index}` },
  "answer-other": { cell_value: `Revised ${index}` },
}));

function response(table = rows, totalRows = table.length) {
  // The app axios preserves the server's snake_case keys, including cell data.
  return {
    data: {
      status: true,
      result: {
        column_config: columnConfig,
        table,
        metadata: {
          compare_id: COMPARE_ID,
          total_rows: totalRows,
          total_pages: Math.ceil(totalRows / 10),
        },
      },
    },
  };
}

function mountComparison() {
  const api = {
    refreshCells: vi.fn(),
    refreshServerSide: vi.fn(),
    showNoRowsOverlay: vi.fn(),
    hideOverlay: vi.fn(),
  };
  const props = {
    gridApiRef: { current: { api } },
    compareId: { current: null },
    baseColumn: "question",
    selectedDatasetsValues: [BASE_ID, OTHER_ID],
    columns: [],
    selectedColumns: ["question-base", "answer-base"],
    setColumns: vi.fn(),
    setCommonColumn: vi.fn(),
    setDatasetInfo: vi.fn(),
    setCompareColumnDefs: vi.fn(),
  };
  render(<CompareData {...props} />);
  return { ...props, api };
}

async function loadPage(startRow = 0) {
  const params = {
    request: { startRow, endRow: startRow + 10 },
    success: vi.fn(),
    fail: vi.fn(),
  };
  await act(async () => {
    await grid.props.serverSideDatasource.getRows(params);
  });
  return params;
}

beforeEach(() => {
  grid.props = null;
  post.mockReset();
  deleteCompare.mockReset();
  window.localStorage.removeItem("showSummaryExp");
});
afterEach(() => {
  cleanup();
  window.localStorage.removeItem("showSummaryExp");
});

describe("dataset comparison canonical response", () => {
  it("renders real column names and all four matched questions", async () => {
    post.mockResolvedValue(response());
    const props = mountComparison();
    const params = await loadPage();

    expect(post).toHaveBeenCalledWith(
      `/model-hub/datasets/${BASE_ID}/compare-datasets/`,
      {
        dataset_ids: [OTHER_ID],
        base_column_name: "question",
        page_size: 10,
        current_page_index: 0,
        compare_id: null,
      },
    );
    expect(params.fail).not.toHaveBeenCalled();
    expect(params.success).toHaveBeenCalledWith({ rowData: rows, rowCount: 4 });
    expect(props.compareId.current).toBe(COMPARE_ID);
    expect(grid.props.columnDefs.map((column) => column.headerName)).toEqual([
      "question",
      "answer",
    ]);
    const [questionColumn, answerGroup] = grid.props.columnDefs;
    expect(answerGroup.children.map((column) => column.headerName)).toEqual([
      "Original answers",
      "Revised answers",
    ]);
    expect(rows.map((data) => questionColumn.valueGetter({ data }))).toEqual(
      questions,
    );
    expect(answerGroup.children[1].valueGetter({ data: rows[0] })).toBe(
      "Revised 0",
    );
    expect(grid.props.getRowId({ data: rows[0] })).toBe("comparison-row-0");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("reuses the returned comparison id for the next page", async () => {
    post.mockResolvedValue(response(rows, 14));
    mountComparison();
    await loadPage();
    await loadPage(10);
    expect(post.mock.lastCall[1]).toEqual({
      dataset_ids: [OTHER_ID],
      base_column_name: "question",
      page_size: 10,
      current_page_index: 1,
      compare_id: COMPARE_ID,
    });
  });

  it("keeps real headers when there are genuinely no matching rows", async () => {
    post.mockResolvedValue(response([]));
    const props = mountComparison();
    const params = await loadPage();
    expect(params.success).toHaveBeenCalledWith({ rowData: [], rowCount: 0 });
    expect(grid.props.columnDefs.map((column) => column.headerName)).toEqual([
      "question",
      "answer",
    ]);
    expect(props.api.showNoRowsOverlay).toHaveBeenCalled();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    // The server stored nothing: deleting this id on leaving would answer 404.
    expect(props.compareId.current).toBeNull();
  });

  it("opens the clicked row, and ticks it from the selection column", () => {
    mountComparison();
    const inCell = (colId) => {
      const cell = document.createElement("div");
      cell.className = "ag-cell";
      cell.setAttribute("col-id", colId);
      return cell.appendChild(document.createElement("span"));
    };
    const node = { isSelected: () => false, setSelected: vi.fn() };
    const click = (colId) =>
      act(() =>
        grid.props.onRowClicked({
          data: rows[0],
          rowIndex: 0,
          node,
          event: { target: inCell(colId) },
        }),
      );

    click(APP_CONSTANTS.AG_GRID_SELECTION_COLUMN);
    expect(node.setSelected).toHaveBeenCalledWith(true);
    expect(drawer.props.open).toBe(false);

    click("question-base");
    expect(drawer.props.open).toBe(true);
    expect(drawer.props.row.row_id).toBe("comparison-row-0");
  });

  it("reports flattened API failures instead of claiming zero matches and allows retry", async () => {
    post.mockRejectedValueOnce({ statusCode: 400, message: "internal detail" });
    const props = mountComparison();
    const failed = await loadPage();
    expect(failed.fail).toHaveBeenCalledOnce();
    expect(failed.success).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Could not load the comparison. Try again.",
    );
    expect(screen.getByRole("alert")).not.toHaveTextContent("internal detail");
    expect(props.api.showNoRowsOverlay).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(props.api.refreshServerSide).toHaveBeenLastCalledWith({
      purge: true,
    });
    post.mockResolvedValue(response());
    const retried = await loadPage();
    expect(retried.success).toHaveBeenCalledWith({
      rowData: rows,
      rowCount: 4,
    });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("does not turn an invalid response into a successful empty comparison", async () => {
    post.mockResolvedValue({ data: { status: true, result: {} } });
    mountComparison();
    const params = await loadPage();
    expect(params.fail).toHaveBeenCalledOnce();
    expect(params.success).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toBeInTheDocument();
  });

  it("polls every 10s while a compared column is Running and stops once Completed", async () => {
    vi.useFakeTimers();
    try {
      const withStatus = (status) => ({
        data: {
          status: true,
          result: {
            column_config: columnConfig.map((col, idx) =>
              idx === 0 ? { ...col, status } : { ...col, status: "Completed" },
            ),
            table: rows,
            metadata: {
              compare_id: COMPARE_ID,
              total_rows: rows.length,
              total_pages: 1,
            },
          },
        },
      });
      post.mockResolvedValueOnce(withStatus("Running"));
      const props = mountComparison();
      await loadPage();
      props.api.refreshServerSide.mockClear();

      await act(async () => {
        vi.advanceTimersByTime(10000);
      });
      expect(props.api.refreshServerSide).toHaveBeenCalledTimes(1);

      post.mockResolvedValueOnce(withStatus("Completed"));
      await loadPage();
      props.api.refreshServerSide.mockClear();

      await act(async () => {
        vi.advanceTimersByTime(30000);
      });
      expect(props.api.refreshServerSide).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps polling across multiple unchanged ticks until a live eval completes", async () => {
    vi.useFakeTimers();
    try {
      const withStatus = (status, value = "Original 0") => ({
        data: {
          status: true,
          result: {
            column_config: columnConfig.map((col, idx) =>
              idx === 0 ? { ...col, status } : { ...col, status: "Completed" },
            ),
            table: rows.map((row, idx) =>
              idx === 0
                ? { ...row, "answer-base": { cell_value: value } }
                : row,
            ),
            metadata: {
              compare_id: COMPARE_ID,
              total_rows: rows.length,
              total_pages: 1,
            },
          },
        },
      });
      post.mockResolvedValue(withStatus("Running"));
      const props = mountComparison();
      await loadPage();
      props.api.refreshServerSide.mockClear();

      // Five unchanged 10s ticks must NOT stop polling for a live eval.
      for (let tick = 1; tick <= 5; tick += 1) {
        await act(async () => {
          vi.advanceTimersByTime(10000);
        });
        expect(props.api.refreshServerSide).toHaveBeenCalledTimes(tick);
        await loadPage();
      }

      // Live eval completes on tick 6 -> polling stops cleanly.
      post.mockResolvedValue(withStatus("Completed", "Updated 0"));
      await act(async () => {
        vi.advanceTimersByTime(10000);
      });
      await loadPage();
      props.api.refreshServerSide.mockClear();

      await act(async () => {
        vi.advanceTimersByTime(30000);
      });
      expect(props.api.refreshServerSide).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("tracks multi-page progress without letting a completed page stop polling another active page", async () => {
    vi.useFakeTimers();
    try {
      const makePage = (status, prefix) => ({
        data: {
          status: true,
          result: {
            column_config: columnConfig.map((col, idx) =>
              idx === 0 ? { ...col, status } : { ...col, status: "Completed" },
            ),
            table: rows.map((row, idx) => ({
              ...row,
              row_id: `${prefix}-${idx}`,
              "answer-base": { cell_value: `${prefix}-val-${idx}` },
            })),
            metadata: {
              compare_id: COMPARE_ID,
              total_rows: 20,
              total_pages: 2,
            },
          },
        },
      });

      post.mockResolvedValueOnce(makePage("Running", "p0"));
      const props = mountComparison();
      await loadPage(0);

      post.mockResolvedValueOnce(makePage("Running", "p1"));
      await loadPage(10);
      props.api.refreshServerSide.mockClear();

      // Poll tick 1: page 0 finishes, page 1 stays Running -> polling MUST continue.
      await act(async () => {
        vi.advanceTimersByTime(10000);
      });
      expect(props.api.refreshServerSide).toHaveBeenCalledTimes(1);

      post.mockResolvedValueOnce(makePage("Completed", "p0"));
      await loadPage(0);
      post.mockResolvedValueOnce(makePage("Running", "p1"));
      await loadPage(10);
      props.api.refreshServerSide.mockClear();

      await act(async () => {
        vi.advanceTimersByTime(10000);
      });
      expect(props.api.refreshServerSide).toHaveBeenCalledTimes(1);

      // Once page 1 also completes, polling stops.
      post.mockResolvedValueOnce(makePage("Completed", "p1"));
      await loadPage(10);
      props.api.refreshServerSide.mockClear();

      await act(async () => {
        vi.advanceTimersByTime(30000);
      });
      expect(props.api.refreshServerSide).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("stops polling a static stored comparison after MAX_UNCHANGED_COMPARE_TICKS unchanged cycles", async () => {
    vi.useFakeTimers();
    try {
      const staticRunning = {
        data: {
          status: true,
          result: {
            column_config: columnConfig.map((col, idx) =>
              idx === 0
                ? { ...col, status: "Running" }
                : { ...col, status: "Completed" },
            ),
            table: rows,
            metadata: {
              compare_id: COMPARE_ID,
              total_rows: rows.length,
              total_pages: 1,
            },
          },
        },
      };
      post.mockResolvedValue(staticRunning);
      const props = mountComparison();
      await loadPage();
      props.api.refreshServerSide.mockClear();

      for (let tick = 1; tick <= MAX_UNCHANGED_COMPARE_TICKS; tick += 1) {
        await act(async () => {
          vi.advanceTimersByTime(10000);
        });
        expect(props.api.refreshServerSide).toHaveBeenCalledTimes(tick);
        await loadPage();
      }

      props.api.refreshServerSide.mockClear();
      await act(async () => {
        vi.advanceTimersByTime(60000);
      });
      expect(props.api.refreshServerSide).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not count incomplete multi-page poll cycles as unchanged or prune a slow active page", async () => {
    vi.useFakeTimers();
    try {
      const makePage = (status, prefix) => ({
        data: {
          status: true,
          result: {
            column_config: columnConfig.map((col, idx) =>
              idx === 0 ? { ...col, status } : { ...col, status: "Completed" },
            ),
            table: rows.map((row, idx) => ({
              ...row,
              row_id: `${prefix}-${idx}`,
            })),
            metadata: {
              compare_id: COMPARE_ID,
              total_rows: 20,
              total_pages: 2,
            },
          },
        },
      });

      post.mockResolvedValueOnce(makePage("Running", "p0"));
      const props = mountComparison();
      await loadPage(0);

      post.mockResolvedValueOnce(makePage("Running", "p1"));
      await loadPage(10);
      props.api.refreshServerSide.mockClear();

      // Run MAX_UNCHANGED_COMPARE_TICKS + 3 incomplete cycles where ONLY page 0
      // returns (page 1 is slow/in-flight): polling must NEVER stop and page 1
      // must NOT be pruned.
      post.mockResolvedValue(makePage("Running", "p0"));
      for (let tick = 1; tick <= MAX_UNCHANGED_COMPARE_TICKS + 3; tick += 1) {
        await act(async () => {
          vi.advanceTimersByTime(10000);
        });
        expect(props.api.refreshServerSide).toHaveBeenCalledTimes(tick);
        await loadPage(0);
      }

      // Polling is still active after incomplete cycles!
      props.api.refreshServerSide.mockClear();
      await act(async () => {
        vi.advanceTimersByTime(10000);
      });
      expect(props.api.refreshServerSide).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });
});
