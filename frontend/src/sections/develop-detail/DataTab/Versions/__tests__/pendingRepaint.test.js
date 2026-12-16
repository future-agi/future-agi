// Tab after committing a cell edit must move to the next cell's editor. The
// staged edit used to repaint with api.redrawRows(), which destroys the row
// elements (and the focus and navigation inside them) while the grid is still
// moving to the next cell. A staged cell edit now repaints only its own cell.
import { describe, expect, it, vi } from "vitest";
import { repaintForOps } from "../pendingRepaint";

const update = (row, col, value) => ({
  op: "update_cell",
  row_id: row,
  column_id: col,
  value,
});
const fakeApi = () => {
  const nodes = { r1: { id: "r1" }, r2: { id: "r2" } };
  return {
    redrawRows: vi.fn(),
    refreshCells: vi.fn(),
    getRowNode: vi.fn((id) => nodes[id]),
    nodes,
  };
};

describe("repaintForOps", () => {
  it("a staged cell edit refreshes that cell and redraws no rows", () => {
    const api = fakeApi();
    repaintForOps(api, [], [update("r1", "c1", "x")]);
    expect(api.redrawRows).not.toHaveBeenCalled();
    expect(api.refreshCells).toHaveBeenCalledWith({
      rowNodes: [api.nodes.r1],
      columns: ["c1"],
      force: true,
    });
  });

  it("a dropped cell edit (undo) refreshes its cell too", () => {
    const api = fakeApi();
    const op = update("r2", "c2", "y");
    repaintForOps(api, [op], []);
    expect(api.redrawRows).not.toHaveBeenCalled();
    expect(api.refreshCells).toHaveBeenCalledWith({
      rowNodes: [api.nodes.r2],
      columns: ["c2"],
      force: true,
    });
  });

  it("any other change still redraws the rows", () => {
    const api = fakeApi();
    repaintForOps(api, [], [{ op: "add_row", temp_id: "n1", cells: {} }]);
    expect(api.redrawRows).toHaveBeenCalledTimes(1);
  });
});
