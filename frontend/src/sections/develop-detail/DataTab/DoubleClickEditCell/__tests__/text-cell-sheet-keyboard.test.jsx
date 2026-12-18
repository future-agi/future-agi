import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AllCommunityModule, ModuleRegistry } from "ag-grid-community";
import { AgGridReact } from "ag-grid-react";
import usePhone from "src/sections/common/ux/usePhone";
import { suppressGridTyping } from "src/sections/common/ux/gridKeys";
import { suppressTabAtGridEnd } from "src/sections/common/ux/gridTabEnd";
import { APP_CONSTANTS } from "src/utils/constants";
import * as editorRoute from "../mediaEditorRoute";
import TextCellEditor from "../TextCellEditor";
import TextCellSheet from "../TextCellSheet";

ModuleRegistry.registerModules([AllCommunityModule]);

// In the base worktree the row-opening callback is still inline in DevelopDataV2.
// Keep its behavior here for the RED run, rather than failing on a missing export.
const handleCellKeyDown = Reflect.has(editorRoute, "handleDatasetCellKeyDown")
  ? editorRoute.handleDatasetCellKeyDown
  : (e, { versioned, openRowFromGrid }) => {
      if (!versioned || e.event?.key !== "Enter") return;
      const id = e.data?.row_id;
      if (id && !e.data?.__pending) openRowFromGrid(id);
    };

const rows = [
  { row_id: "r0", question: "First question", score: 1.2 },
  { row_id: "r1", question: "Second question", score: 1.7 },
];

function Grid({ onReady, openRowFromGrid, onWrite }) {
  const phone = usePhone();
  const [params, setParams] = useState(null);
  const [rowData] = useState(() => rows.map((row) => ({ ...row })));
  const openCellEditor = (e) => {
    if (
      editorRoute.opensTextSheet(e, {
        phone,
        selectionColumnId: APP_CONSTANTS.AG_GRID_SELECTION_COLUMN,
      })
    ) {
      e.api.stopEditing(true);
      setParams({ ...e });
    }
  };
  return (
    <>
      <AgGridReact
        domLayout="autoHeight"
        rowData={rowData}
        getRowId={({ data }) => data.row_id}
        components={{ TextCellEditor }}
        columnDefs={[
          {
            field: "question",
            headerName: "question",
            dataType: "text",
            editable: true,
            cellEditor: "TextCellEditor",
            cellEditorPopup: true,
          },
          {
            field: "score",
            headerName: "score",
            dataType: "float",
            editable: true,
            cellEditor: "TextCellEditor",
            cellEditorPopup: true,
          },
        ]}
        defaultColDef={{
          suppressKeyboardEvent: (e) =>
            suppressTabAtGridEnd(e) || suppressGridTyping(e),
        }}
        stopEditingWhenCellsLoseFocus
        suppressColumnVirtualisation
        onGridReady={({ api }) => onReady(api)}
        onCellKeyDown={(e) =>
          handleCellKeyDown(e, {
            phone,
            isViewerRole: false,
            versioned: true,
            openCellEditor,
            openRowFromGrid,
          })
        }
        onCellDoubleClicked={openCellEditor}
      />
      <TextCellSheet
        open={Boolean(params)}
        params={params}
        onClose={() => setParams(null)}
        onCellValueChanged={onWrite}
      />
    </>
  );
}

