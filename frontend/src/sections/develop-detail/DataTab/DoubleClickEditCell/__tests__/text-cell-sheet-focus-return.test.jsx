// At 390 px a text cell edits in a bottom sheet. When the sheet closes (Save,
// Cancel or Escape) keyboard focus goes back to the grid cell that opened it,
// in the grid's own focus model, so the arrow keys carry on from that cell.
import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AgGridReact } from "ag-grid-react";
import { AllCommunityModule, ModuleRegistry } from "ag-grid-community";
import {
  ServerSideRowModelApiModule,
  ServerSideRowModelModule,
} from "ag-grid-enterprise";
import TextCellSheet from "../TextCellSheet";
import TextCellEditor from "../TextCellEditor";

ModuleRegistry.registerModules([
  AllCommunityModule,
  ServerSideRowModelModule,
  ServerSideRowModelApiModule,
]);

const ROWS = [
  { id: "r0", question: "First" },
  { id: "r1", question: "Second" },
  { id: "r2", question: "Third" },
];

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

// A real grid wired like the dataset grid: text cells use the popup
// TextCellEditor, and on a phone a double-tap stops that editor and opens the
// sheet instead (DevelopDataV2's doubleClickCellEdit).
const Harness = ({ onReady, write, datasource }) => {
  const [params, setParams] = useState(null);
  const [rows] = useState(() => ROWS.map((r) => ({ ...r })));
  return (
    <>
      <div style={{ width: 390 }}>
        <AgGridReact
          domLayout="autoHeight"
          {...(datasource
            ? { rowModelType: "serverSide", serverSideDatasource: datasource }
            : { rowData: rows })}
          getRowId={({ data }) => data.id}
          components={{ TextCellEditor }}
          columnDefs={[
            {
              field: "question",
              headerName: "question",
              editable: true,
              cellEditor: "TextCellEditor",
              cellEditorPopup: true,
            },
            { field: "id", headerName: "id" },
          ]}
          stopEditingWhenCellsLoseFocus
          suppressColumnVirtualisation
          onGridReady={(e) => onReady(e.api)}
          onCellDoubleClicked={(e) => {
            e.api.stopEditing(true);
            setParams({ ...e });
          }}
        />
      </div>
      <TextCellSheet
        open={Boolean(params)}
        params={params}
        onClose={() => setParams(null)}
        onCellValueChanged={(p) => write(p)}
      />
    </>
  );
};

Harness.propTypes = {
  onReady: PropTypes.func.isRequired,
  write: PropTypes.func.isRequired,
  datasource: PropTypes.object,
};

const mountGrid = async (write = vi.fn(), datasource) => {
  let api;
  render(
    <Harness
      write={write}
      datasource={datasource}
      onReady={(a) => {
        api = a;
      }}
    />,
  );
  await vi.waitFor(() => {
    expect(api).toBeTruthy();
    expect(
      document.querySelectorAll(".ag-center-cols-container .ag-row"),
    ).toHaveLength(3);
  });
  return api;
};

const cellAt = (rowIndex, colId) =>
  document.querySelector(
    `.ag-center-cols-container .ag-row[row-index="${rowIndex}"] .ag-cell[col-id="${colId}"]`,
  );

// Focus the cell from the keyboard, then double-tap it. While the sheet is
// open the grid redraws its rows (a refresh, or the sheet making room for the
// row), so the cell element focused before the sheet opened is gone.
const openSheet = async (api, rowIndex) => {
  act(() => api.setFocusedCell(rowIndex, "question"));
  const cell = cellAt(rowIndex, "question");
  expect(document.activeElement).toBe(cell);
  await act(async () => {
    fireEvent.mouseDown(cell);
    fireEvent.mouseUp(cell);
    fireEvent.click(cell);
    fireEvent.dblClick(cell);
  });
  const box = await screen.findByRole("textbox", { name: "question" });
  await vi.waitFor(() => expect(document.activeElement).toBe(box));
  act(() => api.redrawRows());
  expect(cell.isConnected).toBe(false);
  return box;
};

const expectFocusOn = async (api, rowIndex) => {
  await vi.waitFor(() => {
    const focused = api.getFocusedCell();
    expect(focused?.rowIndex).toBe(rowIndex);
    expect(focused?.column.getColId()).toBe("question");
    expect(document.activeElement).not.toBe(document.body);
    expect(document.activeElement).toBe(cellAt(rowIndex, "question"));
  });
};

describe("phone text sheet hands focus back to its grid cell", () => {
  it("after Save", async () => {
    // The grid takes the saved value as a row update, as a refresh would.
    const write = vi.fn(({ api, node, newValue }) =>
      api.applyTransaction({ update: [{ ...node.data, question: newValue }] }),
    );
    const api = await mountGrid(write);
    const box = await openSheet(api, 1);

    fireEvent.change(box, { target: { value: "Second, edited" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(write).toHaveBeenCalledOnce();

    await expectFocusOn(api, 1);
    expect(cellAt(1, "question")).toHaveTextContent("Second, edited");
  });

  it("after Cancel", async () => {
    const api = await mountGrid();
    await openSheet(api, 2);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    await expectFocusOn(api, 2);
  });

  it("after Escape", async () => {
    const api = await mountGrid();
    const box = await openSheet(api, 0);
    fireEvent.keyDown(box, { key: "Escape" });

    await expectFocusOn(api, 0);
  });

  it("after the Close button", async () => {
    const api = await mountGrid();
    await openSheet(api, 1);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));

    await expectFocusOn(api, 1);
  });

  it("goes to the nearest cell in the same column when the row is gone", async () => {
    const write = vi.fn(({ api, node }) =>
      api.applyTransaction({ remove: [node.data] }),
    );
    const api = await mountGrid(write);
    const box = await openSheet(api, 2);
    fireEvent.change(box, { target: { value: "Gone" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(write).toHaveBeenCalledOnce();

    // Row 2 was the last row: row 1 is now the nearest in the column.
    await expectFocusOn(api, 1);
  });

  it("lets the arrow keys move on from the returned cell", async () => {
    const api = await mountGrid();
    await openSheet(api, 1);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await expectFocusOn(api, 1);

    await act(async () => {
      fireEvent.keyDown(document.activeElement, { key: "ArrowDown" });
    });
    await expectFocusOn(api, 2);
  });

  it("waits for a reloading server-side grid before returning focus", async () => {
    // The dataset grid loads rows from the server; a reload can be in flight
    // when the sheet closes.
    const requests = [];
    const answer = (request) =>
      act(() =>
        request.success({
          rowData: ROWS.map((r) => ({ ...r })),
          rowCount: ROWS.length,
        }),
      );
    const api = await mountGrid(vi.fn(), {
      getRows: (request) => {
        requests.push(request);
        if (requests.length === 1) answer(request);
      },
    });
    await openSheet(api, 2);

    act(() => api.refreshServerSide({ purge: true }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await act(() => new Promise((r) => setTimeout(r, 50)));
    expect(api.getFocusedCell()?.rowIndex).not.toBe(0);

    await vi.waitFor(() => expect(requests).toHaveLength(2));
    answer(requests[1]);
    await expectFocusOn(api, 2);
  });
});
