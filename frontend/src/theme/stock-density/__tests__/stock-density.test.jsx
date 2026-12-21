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
import PageHeader from "src/components/page-header/PageHeader";
import StatusBadge from "src/components/status-badge/StatusBadge";
import ContentSkeleton from "src/components/content-skeleton/ContentSkeleton";
import MetricStrip from "src/components/metric-strip/MetricStrip";
import TagPicker from "src/components/tag-picker/TagPicker";
import { EntryGridSkeleton } from "src/sections/omega/hub/components/EntryCard";
import {
  HubSkeletonCards,
  HubSkeletonPage,
} from "src/sections/omega/hub/components/HubStates";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { AG_THEME_OVERRIDES } from "src/theme/ag-theme";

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

  it("carries stock body1 typography to its subtree via a display: contents wrapper", () => {
    const { container } = renderApp(
      <StockDensity>
        <StockDensity>
          <span data-testid="plain-text">hello</span>
        </StockDensity>
      </StockDensity>,
    );
    const scopes = container.querySelectorAll("[data-stock-density-scope]");
    expect(scopes).toHaveLength(1);
    const scopeStyle = getComputedStyle(scopes[0]);
    expect(scopeStyle.display).toBe("contents");
    expect(scopeStyle.fontSize).toBe(stockTypography.body1.fontSize);
    expect(scopeStyle.lineHeight).toBe(stockTypography.body1.lineHeight);
  });

  it("gives useAgThemeWith dev AG Grid params inside StockDensity", () => {
    let outsideTheme;
    let insideTheme;
    function AgProbe({ onTheme }) {
      const agTheme = useAgThemeWith(AG_THEME_OVERRIDES.noHeaderBorder);
      onTheme(agTheme);
      return null;
    }
    AgProbe.propTypes = { onTheme: PropTypes.func.isRequired };

    renderApp(
      <>
        <AgProbe
          onTheme={(t) => {
            outsideTheme = t;
          }}
        />
        <StockDensity>
          <AgProbe
            onTheme={(t) => {
              insideTheme = t;
            }}
          />
        </StockDensity>
      </>,
    );

    const outsideParams = outsideTheme._getModeParams().$default;
    const insideParams = insideTheme._getModeParams().$default;
    expect(outsideParams.headerHeight).toBe(28);
    expect(outsideParams.rowHeight).toBe(32);
    expect(outsideParams.fontSize).toBe("11px");
    expect(outsideParams.headerFontSize).toBe("10px");
    expect(outsideParams.spacing).toBe(6);
    expect(outsideParams.iconSize).toBe(14);

    expect(insideParams.headerHeight).toBe(32);
    expect(insideParams.rowHeight).toBe(36);
    expect(insideParams.fontSize).toBe("12px");
    expect(insideParams.headerFontSize).toBe("11px");
    expect(insideParams.spacing).toBe(8);
    expect(insideParams.iconSize).toBe(16);
  });

  it("keeps PageHeader and StatusBadge at stock sizes inside StockDensity", () => {
    renderApp(
      <>
        <div data-testid="compact-area">
          <PageHeader
            title="Compact Title"
            description="Compact desc"
            actions={<StatusBadge status="syncing" label="Compact badge" />}
          />
        </div>
        <StockDensity>
          <div data-testid="stock-area">
            <PageHeader
              title="Stock Title"
              description="Stock desc"
              actions={<StatusBadge status="syncing" label="Stock badge" />}
            />
          </div>
        </StockDensity>
      </>,
    );

    expect(getComputedStyle(screen.getByText("Compact Title")).fontSize).toBe(
      "14px",
    );
    expect(getComputedStyle(screen.getByText("Compact Title")).lineHeight).toBe(
      "20px",
    );
    expect(getComputedStyle(screen.getByText("Compact desc")).lineHeight).toBe(
      "18px",
    );
    expect(getComputedStyle(screen.getByText("Compact badge")).fontSize).toBe(
      "11px",
    );

    expect(getComputedStyle(screen.getByText("Stock Title")).fontSize).toBe(
      "15px",
    );
    expect(getComputedStyle(screen.getByText("Stock Title")).lineHeight).toBe(
      "22px",
    );
    expect(getComputedStyle(screen.getByText("Stock desc")).fontSize).toBe(
      "12px",
    );
    expect(getComputedStyle(screen.getByText("Stock desc")).lineHeight).toBe(
      "20px",
    );
    expect(getComputedStyle(screen.getByText("Stock badge")).fontSize).toBe(
      "12px",
    );
    expect(getComputedStyle(screen.getByText("Stock badge")).lineHeight).toBe(
      "16px",
    );
  });

  it("keeps ContentSkeleton rows at stock 36px height", () => {
    renderApp(<ContentSkeleton variant="rows" rows={6} />);
    const progress = screen.getByRole("progressbar");
    const rows = progress.firstElementChild.children;
    expect(rows).toHaveLength(6);
    expect(getComputedStyle(rows[0]).height).toBe("36px");
  });

  it("keeps MetricStrip sm labels and values at stock sizes inside StockDensity", () => {
    renderApp(
      <>
        <MetricStrip
          size="sm"
          items={[{ label: "Compact Label", value: "Compact Val" }]}
        />
        <StockDensity>
          <MetricStrip
            size="sm"
            items={[{ label: "Stock Label", value: "Stock Val" }]}
          />
        </StockDensity>
      </>,
    );

    expect(getComputedStyle(screen.getByText("Compact Label")).fontSize).toBe(
      "10px",
    );
    expect(getComputedStyle(screen.getByText("Compact Label")).lineHeight).toBe(
      "14px",
    );
    expect(getComputedStyle(screen.getByText("Compact Val")).fontSize).toBe(
      "14px",
    );
    expect(getComputedStyle(screen.getByText("Compact Val")).lineHeight).toBe(
      "20px",
    );

    expect(getComputedStyle(screen.getByText("Stock Label")).fontSize).toBe(
      "11px",
    );
    expect(getComputedStyle(screen.getByText("Stock Label")).lineHeight).toBe(
      "16px",
    );
    expect(getComputedStyle(screen.getByText("Stock Val")).fontSize).toBe(
      "15px",
    );
    expect(getComputedStyle(screen.getByText("Stock Val")).lineHeight).toBe(
      "22px",
    );
  });

  it("keeps TagPicker trigger icon at 14px inside StockDensity", () => {
    renderApp(
      <>
        <div data-testid="tag-compact">
          <TagPicker variant="list" tags={["alpha"]} onChange={() => {}} />
        </div>
        <StockDensity>
          <div data-testid="tag-stock">
            <TagPicker variant="list" tags={["beta"]} onChange={() => {}} />
          </div>
        </StockDensity>
      </>,
    );

    const compactIcon = screen
      .getByTestId("tag-compact")
      .querySelector(".component-iconify");
    const stockIcon = screen
      .getByTestId("tag-stock")
      .querySelector(".component-iconify");
    expect(getComputedStyle(compactIcon).width).toBe("13px");
    expect(getComputedStyle(stockIcon).width).toBe("14px");
  });

  it("wraps Omega hub skeletons in StockDensity", () => {
    const { container } = renderApp(
      <>
        <EntryGridSkeleton count={1} />
        <HubSkeletonCards count={1} />
        <HubSkeletonPage />
      </>,
    );
    expect(container.querySelectorAll("[data-stock-density-scope]")).toHaveLength(
      3,
    );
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
