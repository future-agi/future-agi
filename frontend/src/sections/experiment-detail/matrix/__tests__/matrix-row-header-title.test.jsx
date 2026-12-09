// OME-146 Matrix step 02: the Matrix read sends each row's inputs as
// `values` and no `title`, so every row header showed only its label
// (`1`, `2`) with no task text. The header now names the task from the
// row's own inputs (the first non-blank input, as the row drawer does),
// and a sent `title` still wins.
import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import MatrixRowHeader, { rowTitleOf } from "../MatrixRowHeader";
import { palette } from "src/theme/palette";

const theme = createTheme({ palette: palette("light") });

const show = (row) =>
  render(
    <ThemeProvider theme={theme}>
      <MatrixRowHeader row={row} />
    </ThemeProvider>,
  );

afterEach(cleanup);

describe("Matrix row header task title", () => {
  it("shows the task text from the row inputs when no title is sent", () => {
    show({
      row_id: "row-1",
      label: "1",
      values: { question: "Approve invoice INV-1042 for Acme?", notes: "x" },
      cells: {},
    });
    const header = screen.getByRole("rowheader");
    expect(header.textContent).toContain("Approve invoice INV-1042 for Acme?");
  });

  it("skips blank and non-text inputs to find the task text", () => {
    expect(
      rowTitleOf({
        values: { a: null, b: "   ", c: [{ draft: true }], d: "Refund A-7781" },
      }),
    ).toBe("Refund A-7781");
  });

  it("puts a multi-line input on one line", () => {
    expect(rowTitleOf({ values: { q: "Line one\n  line two" } })).toBe(
      "Line one line two",
    );
  });

  it("keeps a sent title ahead of the inputs", () => {
    expect(
      rowTitleOf({ title: "Refund a damaged mixer", values: { q: "other" } }),
    ).toBe("Refund a damaged mixer");
  });

  it("falls back to a non-text input, then to nothing", () => {
    expect(rowTitleOf({ values: { n: 42 } })).toBe("42");
    expect(rowTitleOf({ values: {} })).toBe("");
    expect(rowTitleOf({})).toBe("");
  });
});
