// Every gateway table uses the product's table sizes (src/theme/sizes.js):
// a 32 px header and 36 px rows, or the height a page asks for, and the
// AG theme is given the same heights so plain text centres on the row.
import React, { forwardRef } from "react";
import { render } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

import { GatewayGrid } from "..";

const grid = vi.hoisted(() => ({ props: null }));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid(props, _ref) {
    grid.props = props;
    return <div data-testid="ag-grid" />;
  }),
}));

function renderGrid(props) {
  return render(
    <ThemeProvider
      theme={createTheme({ palette: palette("dark"), typography })}
    >
      <GatewayGrid
        rowData={[{ id: "r1" }]}
        columnDefs={[{ field: "id" }]}
        {...props}
      />
    </ThemeProvider>,
  );
}

describe("GatewayGrid sizes", () => {
  it("uses the product's 32 px header and 36 px row by default", () => {
    renderGrid();
    expect(grid.props.headerHeight).toBe(TABLE_HEADER_HEIGHT.default);
    expect(grid.props.rowHeight).toBe(ROW_HEIGHT.default);
    expect(TABLE_HEADER_HEIGHT.default).toBe(32);
    expect(ROW_HEIGHT.default).toBe(36);
  });

  it("keeps a page's own row height, and gives a new theme for it", () => {
    renderGrid();
    const defaultTheme = grid.props.theme;
    renderGrid({ rowHeight: ROW_HEIGHT.twoLine });
    expect(grid.props.rowHeight).toBe(48);
    expect(grid.props.theme).not.toBe(defaultTheme);
  });
});
