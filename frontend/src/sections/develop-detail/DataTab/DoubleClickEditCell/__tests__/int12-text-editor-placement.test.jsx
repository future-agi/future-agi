// The grid's text cell editor at 1440: it names the cell it edits ("Row 3 ·
// question") in its label and a caption, keeps to its column's width, shows
// the same Tab hint as the phone sheet, and opens upward on a cell near the
// grid's bottom edge so it never covers the footer below the grid.
import { afterEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/dom";
import TextCellEditor from "../TextCellEditor";

const rect = (top, height, left = 0, width = 240) => ({
  top,
  bottom: top + height,
  height,
  left,
  right: left + width,
  width,
  x: left,
  y: top,
  toJSON: () => ({}),
});

const column = (name, width = 240, editable = true) => ({
  colId: name,
  getActualWidth: () => width,
  getColDef: () => ({
    headerName: name,
    cellEditor: "TextCellEditor",
    editable,
  }),
});

const mount = ({
  order = 2,
  columnName = "question",
  width = 240,
  columns,
  cellTop = 200,
  viewportBottom = 760,
  editorHeight = 110,
} = {}) => {
  const viewport = document.createElement("div");
  viewport.className = "ag-body-viewport";
  const cell = document.createElement("div");
  viewport.appendChild(cell);
  document.body.appendChild(viewport);
  viewport.getBoundingClientRect = () => rect(100, viewportBottom - 100);
  cell.getBoundingClientRect = () => rect(cellTop, 36);

  const col = column(columnName, width);
  const all = columns ?? [col];
  const api = {
    stopEditing: vi.fn(),
    getAllDisplayedColumns: () => all.map((c) => (c === "self" ? col : c)),
    getCellValue: () => "",
  };
  const editor = new TextCellEditor();
  editor.init({
    value: "",
    api,
    column: col,
    colDef: col.getColDef(),
    data: { order, row_id: `r${order}` },
    node: { rowIndex: order },
    eGridCell: cell,
  });
  const gui = editor.getGui();
  document.body.appendChild(gui);
  // The popup is placed over the cell (top edge on the cell's top edge),
  // pushed by whatever transform the editor applied.
  gui.getBoundingClientRect = () => {
    const shift = Number(/-?\d+(\.\d+)?/.exec(gui.style.transform)?.[0] ?? 0);
    return rect(cellTop + shift, editorHeight);
  };
  editor.afterGuiAttached();
  return { gui, editor };
};

afterEach(() => {
  document.body.innerHTML = "";
});

describe("Text cell editor names its cell and stays in place", () => {
  it("is labelled and captioned with its row and column", () => {
    mount({ order: 2, columnName: "question" });
    expect(screen.getByRole("textbox")).toHaveAttribute(
      "aria-label",
      "Row 3 · question",
    );
    expect(screen.getByText("Row 3 · question")).toBeVisible();
  });

  it("keeps to its column's width", () => {
    const { gui } = mount({ width: 240 });
    expect(gui.style.width).toBe("240px");
  });

  it("shows the phone's Tab hint when the row has a next text cell", () => {
    const next = column("expected_answer");
    mount({ columns: ["self", next] });
    expect(screen.getByText("Tab saves and opens the next cell")).toBeVisible();
  });

  it("shows the Tab hint for the row's last text cell", () => {
    mount({ columns: ["self"] });
    expect(screen.getByText("Tab saves and closes")).toBeVisible();
  });

  it("opens upward on a cell whose editor would pass the grid's bottom edge", () => {
    const { gui } = mount({ cellTop: 720, viewportBottom: 760 });
    const box = gui.getBoundingClientRect();
    expect(box.bottom).toBeLessThanOrEqual(756);
    expect(gui).toHaveAttribute("data-placement", "above");
  });

  it("opens over the cell as before when there is room below", () => {
    const { gui } = mount({ cellTop: 200, viewportBottom: 760 });
    expect(gui.getBoundingClientRect().top).toBe(200);
    expect(gui).not.toHaveAttribute("data-placement", "above");
  });
});
