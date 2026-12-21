// Matrix task titles come from the row's inputs across both the sticky row
// header and the cell hover card, including native snapshot envelopes keyed
// by raw column ids (A6: raw ids are never content).
import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import MatrixRowHeader, { rowTitleOf } from "../MatrixRowHeader";
import MatrixHoverCard from "../MatrixHoverCard";
import { palette } from "src/theme/palette";

const COL_ID = "3f2a9c1e-7b4d-4e8a-9f0b-1c2d3e4f5a6b";
const theme = createTheme({ palette: palette("light") });
const anchor = document.createElement("div");
document.body.appendChild(anchor);

const showHeader = (row) =>
  render(
    <ThemeProvider theme={theme}>
      <MatrixRowHeader row={row} />
    </ThemeProvider>,
  );

const showHover = (row) =>
  render(
    <ThemeProvider theme={theme}>
      <MatrixHoverCard
        anchorEl={anchor}
        open
        row={row}
        runLabel="#2"
        cell={{ pass: 1, fail: 0, scored: 1 }}
        onOpenTrajectory={() => {}}
      />
    </ThemeProvider>,
  );

afterEach(cleanup);

describe("Matrix task titles across headers and hover cards", () => {
  it("extracts task text from a wrapped snapshot row without showing raw column ids", () => {
    const row = {
      row_id: "row-1",
      label: "1",
      values: { values: { [COL_ID]: "Approve invoice INV-1042" } },
      cells: {},
    };
    expect(rowTitleOf(row)).toBe("Approve invoice INV-1042");
    showHeader(row);
    const header = screen.getByRole("rowheader");
    expect(header.textContent).toContain("Approve invoice INV-1042");
    expect(header.textContent).not.toMatch(/3f2a9c1e/i);
  });

  it("shows the row input text as the title in the cell hover card when no title is sent", () => {
    showHover({
      row_id: "row-1",
      label: "1",
      values: { question: "Approve invoice INV-1042 for Acme?" },
    });
    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).toContain("Approve invoice INV-1042 for Acme?");
  });

  it("unwraps a snapshot row in the cell hover card without showing raw column ids", () => {
    showHover({
      row_id: "row-1",
      label: "1",
      values: { values: { [COL_ID]: "Refund a damaged mixer" } },
    });
    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).toContain("Refund a damaged mixer");
    expect(dialog.textContent).not.toMatch(/3f2a9c1e/i);
  });

  it("keeps an explicit row title ahead of row inputs in the cell hover card", () => {
    showHover({
      row_id: "row-1",
      label: "1",
      title: "Explicit task title",
      values: { question: "Other text" },
    });
    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).toContain("Explicit task title");
  });
});
