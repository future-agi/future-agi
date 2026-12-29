import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import TextCellSheet from "../TextCellSheet";

const renderSheet = (onCellValueChanged) =>
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <TextCellSheet
        open
        params={{
          value: "Where is my order?",
          colDef: { headerName: "Question" },
        }}
        onClose={vi.fn()}
        onCellValueChanged={onCellValueChanged}
      />
    </ThemeProvider>,
  );

afterEach(cleanup);

describe("phone text sheet save parameters", () => {
  it("passes the cell value to the save callback as its previous value", () => {
    const onCellValueChanged = vi.fn();
    renderSheet(onCellValueChanged);

    const field = screen.getByRole("textbox", { name: "Question" });
    fireEvent.change(field, { target: { value: "Filled question on row 1" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onCellValueChanged).toHaveBeenCalledWith(
      expect.objectContaining({
        oldValue: "Where is my order?",
        newValue: "Filled question on row 1",
      }),
    );
  });
});
