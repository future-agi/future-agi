import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import CustomHeader from "../custom-header";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));

// The ⋮ menu of a Sessions column header (tabs.js:286-413): sort, pin,
// size, hide and reset, through the grid's column API. On AG Grid
// Community the grid's own column menu is a filter popup these columns
// don't have (error #57), so the header draws the menu itself.

const theme = createTheme({ palette: palette("light") });
let api;
let column;

beforeEach(() => {
  api = {
    applyColumnState: vi.fn(),
    setColumnsPinned: vi.fn(),
    autoSizeColumns: vi.fn(),
    autoSizeAllColumns: vi.fn(),
    setColumnsVisible: vi.fn(),
    resetColumnState: vi.fn(),
  };
  column = {
    getColId: () => "duration",
    getColDef: () => ({ sortable: true }),
    getSort: () => null,
    getPinned: () => null,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  };
});

function show(showColumnMenu = vi.fn()) {
  render(
    <ThemeProvider theme={theme}>
      <CustomHeader
        displayName="Duration"
        column={column}
        api={api}
        showColumnMenu={showColumnMenu}
      />
    </ThemeProvider>,
  );
  return showColumnMenu;
}

const openMenu = () =>
  fireEvent.click(
    screen.getByRole("button", { name: "Show menu for Duration column" }),
  );

describe("a Sessions column's menu", () => {
  it("opens its own menu, never the grid's filter popup", () => {
    const gridMenu = show();
    openMenu();
    expect(gridMenu).not.toHaveBeenCalled();
    const names = screen
      .getAllByRole("menuitem")
      .map((item) => item.textContent);
    expect(names).toEqual([
      "Sort ascending",
      "Sort descending",
      "Clear sort",
      "Pin column",
      "Autosize this column",
      "Autosize all columns",
      "Hide column",
      "Reset columns",
    ]);
  });

  it("sorts, pins, sizes, hides and resets the column", () => {
    show();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Sort descending" }));
    expect(api.applyColumnState).toHaveBeenCalledWith({
      state: [{ colId: "duration", sort: "desc" }],
      defaultState: { sort: null },
    });
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Pin column" }));
    expect(api.setColumnsPinned).toHaveBeenCalledWith(["duration"], "left");
    openMenu();
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Autosize this column" }),
    );
    expect(api.autoSizeColumns).toHaveBeenCalledWith(["duration"]);
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Hide column" }));
    expect(api.setColumnsVisible).toHaveBeenCalledWith(["duration"], false);
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Reset columns" }));
    expect(api.resetColumnState).toHaveBeenCalled();
  });

  it("offers Clear sort only on a sorted column", () => {
    show();
    openMenu();
    expect(
      screen.getByRole("menuitem", { name: "Clear sort" }),
    ).toHaveAttribute("aria-disabled", "true");
  });

  it("routes Hide column through context.onHideColumn when provided", () => {
    const onHideColumn = vi.fn();
    render(
      <ThemeProvider theme={theme}>
        <CustomHeader
          displayName="Duration"
          column={column}
          api={api}
          context={{ onHideColumn }}
        />
      </ThemeProvider>,
    );
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Hide column" }));
    expect(onHideColumn).toHaveBeenCalledWith("duration");
    expect(api.setColumnsVisible).not.toHaveBeenCalled();
  });
});
