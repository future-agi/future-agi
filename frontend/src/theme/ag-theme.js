import { themeQuartz, iconSetMaterial } from "ag-grid-community";
import { dsPalette } from "./ds-tokens";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "./sizes";
import {
  ROW_HEIGHT as STOCK_ROW_HEIGHT,
  TABLE_HEADER_HEIGHT as STOCK_TABLE_HEADER_HEIGHT,
} from "./stock-density/sizes";

// ----------------------------------------------------------------------
// AG Grid params, derived from the Future AGI Design System palette so grids
// match MUI tables: no outer box, 12px cells, 12px/500 headers in fg.tertiary
// with no fill, border.default row lines, bg.hover / bg.selected rows,
// control.checked boxes.
// ----------------------------------------------------------------------

const FONT = "Inter, ui-sans-serif, system-ui, sans-serif";

function core(mode, { stock = false } = {}) {
  const p = dsPalette(mode);
  const dark = mode === "dark";
  return {
    p,
    base: {
      accentColor: p.border.focus,
      browserColorScheme: dark ? "dark" : "light",
      fontFamily: FONT,
      // Design system table: values 12/18 (11px compact), headers 11/500 (10px compact).
      fontSize: stock ? "12px" : "11px",
      // Cell padding at 80% of the 8px step and icons/checkboxes at 90%
      // when compact; stock leaves AG Grid defaults (spacing 8, iconSize 16).
      ...(stock ? {} : { spacing: 6, iconSize: 14 }),
      foregroundColor: p.text.primary,
      backgroundColor: p.background.paper,
      cellTextColor: p.text.secondary,
      borderColor: p.border.subtle,
      headerBackgroundColor: p.background.paper,
      headerTextColor: p.text.subtitle,
      headerFontSize: stock ? "11px" : "10px",
      headerFontWeight: 500,
      selectedRowBackgroundColor: p.action.selected,
      rowHoverColor: p.action.hover,
      // Same unchecked outline as the MUI checkbox: 3:1 on every surface.
      checkboxUncheckedBorderColor: p.action.active,
      checkboxBorderWidth: 1,
      checkboxCheckedBackgroundColor: p.control.checked,
      checkboxCheckedBorderColor: p.control.checked,
      checkboxCheckedShapeColor: p.control.onChecked,
      scrollBarColor: dark ? "rgba(255, 255, 255, 0.24)" : "#D4D4D8",
      columnBorder: false,
    },
  };
}

function gridParams(mode, options = {}) {
  const { p, base } = core(mode, options);
  const { stock = false } = options;
  return {
    ...base,
    advancedFilterBuilderColumnPillColor: p.background.muted,
    borderRadius: "6px",
    wrapperBorderRadius: 0,
    rowBorder: { width: "1px", color: p.border.default },
    headerRowBorder: { width: "1px", color: p.border.default },
    headerColumnBorder: false,
    wrapperBorder: false,
    chromeBackgroundColor: p.background.paper,
    headerHeight: stock
      ? STOCK_TABLE_HEADER_HEIGHT.default
      : TABLE_HEADER_HEIGHT.default,
    rowHeight: stock ? STOCK_ROW_HEIGHT.default : ROW_HEIGHT.default,
  };
}

function withoutGridParams(mode) {
  const { p, base } = core(mode);
  return {
    ...base,
    borderColor: "transparent",
    rowBorder: false,
    headerRowBorder: false,
    headerColumnBorder: false,
    wrapperBorder: false,
    selectCellBorder: false,
  };
}

function promptParams(mode) {
  const { p, base } = core(mode);
  return {
    ...base,
    accentColor: p.text.subtitle,
    borderColor: p.divider,
    columnBorder: true,
    headerColumnBorder: true,
    headerFontSize: 10,
    headerFontWeight: 500,
    wrapperBorderRadius: 0,
    rowHoverColor: "transparent",
    fontSize: 11,
  };
}

// ----------------------------------------------------------------------
// Reusable theme override presets (stable references for useMemo deps)
// ----------------------------------------------------------------------

export const AG_THEME_OVERRIDES = {
  noHeaderBorder: { headerColumnBorder: { width: "0px" } },
  borderless: {
    columnBorder: false,
    headerColumnBorder: { width: 0 },
    wrapperBorder: { width: 0 },
    wrapperBorderRadius: 0,
  },
  withColumnBorder: { columnBorder: true, headerColumnBorder: true },
  dataGrid: { columnBorder: true, headerColumnBorder: true, headerHeight: 28 },
  dataGridPadded: {
    columnBorder: true,
    headerColumnBorder: true,
    rowVerticalPaddingScale: 2.6,
  },
};

// ----------------------------------------------------------------------
// Mode-aware factory functions
// ----------------------------------------------------------------------

export function getAgTheme(mode, options) {
  return themeQuartz
    .withPart(iconSetMaterial)
    .withParams(gridParams(mode, options));
}

export function getAgThemeWithoutGrid(mode) {
  return themeQuartz
    .withPart(iconSetMaterial)
    .withParams(withoutGridParams(mode));
}

export function getAgThemePrompt(mode) {
  return themeQuartz.withParams(promptParams(mode));
}
