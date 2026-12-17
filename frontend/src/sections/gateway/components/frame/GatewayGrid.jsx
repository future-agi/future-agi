import React, { useCallback, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import { alpha } from "@mui/material/styles";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";

import { useAgTheme } from "src/hooks/use-ag-theme";
import { AG_THEME_OVERRIDES } from "src/theme/ag-theme";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

import GatewayEmptyState from "../GatewayEmptyState";
import { isQuietCell } from "./quiet-cell";
import { loadColumnState, saveColumnState } from "./column-state";
import { fromControl, opensRow } from "./grid-events";

const FILL = { height: "100%", width: "100%" };

// Grid chrome the theme does not set. A header sorted with others shows its
// arrow, not AG Grid's multi-sort index ("Access 1", "Released 2"):
// engineering detail on a landing screen. The sort itself is unchanged.
const CHROME_SX = {
  "& .ag-sort-order": { display: "none" },
  "& .ag-header-cell-resize::after": {
    opacity: 0,
    transition: "opacity 120ms ease",
  },
  "& .ag-header-cell:hover .ag-header-cell-resize::after": {
    opacity: 1,
  },
  // The design system's table mutes a value with nothing to say (0, the
  // empty mark) to the tertiary text colour, so the figures that matter
  // stand out. isQuietCell decides which.
  "& .ag-cell.gw-quiet": {
    color: (t) => t.palette.text.tertiary || t.palette.text.disabled,
  },
};

// Column events the grid or the page makes, not the user (see remember).
const NOT_THE_USER = new Set([
  "gridOptionsChanged",
  "flex",
  "gridInitializing",
]);

// No column-menu button in the header, as on Observe's grids: the headers
// stay calm and fit. The column menu (pin, autosize, Choose Columns, reset)
// is still a right click away on any header. A page can pass
// defaultColDef={{ suppressHeaderMenuButton: false }} to show it.
const DEFAULT_COL_DEF = {
  sortable: true,
  resizable: true,
  minWidth: 80,
  flex: 1,
  suppressHeaderMenuButton: true,
  cellClassRules: { "gw-quiet": isQuietCell },
};

const widthOf = (columns) =>
  columns.reduce((sum, column) => sum + (column.getActualWidth?.() || 0), 0);

// Whether the grid's centre columns run past the right edge of what is on
// screen (AG Grid's api: the scrolled pixel range against the columns' widths).
export function hasMoreRight(api) {
  const range = api?.getHorizontalPixelRange?.();
  const columns = api?.getDisplayedCenterColumns?.();
  if (!range || !Array.isArray(columns)) return false;
  return widthOf(columns) - range.right > 1;
}

// The width of the columns pinned right (AG Grid's api), 0 with none.
export function pinnedRightWidth(api) {
  const columns = api?.getDisplayedRightColumns?.();
  return Array.isArray(columns) ? widthOf(columns) : 0;
}

// The right-edge shade of a grid that scrolls sideways (scrollCue): most
// systems hide the scrollbar until hover, so the shade says more columns lie
// to the right. It lets clicks through and clears at the end of the scroll.
// With scrollCueAtPinned it sits at the left edge of the columns pinned
// right instead, where the hidden columns are, not over the pinned ones. It
// moves by the pinned columns' widths only, with no room for a vertical
// scrollbar of the grid's own: for a grid that grows to its rows.
const MORE_RIGHT_SX = {
  position: "absolute",
  top: 1,
  right: 1,
  bottom: 1,
  width: 24,
  zIndex: 2,
  pointerEvents: "none",
  background: (theme) =>
    `linear-gradient(to right, transparent, ${alpha(theme.palette.grey[500], 0.28)})`,
};

// A gateway table: AG Grid on the Future AGI theme (theme/ag-theme.js, grey
// header row as on Observe and Datasets, light and dark). Columns sort and
// resize; with `stateKey` the user's column order, widths, visibility and
// sort are remembered in this browser, so each person shapes the one view
// like a spreadsheet. With no rows (and not loading) it shows the one
// EmptyState instead of an empty grid. A grid that opens a row (onRowClicked)
// opens it from the keyboard too: its cells take focus (Tab reaches the rows,
// the arrow keys move between them) and Enter or Space opens the focused row.
// A grid that opens no row can pass suppressCellFocus={false} for the same
// focus, so the arrow keys reach columns past its right edge.
export default function GatewayGrid({
  rowData,
  columnDefs,
  loading = false,
  emptyState = undefined,
  stateKey = undefined,
  defaultColDef = undefined,
  height = undefined,
  onGridReady = undefined,
  onRowClicked = undefined,
  onCellKeyDown = undefined,
  scrollCue = false,
  scrollCueAtPinned = false,
  ...gridProps
}) {
  // The product's table sizes (src/theme/sizes.js): 32 px header, 36 px
  // row, unless the page asks for another (a two-line row). The theme gets
  // the same heights, so plain-text cells sit on the row's centre line
  // instead of at its top.
  const rowHeight = gridProps.rowHeight ?? ROW_HEIGHT.default;
  const headerHeight = gridProps.headerHeight ?? TABLE_HEADER_HEIGHT.default;
  const baseTheme = useAgTheme();
  const theme = useMemo(
    () =>
      baseTheme.withParams({
        ...AG_THEME_OVERRIDES.noHeaderBorder,
        // No column borders in the design system's table, a pinned
        // column's edge included.
        pinnedColumnBorder: false,
        rowHeight,
        headerHeight,
      }),
    [baseTheme, rowHeight, headerHeight],
  );
  const [moreRight, setMoreRight] = useState(false);
  const [pinnedRight, setPinnedRight] = useState(0);
  const colDef = useMemo(
    () => ({ ...DEFAULT_COL_DEF, ...defaultColDef }),
    [defaultColDef],
  );

  const handleGridReady = useCallback(
    (event) => {
      const saved = loadColumnState(stateKey);
      if (saved) event.api.applyColumnState({ state: saved, applyOrder: true });
      onGridReady?.(event);
    },
    [onGridReady, stateKey],
  );

  // AG Grid reports a row click even when it landed on a button, link, menu
  // or input inside the row; those are the control's, not the row's.
  const handleRowClicked = useCallback(
    (event) => {
      if (!onRowClicked || fromControl(event)) return;
      onRowClicked(event);
    },
    [onRowClicked],
  );

  const handleCellKeyDown = useCallback(
    (event) => {
      onCellKeyDown?.(event);
      if (!onRowClicked || !opensRow(event)) return;
      // Space would scroll the page; here it opens the row.
      event.event.preventDefault?.();
      handleRowClicked(event);
    },
    [handleRowClicked, onCellKeyDown, onRowClicked],
  );

  // Only what the user shapes is kept. A change the page makes through its
  // column defs (AG Grid 35 reports it as "gridOptionsChanged", for example
  // Sessions hiding an empty Name) is not saved, nor are the widths the grid
  // sets itself when it lays out flex columns ("flex", on first render and
  // on every width change): either would stick as if the user had chosen
  // it, and keep a page's default sort or columns from ever changing.
  const remember = useCallback(
    (event) => {
      if (!stateKey || event.finished === false) return;
      if (NOT_THE_USER.has(event.source)) return;
      saveColumnState(stateKey, event.api.getColumnState());
    },
    [stateKey],
  );

  if (
    !loading &&
    Array.isArray(rowData) &&
    rowData.length === 0 &&
    emptyState
  ) {
    return <GatewayEmptyState {...emptyState} />;
  }

  // With scrollCue, the events that move or resize the columns also re-check
  // the right edge, after the page's own handler for the same event (a grid
  // without it gets its props exactly as before).
  const track = (handler) => (event) => {
    handler?.(event);
    setMoreRight(hasMoreRight(event.api));
    if (scrollCueAtPinned) setPinnedRight(pinnedRightWidth(event.api));
  };
  const cueEvents = scrollCue
    ? {
        onBodyScroll: track(gridProps.onBodyScroll),
        onGridSizeChanged: track(gridProps.onGridSizeChanged),
        onFirstDataRendered: track(gridProps.onFirstDataRendered),
        onDisplayedColumnsChanged: track(gridProps.onDisplayedColumnsChanged),
        onColumnResized: track(gridProps.onColumnResized || remember),
      }
    : null;

  return (
    <Box
      data-testid="gateway-grid"
      sx={{
        ...CHROME_SX,
        // A fixed height, or (none given) fill the rest of the page frame.
        ...(height === undefined
          ? { flex: "1 1 0", minHeight: 240, width: "100%" }
          : { flex: "0 0 auto", height, width: "100%" }),
        ...(scrollCue && { position: "relative" }),
      }}
    >
      <AgGridReact
        theme={theme}
        containerStyle={FILL}
        rowData={rowData}
        columnDefs={columnDefs}
        defaultColDef={colDef}
        loading={loading}
        headerHeight={headerHeight}
        rowHeight={rowHeight}
        tooltipShowDelay={400}
        suppressCellFocus={!onRowClicked}
        onGridReady={handleGridReady}
        onRowClicked={onRowClicked ? handleRowClicked : undefined}
        onCellKeyDown={
          onRowClicked || onCellKeyDown ? handleCellKeyDown : undefined
        }
        onColumnResized={remember}
        onColumnMoved={remember}
        onColumnVisible={remember}
        onSortChanged={remember}
        {...gridProps}
        {...cueEvents}
      />
      {scrollCue && moreRight && (
        <Box
          aria-hidden
          data-testid="gateway-grid-more-right"
          sx={{ ...MORE_RIGHT_SX, right: MORE_RIGHT_SX.right + pinnedRight }}
        />
      )}
    </Box>
  );
}

GatewayGrid.propTypes = {
  rowData: PropTypes.array,
  columnDefs: PropTypes.array.isRequired,
  loading: PropTypes.bool,
  emptyState: PropTypes.object,
  stateKey: PropTypes.string,
  defaultColDef: PropTypes.object,
  height: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  onGridReady: PropTypes.func,
  onRowClicked: PropTypes.func,
  onCellKeyDown: PropTypes.func,
  scrollCue: PropTypes.bool,
  scrollCueAtPinned: PropTypes.bool,
};
