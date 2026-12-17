// Closing the Row view gives focus back to the cell you were on. At 390 px
// that column can sit half under the pinned Row column; it is scrolled into
// view first, so the focus ring and the cell start after the pinned column.
import { describe, expect, it, vi } from "vitest";
import { focusCellInView } from "../useRowNavigation";

const column = (id, pinned = null) => ({
  getColId: () => id,
  getPinned: () => pinned,
});

const gridApi = () => {
  const calls = [];
  return {
    calls,
    ensureColumnVisible: vi.fn((col, where) =>
      calls.push(["scroll", col.getColId(), where]),
    ),
    setFocusedCell: vi.fn((row, col) =>
      calls.push(["focus", row, col.getColId()]),
    ),
  };
};

describe("focusCellInView", () => {
  it("scrolls an edited column into view before focusing its cell", () => {
    const api = gridApi();
    focusCellInView(api, 3, column("col-answer"));
    expect(api.calls).toEqual([
      ["scroll", "col-answer", "auto"],
      ["focus", 3, "col-answer"],
    ]);
  });

  it("focuses a pinned column without scrolling the grid", () => {
    const api = gridApi();
    focusCellInView(api, 0, column("system:order", "left"));
    expect(api.ensureColumnVisible).not.toHaveBeenCalled();
    expect(api.setFocusedCell).toHaveBeenCalledTimes(1);
  });

  it("does nothing without a row or a column", () => {
    const api = gridApi();
    focusCellInView(api, null, column("col-answer"));
    focusCellInView(api, 2, null);
    focusCellInView(null, 2, column("col-answer"));
    expect(api.calls).toEqual([]);
  });
});
