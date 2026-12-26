// At 390 px the unsaved bar says which columns the edits are in, so its
// count matches what the grid shows; tapping a column scrolls to it.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";

const h = vi.hoisted(() => ({
  ensure: vi.fn(),
  names: { "col-q": "question", "col-a": "answer", "col-n": "notes" },
}));
vi.mock("src/sections/develop/realBackendCaps", () => ({
  datasetCaps: () => ({ pendingChanges: true }),
}));
vi.mock("src/utils/axios", () => ({
  default: { delete: vi.fn() },
  endpoints: { develop: { deleteColumn: () => "x" } },
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));
vi.mock("src/api/develop/dataset-versions", () => ({
  latestOf: () => ({ id: "v1", number: 4 }),
  useDatasetVersions: () => ({ data: [{ id: "v1", number: 4 }] }),
}));
vi.mock("../../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    refreshGrid: vi.fn(),
    gridApi: {
      current: {
        api: {
          getRowNode: () => null,
          getColumn: (id) => ({
            getColDef: () => ({ headerName: h.names[id] }),
          }),
          ensureColumnVisible: h.ensure,
        },
      },
    },
  }),
}));
vi.mock("../PendingChangesGate", () => ({ useOpenSaveVersion: () => vi.fn() }));
vi.mock("src/sections/common/ux/KeyHintTooltip", () => ({
  default: ({ children }) => children,
}));

import PendingChangesBar from "../PendingChangesBar";
import { useChangeSetStore } from "../changeSetStore";

const edit = (row, col) =>
  act(() =>
    useChangeSetStore.getState().addOp("d1", {
      op: "update_cell",
      row_id: row,
      column_id: col,
      value: `new ${row}${col}`,
      before: "old",
    }),
  );

const mount = () =>
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <MemoryRouter initialEntries={["/d/d1"]}>
        <Routes>
          <Route path="/d/:dataset" element={<PendingChangesBar />} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );

const original = window.matchMedia;
beforeEach(() => {
  h.ensure.mockClear();
  useChangeSetStore.setState({ sets: {} });
});
afterEach(() => {
  cleanup();
  window.matchMedia = original;
});

describe("edited columns on the unsaved bar", () => {
  it("at 390 px names the columns that were edited", () => {
    installViewport(390);
    edit("r1", "col-q");
    edit("r2", "col-q");
    edit("r1", "col-a");
    mount();
    const bar = screen.getByRole("status", { name: "Unsaved changes" });
    expect(bar).toHaveTextContent("3 unsaved changes");
    expect(bar).toHaveTextContent("2 columns edited");
    expect(screen.getByRole("button", { name: "question" })).toBeVisible();
    expect(screen.getByRole("button", { name: "answer" })).toBeVisible();
  });

  it("says one column in the singular", () => {
    installViewport(390);
    edit("r1", "col-n");
    mount();
    expect(screen.getByRole("status")).toHaveTextContent("1 column edited");
  });

  it("tapping a column scrolls the grid to it", () => {
    installViewport(390);
    edit("r1", "col-a");
    mount();
    fireEvent.click(screen.getByRole("button", { name: "answer" }));
    expect(h.ensure).toHaveBeenCalledWith("col-a");
  });

  it("shows nothing extra when no cell was edited", () => {
    installViewport(390);
    act(() =>
      useChangeSetStore
        .getState()
        .addOp("d1", { op: "add_row", temp_id: "n1", cells: {} }),
    );
    mount();
    expect(screen.getByRole("status")).not.toHaveTextContent("edited");
  });

  it("is not added to the wide bar, which already has a detail line", () => {
    installViewport(1024);
    edit("r1", "col-q");
    mount();
    expect(screen.getByRole("status")).not.toHaveTextContent("column edited");
  });
});
