import { withoutSurfaceClaim } from "src/launch/__fixtures__/withoutSurfaceClaim";
import TextCellEditor from "../DoubleClickEditCell/TextCellEditor";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import React from "react";
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import {
  AllCommunityModule,
  ModuleRegistry,
  createGrid,
} from "ag-grid-community";
import axios from "src/utils/axios";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import { getColumnConfig, onCellValueChangedWrapper } from "../common";
import { suppressTabAtGridEnd } from "src/sections/common/ux/gridTabEnd";
import { versionedCellEdit } from "../Versions/versionedCellEdit";

ModuleRegistry.registerModules([AllCommunityModule]);

const DATASET = "tab-wrap-dataset";
const R1 = "tab-row-1";
const R2 = "tab-row-2";
let api;
let host;
let pending;
const afterResponse = () => new Promise((resolve) => setTimeout(resolve, 50));

// Real AG Grid 35 with the application's column config, two rows and a
// read-only last column. Only HTTP is stubbed.
function column(id, { editable = true } = {}) {
  const config = getColumnConfig({
    eachCol: {
      id,
      name: id,
      data_type: "text",
      origin_type: "dataset",
      is_visible: true,
    },
    queryClient: { invalidateQueries: vi.fn() },
    dataset: DATASET,
    versioned: true,
  });
  const {
    valueGetter,
    valueSetter,
    cellEditor,
    cellEditorParams,
    cellEditorPopup,
  } = config;
  return {
    field: id,
    headerName: id,
    editable,
    suppressKeyboardEvent: suppressTabAtGridEnd,
    cellDataType: false,
    valueGetter,
    valueSetter,
    // This plain-JS grid has no component registry: hand it the class.
    cellEditor: cellEditor === "TextCellEditor" ? TextCellEditor : cellEditor,
    cellEditorParams,
    cellEditorPopup,
  };
}

const rowOf = (id) => ({
  row_id: id,
  first: { cell_value: `${id} first` },
  second: { cell_value: `${id} second` },
  locked: { cell_value: `${id} locked` },
});

async function mountGrid(rows = [R1, R2]) {
  host = document.createElement("div");
  host.style.cssText = "width:800px;height:400px";
  document.body.append(host);
  api = createGrid(host, {
    columnDefs: [
      column("first"),
      column("second"),
      column("locked", { editable: false }),
    ],
    rowData: rows.map(rowOf),
    getRowId: ({ data }) => data.row_id,
    onCellValueChanged: versionedCellEdit({
      datasetId: DATASET,
      fallback: onCellValueChangedWrapper(
        { invalidateQueries: vi.fn() },
        DATASET,
      ),
      mediaPending: true,
    }),
    stopEditingWhenCellsLoseFocus: true,
    suppressColumnVirtualisation: true,
    suppressRowVirtualisation: true,
    animateRows: false,
    popupParent: document.body,
    rowHeight: 30,
    headerHeight: 30,
  });
  await waitFor(() =>
    expect(
      host.querySelector(`[row-id="${rows[0]}"] [col-id="first"]`),
    ).not.toBeNull(),
  );
}

const editing = () =>
  api.getEditingCells().map((c) => `${c.rowIndex}:${c.column.getColId()}`);
const focused = () => {
  const cell = api.getFocusedCell();
  return cell ? `${cell.rowIndex}:${cell.column.getColId()}` : null;
};

// Open the editor on a cell, as a double click does (the mouse-down focuses
// the cell first), then press a key in the editor.
async function pressInEditor(rowId, colId, rowIndex, key, shiftKey = false) {
  await waitFor(() =>
    expect(
      host.querySelector(`[row-id="${rowId}"] [col-id="${colId}"]`),
    ).not.toBeNull(),
  );
  api.setFocusedCell(rowIndex, colId);
  api.startEditingCell({ rowIndex, colKey: colId });
  await waitFor(() =>
    expect(document.querySelector(".ag-popup-editor textarea")).not.toBeNull(),
  );
  const input = document.querySelector(".ag-popup-editor textarea");
  input.focus();
  if (key !== "Escape") {
    fireEvent.input(input, { target: { value: `${rowId} ${colId} edited` } });
    fireEvent.change(input, { target: { value: `${rowId} ${colId} edited` } });
  }
  fireEvent.keyDown(input, {
    key,
    code: key,
    keyCode: key === "Tab" ? 9 : 13,
    which: key === "Tab" ? 9 : 13,
    shiftKey,
  });
}

beforeEach(() => {
  render(<SnackbarProvider />);
  setLaunchOverrideForTest({
    madeReal: withoutSurfaceClaim("dataset.versions"),
  });
  setRealBackendForTests(true);
  pending = [];
  vi.spyOn(axios, "post").mockImplementation(
    () => new Promise((resolve, reject) => pending.push({ resolve, reject })),
  );
  // jsdom has no layout. Give the real grid visible cells for keyboard
  // navigation; these shims do not implement any editing behavior.
  vi.spyOn(HTMLElement.prototype, "offsetParent", "get").mockImplementation(
    function () {
      return this.parentElement;
    },
  );
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(800);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(400);
  // PopupService checks the anchor's rectangle every 200 ms and closes a
  // popup whose anchor is all zeroes (jsdom's default), even if it has focus.
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
    x: 0,
    y: 0,
    top: 0,
    left: 0,
    right: 800,
    bottom: 400,
    width: 800,
    height: 400,
    toJSON: () => ({}),
  });
});

afterEach(async () => {
  api?.destroy();
  api = undefined;
  host?.remove();
  // Drain even after an assertion fails, including requests released by a
  // predecessor, before restoring HTTP mocks or reusing this cell's queue.
  for (let index = 0; index < pending.length; index += 1) {
    pending[index].resolve({ data: {} });
    await afterResponse();
  }
  cleanup();
  setLaunchOverrideForTest(null);
  setRealBackendForTests(null);
  vi.restoreAllMocks();
});

describe("Tab in the dataset grid keeps keyboard focus in the grid", () => {
  it("Tab from the last editable cell opens the first editable cell of the next row", async () => {
    await mountGrid();
    await pressInEditor(R1, "second", 0, "Tab");
    await waitFor(() => expect(editing()).toEqual(["1:first"]));
    expect(focused()).toBe("1:first");
  });

  it("Shift+Tab from the first editable cell opens the last editable cell of the previous row", async () => {
    await mountGrid();
    await pressInEditor(R2, "first", 1, "Tab", true);
    await waitFor(() => expect(editing()).toEqual(["0:second"]));
    expect(focused()).toBe("0:second");
  });

  it("Tab on the very last editable cell commits and keeps focus on that cell", async () => {
    await mountGrid();
    await pressInEditor(R2, "second", 1, "Tab");
    await waitFor(() => expect(editing()).toEqual([]));
    expect(focused()).toBe("1:second");
    // Real focus, not only the grid's cursor: the cell itself holds it, so
    // the next Tab does not start from the tab guard or the status bar.
    expect(document.activeElement).toBe(
      host.querySelector(`[row-id="${R2}"] [col-id="second"]`),
    );
  });

  it("Enter still commits without opening another editor", async () => {
    await mountGrid();
    await pressInEditor(R1, "second", 0, "Enter");
    await waitFor(() => expect(editing()).toEqual([]));
    expect(focused()).toBe("0:second");
  });

  it("Escape still closes the editor on the same cell", async () => {
    await mountGrid();
    await pressInEditor(R1, "second", 0, "Escape");
    await waitFor(() => expect(editing()).toEqual([]));
    expect(focused()).toBe("0:second");
  });
});
