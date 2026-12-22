// An imported session id stays readable and copyable in a narrow compact
// cell: the full id is the tooltip name and a Copy button copies it whole.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../useDataGridView", () => ({
  useDataGridView: () => ({ density: "compact" }),
}));
vi.mock("src/sections/common/Values/gridTyped", () => ({
  default: () => null,
}));

import CellChrome from "../CellChrome";

const theme = createTheme({ palette: palette("light") });
const ID = "sess-checkout-0042";

const renderCell = (columnName, value) =>
  render(
    <ThemeProvider theme={theme}>
      <CellChrome
        datasetId="ds-1"
        rowId="r-1"
        columnId="c-1"
        columnName={columnName}
        value={value}
        cell={{ dataType: "text", originType: "OTHERS", status: "Completed" }}
      >
        <span>classic</span>
      </CellChrome>
    </ThemeProvider>,
  );

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("session id cell in a narrow compact grid", () => {
  it("holds the full id as the tooltip name", () => {
    renderCell("session_id", ID);
    expect(screen.getByLabelText(ID)).toBeInTheDocument();
  });

  it("copies the full id from a Copy session_id button", async () => {
    const writeText = vi.fn().mockResolvedValue();
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    renderCell("session_id", ID);
    fireEvent.click(screen.getByRole("button", { name: "Copy session_id" }));
    await vi.waitFor(() => expect(writeText).toHaveBeenCalledWith(ID));
  });

  it("adds no copy button to a plain text column", () => {
    renderCell("notes", "hello");
    expect(screen.queryByRole("button", { name: /^Copy/ })).toBeNull();
  });
});
