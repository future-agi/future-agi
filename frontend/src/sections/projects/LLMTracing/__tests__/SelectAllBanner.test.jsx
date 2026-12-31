import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import SelectAllBanner from "../SelectAllBanner";
import {
  getCurrentPageInfo,
  getCurrentPageSelectedNodes,
  pageSelectedCount,
  pageSelectedRowIds,
} from "../selectAllBannerHelpers";

describe("pageSelectedCount", () => {
  it("ignores deselected IDs from other pages in inverted selectAll mode", () => {
    const count = pageSelectedCount({
      pageRows: ["t1", "t2", "t3", "t4"],
      toggled: ["t2", "other-page-1", "other-page-2"],
      selectAll: true,
    });

    expect(count).toBe(3);
  });

  it("supports row node objects and counts all page rows when toggled is empty", () => {
    const count = pageSelectedCount({
      pageRows: [{ id: "s1" }, { id: "s2" }, { id: "s3" }],
      toggled: [],
      selectAll: true,
    });

    expect(count).toBe(3);
  });

  it("counts only toggled IDs present on the current page when selectAll is false", () => {
    const count = pageSelectedCount({
      pageRows: ["t1", "t2", "t3"],
      toggled: ["t1", "t3", "other-page-9"],
      selectAll: false,
    });

    expect(count).toBe(2);
  });

  it("returns ordered selected row IDs for the current page", () => {
    expect(
      pageSelectedRowIds({
        pageRows: ["t1", "t2", "t3", "t4"],
        toggled: ["t2", "other-page-1"],
        selectAll: true,
      }),
    ).toEqual(["t1", "t3", "t4"]);

    expect(
      pageSelectedRowIds({
        pageRows: ["t1", "t2", "t3"],
        toggled: ["t1", "t3", "other-page-9"],
        selectAll: false,
      }),
    ).toEqual(["t1", "t3"]);
  });
});

describe("getCurrentPageSelectedNodes", () => {
  it("returns only selected non-stub nodes on the active page", () => {
    const allNodes = Array.from({ length: 50 }, (_, idx) => ({
      id: `row-${idx}`,
      data: { trace_id: `row-${idx}` },
      stub: idx === 24,
    }));
    const api = {
      getDisplayedRowCount: () => 50,
      paginationGetCurrentPage: () => 0,
      paginationGetPageSize: () => 25,
      getDisplayedRowAtIndex: (idx) => allNodes[idx],
      getSelectedNodes: () => allNodes,
    };

    const selected = getCurrentPageSelectedNodes(api, {
      toggled: ["row-2", "row-30"],
      selectAll: true,
    });

    expect(selected.map((n) => n.id)).toHaveLength(23);
    expect(selected.some((n) => n.id === "row-2")).toBe(false);
    expect(selected.some((n) => n.id === "row-24")).toBe(false);
    expect(selected.some((n) => n.id === "row-25")).toBe(false);
  });

  it("falls back to getSelectedNodes when getDisplayedRowAtIndex is unavailable", () => {
    const fallbackNodes = [{ id: "row-0", data: { trace_id: "row-0" } }];
    const selected = getCurrentPageSelectedNodes(
      { getSelectedNodes: () => fallbackNodes },
      { toggled: [], selectAll: true },
    );

    expect(selected).toEqual(fallbackNodes);
  });
});

describe("getCurrentPageInfo", () => {
  const makeGridApi = ({ totalDisplayed, currentPage, pageSize, totalPages }) => ({
    getDisplayedRowCount: () => totalDisplayed,
    paginationGetCurrentPage: () => currentPage,
    paginationGetPageSize: () => pageSize,
    paginationGetTotalPages: () => totalPages,
    getDisplayedRowAtIndex: (idx) => ({ id: `row-${idx}` }),
  });

  it("reports single-page state with hasMore=false", () => {
    const info = getCurrentPageInfo(
      makeGridApi({
        totalDisplayed: 14,
        currentPage: 0,
        pageSize: 25,
        totalPages: 1,
      }),
    );

    expect(info.pageRowCount).toBe(14);
    expect(info.pageRows).toHaveLength(14);
    expect(info.isLastPage).toBe(true);
    expect(info.hasMore).toBe(false);
  });

  it("reads only current page rows on multi-page grids instead of model-wide count", () => {
    const page1 = getCurrentPageInfo(
      makeGridApi({
        totalDisplayed: 50,
        currentPage: 0,
        pageSize: 25,
        totalPages: 2,
      }),
    );
    expect(page1.pageRowCount).toBe(25);
    expect(page1.pageRows[0]).toBe("row-0");
    expect(page1.isLastPage).toBe(false);
    expect(page1.hasMore).toBe(true);

    const page2 = getCurrentPageInfo(
      makeGridApi({
        totalDisplayed: 50,
        currentPage: 1,
        pageSize: 25,
        totalPages: 2,
      }),
    );
    expect(page2.pageRowCount).toBe(25);
    expect(page2.pageRows[0]).toBe("row-25");
    expect(page2.isLastPage).toBe(true);
    expect(page2.hasMore).toBe(true);
  });
});

describe("SelectAllBanner", () => {
  const defaultProps = {
    visible: true,
    visibleCount: 25,
    noun: "trace",
    onSelectAll: vi.fn(),
  };

  it("preserves the exact-total label for exact metadata", () => {
    render(<SelectAllBanner {...defaultProps} totalMatching={42} />);

    expect(
      screen.getByRole("button", {
        name: "Select all 42 traces matching your filter",
      }),
    ).toBeInTheDocument();
  });

  // Traces, Spans, Sessions: the header checkbox selects every matching row,
  // and Move to dataset or the annotation queue act on all of them.
  it("says that every page is selected and offers no second select-all", () => {
    render(
      <SelectAllBanner
        {...defaultProps}
        everyPageSelected
        totalMatching={67}
      />,
    );

    expect(screen.getByRole("status")).toHaveTextContent(
      "All matching traces are selected, on every page, except rows you untick.",
    );
    expect(screen.queryByText(/on this page selected/)).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("labels a lower bound without presenting it as the exact total", () => {
    render(
      <SelectAllBanner
        {...defaultProps}
        totalMatching={26}
        totalMatchingIsLowerBound
      />,
    );

    expect(
      screen.getByRole("button", {
        name: "Select all matching traces (≥26)",
      }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: "Select all 26 traces matching your filter",
      }),
    ).not.toBeInTheDocument();
  });

  it("hides the banner when all exact matching rows are already on the current page", () => {
    render(
      <SelectAllBanner
        {...defaultProps}
        visibleCount={13}
        pageRowCount={14}
        hasMore={false}
        totalMatching={14}
      />,
    );

    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("keeps the banner visible when hasMore is true even if pageRowCount matches totalMatching", () => {
    render(
      <SelectAllBanner
        {...defaultProps}
        visibleCount={25}
        pageRowCount={25}
        hasMore
        totalMatching={25}
      />,
    );

    expect(
      screen.getByRole("button", {
        name: "Select all 25 traces matching your filter",
      }),
    ).toBeInTheDocument();
  });

  it("keeps the banner visible for a lower-bound total even when equal to pageRowCount", () => {
    render(
      <SelectAllBanner
        {...defaultProps}
        visibleCount={14}
        pageRowCount={14}
        totalMatching={14}
        totalMatchingIsLowerBound
      />,
    );

    expect(
      screen.getByRole("button", {
        name: "Select all matching traces (≥14)",
      }),
    ).toBeInTheDocument();
  });
});
