// The projects list and the loading states keep their stock sizes while the
// rest of the app uses the compact density: 8px spacing step, the previous type
// roles, and stock sizes in shared components such as DataTable.
import React from "react";
import PropTypes from "prop-types";
import { afterEach, describe, expect, it } from "vitest";
import { createTheme, useTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { cleanup, render, screen } from "src/utils/test-utils";
import DataTable from "src/components/data-table/DataTable";
import { spacing as compactSpacing } from "src/theme/spacing";
import { typography as compactTypography } from "src/theme/typography";
import DatasetListSkeleton from "src/sections/develop/DatasetListSkeleton";

import { StockDensity, stockSize, useStockDensity, withStockDensity } from "..";
import { typography as stockTypography } from "../typography";
import { ROW_HEIGHT as STOCK_ROW_HEIGHT } from "../sizes";

afterEach(cleanup);

// The app theme with the compact density (spacing step and type roles).
const appTheme = createTheme({
  palette: palette("light"),
  spacing: compactSpacing,
  typography: compactTypography,
});
const renderApp = (ui) => render(ui, { theme: appTheme });

function Probe({ label = "probe" }) {
  const theme = useTheme();
  const stock = useStockDensity();
  return (
    <span
      data-testid={label}
      data-spacing={theme.spacing(1)}
      data-s1={theme.typography.s1.fontSize}
      data-stock={String(stock)}
    />
  );
}
Probe.propTypes = { label: PropTypes.string };

describe("StockDensity", () => {
  it("the app theme is compact outside the scope", () => {
    renderApp(<Probe />);
    const el = screen.getByTestId("probe");
    expect(el.dataset.spacing).toBe(`${compactSpacing(1)}px`);
    expect(el.dataset.stock).toBe("false");
  });

  it("restores the 8px spacing step and the stock type roles inside", () => {
    renderApp(
      <StockDensity>
        <Probe />
      </StockDensity>,
    );
    const el = screen.getByTestId("probe");
    expect(el.dataset.spacing).toBe("8px");
    expect(el.dataset.s1).toBe(stockTypography.s1.fontSize);
    expect(el.dataset.s1).not.toBe(compactTypography.s1.fontSize);
    expect(el.dataset.stock).toBe("true");
  });

  it("withStockDensity wraps a component and forwards refs", () => {
    const Inner = React.forwardRef(function Inner(_props, ref) {
      return (
        <div ref={ref}>
          <Probe label="wrapped" />
        </div>
      );
    });
    const Wrapped = withStockDensity(Inner);
    const ref = React.createRef();
    renderApp(<Wrapped ref={ref} />);
    expect(screen.getByTestId("wrapped").dataset.spacing).toBe("8px");
    expect(ref.current).toBeInstanceOf(HTMLDivElement);
  });

  it("stockSize picks the stock value only inside the scope", () => {
    const pick = stockSize(12, 11);
    expect(pick({ stockDensity: true })).toBe(12);
    expect(pick({})).toBe(11);
  });

  it("a dedicated loader renders at stock density", () => {
    // The list column pads itself with px: 1: 8px at stock density (6px compact).
    renderApp(<DatasetListSkeleton bars={3} />);
    const column = screen.getByRole("status").parentElement;
    expect(getComputedStyle(column).paddingLeft).toBe("8px");
  });
});

describe("DataTable inside StockDensity", () => {
  const columns = [{ id: "name", accessorKey: "name", header: "Name" }];
  const data = [{ id: "r1", name: "first" }];
  const header = () =>
    screen.getByText("Name", { selector: ".MuiDataGrid-columnHeaderTitle" });
  const cell = () => screen.getByText("first");

  it("keeps the compact sizes outside the scope", () => {
    render(<DataTable columns={columns} data={data} rowCount={1} />);
    expect(getComputedStyle(cell().closest(".MuiDataGrid-cell")).fontSize).toBe(
      "11px",
    );
    expect(getComputedStyle(header()).lineHeight).toBe("14px");
  });

  it("keeps the stock sizes inside the scope", () => {
    render(
      <StockDensity>
        <DataTable columns={columns} data={data} rowCount={1} />
      </StockDensity>,
    );
    expect(getComputedStyle(cell().closest(".MuiDataGrid-cell")).fontSize).toBe(
      "12px",
    );
    expect(getComputedStyle(header()).lineHeight).toBe("16px");
    const row = cell().closest(".MuiDataGrid-row");
    expect(row).toBeTruthy();
    expect(STOCK_ROW_HEIGHT.default).toBeGreaterThan(0);
  });
});
