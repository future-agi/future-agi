// At 390 px a text cell opens as a bottom sheet instead of the grid popup:
// the column name as its title, the full value, Cancel and Save.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";
import { useEditCellStore } from "../../../states";

const h = vi.hoisted(() => ({ write: vi.fn() }));
vi.mock("../../common", () => ({ cellWriter: () => h.write }));
vi.mock("src/components/custom-audio/AudioPlayerModal", () => ({
  default: () => null,
}));

import DoubleClickEditCell from "../DoubleClickEditCell";
import { opensTextSheet } from "../mediaEditorRoute";

const LONG = "A long question that the grid would clip. ".repeat(12);
const textCell = (extra = {}) => ({
  value: LONG,
  colDef: {
    dataType: "text",
    headerName: "question",
    cellEditor: "TextCellEditor",
    editable: true,
    ...extra,
  },
  data: {},
});

const mount = (cell = textCell()) => {
  useEditCellStore.setState({ editCell: cell });
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <DoubleClickEditCell dataset="d1" />
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

const original = window.matchMedia;
beforeEach(() => h.write.mockClear());
afterEach(() => {
  cleanup();
  window.matchMedia = original;
  useEditCellStore.setState({ editCell: null });
});

describe("text cell sheet at 390 px", () => {
  it("titles the sheet with the column name", async () => {
    installViewport(390);
    mount();
    expect(await screen.findByText("question")).toBeVisible();
  });

  it("holds the full value in a field that scrolls", async () => {
    installViewport(390);
    mount();
    const box = await screen.findByRole("textbox");
    expect(box).toHaveValue(LONG);
  });

  it("Save writes the edited value and closes", async () => {
    installViewport(390);
    mount();
    const box = await screen.findByRole("textbox");
    fireEvent.change(box, { target: { value: "short" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(h.write).toHaveBeenCalledWith(
      expect.objectContaining({ newValue: "short" }),
    );
    await waitFor(() =>
      expect(useEditCellStore.getState().editCell).toBeNull(),
    );
  });

  it("Cancel closes without writing", async () => {
    installViewport(390);
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    expect(h.write).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(useEditCellStore.getState().editCell).toBeNull(),
    );
  });
});

describe("which cell opens trigger the sheet", () => {
  const event = (over = {}) => ({
    colDef: { cellEditor: "TextCellEditor", editable: true, ...over.colDef },
    column: { colId: "c1" },
    ...over,
  });

  it("opens it for an editable text cell on a phone only", () => {
    expect(opensTextSheet(event(), { phone: true })).toBe(true);
    expect(opensTextSheet(event(), { phone: false })).toBe(false);
  });

  it("leaves computed columns, read-only cells and other editors alone", () => {
    expect(
      opensTextSheet(event({ colDef: { originType: "evaluation" } }), {
        phone: true,
      }),
    ).toBe(false);
    expect(
      opensTextSheet(event({ colDef: { editable: false } }), { phone: true }),
    ).toBe(false);
    expect(
      opensTextSheet(event({ colDef: { cellEditor: "JsonCellEditor" } }), {
        phone: true,
      }),
    ).toBe(false);
  });
});
