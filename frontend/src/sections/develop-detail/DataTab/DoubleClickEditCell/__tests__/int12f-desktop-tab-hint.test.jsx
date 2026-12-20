import { fireEvent, waitFor, within } from "@testing-library/dom";
import {
  AllCommunityModule,
  ModuleRegistry,
  createGrid,
} from "ag-grid-community";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { suppressTabAtGridEnd } from "src/sections/common/ux/gridTabEnd";
import TextCellEditor from "../TextCellEditor";

ModuleRegistry.registerModules([AllCommunityModule]);

let host;
let api;

beforeEach(() => {
  // Supply the geometry jsdom omits; AG Grid handles editing and Tab itself.
  vi.spyOn(HTMLElement.prototype, "offsetParent", "get").mockImplementation(
    function () {
      return this.parentElement;
    },
  );
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(800);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(400);
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
    x: 0,
    y: 0,
    top: 0,
    left: 0,
    width: 800,
    height: 400,
    right: 800,
    bottom: 400,
  });
  host = document.createElement("div");
  host.style.cssText = "width:800px;height:400px";
  document.body.append(host);
  api = createGrid(host, {
    columnDefs: [
      { field: "question", cellEditor: TextCellEditor },
      { field: "priority", cellEditor: "agNumberCellEditor" },
      { field: "expected_answer", cellEditor: TextCellEditor },
      { field: "locked", editable: false },
    ],
    defaultColDef: {
      editable: true,
      cellDataType: false,
      cellEditorPopup: true,
      suppressKeyboardEvent: suppressTabAtGridEnd,
    },
    rowData: [
      { question: "one", expected_answer: "red", priority: 1 },
      { question: "two", expected_answer: "blue", priority: 2 },
    ],
    suppressColumnVirtualisation: true,
    suppressRowVirtualisation: true,
    animateRows: false,
    rowHeight: 30,
    headerHeight: 30,
    popupParent: document.body,
  });
});

afterEach(() => {
  api?.destroy();
  host?.remove();
  vi.restoreAllMocks();
});

async function checkTab({ rowIndex, colKey, hint, destination }) {
  await waitFor(() =>
    expect(
      host.querySelector(`[row-index="${rowIndex}"] [col-id="${colKey}"]`),
    ).not.toBeNull(),
  );
  api.setFocusedCell(rowIndex, colKey);
  api.startEditingCell({ rowIndex, colKey });
  const editor = await within(document.body).findByTestId("text-cell-editor");
  expect(within(editor).getByText(hint)).toBeVisible();
  fireEvent.keyDown(within(editor).getByRole("textbox"), {
    key: "Tab",
    code: "Tab",
    keyCode: 9,
    which: 9,
  });
  await waitFor(() =>
    expect(
      api.getEditingCells().map((c) => `${c.rowIndex}:${c.column.getColId()}`),
    ).toEqual(destination),
  );
}

describe("Desktop cell editor Tab hint", () => {
  it("promises the next cell when Tab wraps to the next row", async () => {
    await checkTab({
      rowIndex: 0,
      colKey: "expected_answer",
      hint: "Tab saves and opens the next cell",
      destination: ["1:question"],
    });
  });

  it("promises the next cell when the next editor is not a text editor", async () => {
    api.setColumnsVisible(["expected_answer"], false);
    await checkTab({
      rowIndex: 1,
      colKey: "question",
      hint: "Tab saves and opens the next cell",
      destination: ["1:priority"],
    });
  });

  it("promises to close at the final editable cell", async () => {
    await checkTab({
      rowIndex: 1,
      colKey: "expected_answer",
      hint: "Tab saves and closes",
      destination: [],
    });
  });
});