Grid.propTypes = {
  onReady: PropTypes.func.isRequired,
  openRowFromGrid: PropTypes.func.isRequired,
  onWrite: PropTypes.func.isRequired,
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const cellAt = (row) =>
  document.querySelector(
    `.ag-center-cols-container [row-index="${row}"] [col-id="question"]`,
  );

async function focusQuestion(width) {
  vi.stubGlobal("matchMedia", (query) => ({
    matches: width <= Number(query.match(/max-width:\s*([\d.]+)px/)?.[1]),
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  }));
  const openRowFromGrid = vi.fn();
  const onWrite = vi.fn(({ api, node, newValue }) =>
    api.applyTransaction({ update: [{ ...node.data, question: newValue }] }),
  );
  let api;
  render(
    <Grid
      onReady={(readyApi) => {
        api = readyApi;
      }}
      openRowFromGrid={openRowFromGrid}
      onWrite={onWrite}
    />,
  );
  await waitFor(() => {
    expect(api).toBeTruthy();
    expect(cellAt(1)).toHaveTextContent("Second question");
  });
  act(() => api.setFocusedCell(0, "question"));
  fireEvent.keyDown(document.activeElement, { key: "ArrowDown" });
  expect(document.activeElement).toBe(cellAt(1));
  return { api, openRowFromGrid, onWrite };
}

it.each(["Enter", "F2"])(
  "%s opens the phone text sheet and Save restores focus",
  async (key) => {
    const focusTextarea = vi.spyOn(HTMLTextAreaElement.prototype, "focus");
    const { api, openRowFromGrid, onWrite } = await focusQuestion(390);
    fireEvent.keyDown(document.activeElement, { key });

    const field = await screen.findByRole("textbox", { name: "question" });
    expect(field).toBeVisible();
    await waitFor(() => expect(field).toHaveFocus());
    expect(field).toHaveValue("Second question");
    expect(
      focusTextarea.mock.contexts.map((element) =>
        element.getAttribute("aria-label"),
      ),
    ).not.toContain("Edit question");
    expect(screen.queryByTestId("text-cell-editor")).not.toBeInTheDocument();
    expect(openRowFromGrid).not.toHaveBeenCalled();
    expect(api.getEditingCells()).toHaveLength(0);

    fireEvent.change(field, { target: { value: "Edited question" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onWrite).toHaveBeenCalledOnce();
    await waitFor(() => expect(cellAt(1)).toHaveFocus());
    expect(cellAt(1)).toHaveTextContent("Edited question");
    expect(api.getFocusedCell()?.rowIndex).toBe(1);
    expect(api.getFocusedCell()?.column.getColId()).toBe("question");
  },
);

it("keeps the phone row and popup paths for a numeric column", async () => {
  const { openRowFromGrid } = await focusQuestion(390);
  fireEvent.keyDown(document.activeElement, { key: "ArrowRight" });
  expect(document.activeElement).toHaveAttribute("col-id", "score");

  fireEvent.keyDown(document.activeElement, { key: "Enter" });
  await waitFor(() => expect(openRowFromGrid).toHaveBeenCalledWith("r1"));
  expect(screen.queryByRole("textbox", { name: "score" })).toBeNull();

  fireEvent.keyDown(document.activeElement, { key: "F2" });
  expect(
    await screen.findByRole("textbox", { name: "Edit score" }),
  ).toHaveFocus();
  expect(screen.queryByRole("textbox", { name: "score" })).toBeNull();
});

it("F2 still opens the grid popup at desktop width", async () => {
  const { openRowFromGrid } = await focusQuestion(1440);
  fireEvent.keyDown(document.activeElement, { key: "F2" });

  expect(
    await screen.findByRole("textbox", { name: "Edit question" }),
  ).toHaveFocus();
  expect(
    screen.queryByRole("textbox", { name: "question" }),
  ).not.toBeInTheDocument();
  expect(openRowFromGrid).not.toHaveBeenCalled();
});

it("Enter still opens the row, not the sheet, at desktop width", async () => {
  const { openRowFromGrid } = await focusQuestion(1440);
  fireEvent.keyDown(document.activeElement, { key: "Enter" });

  await waitFor(() => expect(openRowFromGrid).toHaveBeenCalledWith("r1"));
  expect(
    screen.queryByRole("textbox", { name: "question" }),
  ).not.toBeInTheDocument();
  expect(screen.queryByTestId("text-cell-editor")).not.toBeInTheDocument();
});
