import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { getColDefCol } from "src/utils/ag-grid-coldef";
import {
  Box,
  Button,
  Drawer,
  IconButton,
  InputBase,
  Stack,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import Iconify from "src/components/iconify";

const MIN_SHEET_HEIGHT = 176;
const ROW_GAP = 8;

const reserveGridRoom = (grid, row) => {
  const body = row?.isConnected && row.closest(".ag-body-viewport");
  if (!grid || !body) return undefined;

  const visibleBottom =
    grid.ownerDocument.documentElement.clientHeight -
    MIN_SHEET_HEIGHT -
    ROW_GAP;
  const { bottom, height } = row.getBoundingClientRect();
  if (
    bottom <= visibleBottom ||
    body.getBoundingClientRect().top + height > visibleBottom
  )
    return undefined;

  // Near the last rows the scroll range can run out. Temporarily shorten
  // the grid beneath the sheet so those rows can still scroll above it.
  const previous = grid.style.maxHeight;
  grid.style.maxHeight = `${visibleBottom - grid.getBoundingClientRect().top}px`;
  return () => {
    grid.style.maxHeight = previous;
  };
};

const revealColumn = (api, column, grid) => {
  if (!column || column.isPinned?.() || !api || api.isDestroyed?.()) return;
  // Align even a wide column's leading edge on the scrollable side of Row.
  api.ensureColumnVisible(column, "start");
  if (!grid?.isConnected) return;

  // If the scrollbar or header still owns the current scroll gesture, AG
  // Grid can move the body without updating its other scroll viewports.
  const { left } = api.getHorizontalPixelRange();
  const viewports = grid.querySelectorAll(
    ".ag-header-viewport, .ag-body-horizontal-scroll-viewport, " +
      ".ag-floating-top-viewport, .ag-floating-bottom-viewport, " +
      ".ag-sticky-top-viewport, .ag-sticky-bottom-viewport",
  );
  for (const viewport of viewports) {
    if (viewport.scrollLeft !== left) viewport.scrollLeft = left;
  }
};

// Hand keyboard focus back to the grid cell the sheet was opened from, in the
// grid's own focus model, so the arrow keys carry on from that cell. The
// sheet's field held focus meanwhile, and the element focused before it
// opened may be gone. If a save removed the row, the nearest row in the same
// column takes focus. While the server-side grid is still loading rows (a
// reload), it waits for them rather than taking a loading row for a gap.
const MAX_LOAD_WAITS = 5;
const focusGridCell = (cell, waits = 0) => {
  const { api, node, column, rowIndex, rowPinned, sheet } = cell;
  if (!api?.setFocusedCell || api.isDestroyed?.() || !column) return;
  let index = null;
  if (rowPinned) {
    index = rowIndex;
  } else {
    const current = node?.id != null ? api.getRowNode(node.id) : node;
    if (Number.isInteger(current?.rowIndex) && current.rowIndex >= 0) {
      index = current.rowIndex;
    } else {
      const count = api.getDisplayedRowCount();
      if (count > 0 && Number.isInteger(rowIndex))
        index = Math.min(Math.max(rowIndex, 0), count - 1);
    }
    if (
      (index == null || api.getDisplayedRowAtIndex(index)?.stub) &&
      waits < MAX_LOAD_WAITS
    ) {
      const retry = () => {
        api.removeEventListener("modelUpdated", retry);
        // Leave focus alone if the user has moved on in the meantime.
        const active = sheet?.ownerDocument.activeElement;
        if (
          active &&
          active !== active.ownerDocument.body &&
          !sheet?.contains(active)
        )
          return;
        focusGridCell(cell, waits + 1);
      };
      api.addEventListener("modelUpdated", retry);
      return;
    }
  }
  if (!Number.isInteger(index) || index < 0) return;
  if (!rowPinned) api.ensureIndexVisible(index);
  api.ensureColumnVisible(column);
  api.setFocusedCell(index, column, rowPinned ?? null);
};

/**
 * A text cell on a phone: a bottom sheet with the column name as its title,
 * the full value, Cancel and Save (the grid's popup editor does not fit at
 * 390 px).
 */
const TextCellSheet = ({ open, params, onClose, onCellValueChanged }) => {
  const [text, setText] = useState("");
  const [rowBottom, setRowBottom] = useState(null);
  const gridRef = useRef(null);
  const cellRef = useRef(null);
  const sheetRef = useRef(null);
  const { api, node, column, event } = params || {};
  const title =
    params?.colDef?.headerName ||
    getColDefCol(params?.colDef)?.name ||
    "Edit value";

  useEffect(() => {
    if (open) setText(params?.value == null ? "" : String(params.value));
  }, [open, params?.value]);

  useLayoutEffect(() => {
    if (!open) return;
    const row = event?.target?.closest?.(".ag-row");
    const grid = row?.closest(".ag-root-wrapper");
    gridRef.current = grid;
    cellRef.current = {
      api,
      node,
      column,
      rowIndex: node?.rowIndex,
      rowPinned: node?.rowPinned,
    };
    const canRevealRow =
      api &&
      !api.isDestroyed?.() &&
      Number.isInteger(node?.rowIndex) &&
      node.rowIndex >= 0 &&
      !node.rowPinned;
    const win = grid?.ownerDocument.defaultView;
    let restoreGridHeight;
    let frame;
    const findRow = () =>
      (canRevealRow &&
        grid?.querySelector(
          `.ag-center-cols-container .ag-row[row-index="${node.rowIndex}"]`,
        )) ||
      row;
    // Lay the row out above the sheet now, and again whenever the screen
    // height changes (an on-screen keyboard opening or closing).
    const layoutRow = () => {
      restoreGridHeight?.();
      restoreGridHeight = undefined;
      if (canRevealRow && !api.isDestroyed?.()) {
        api.ensureIndexVisible(node.rowIndex, "top");
        restoreGridHeight = reserveGridRoom(grid, findRow());
        if (restoreGridHeight) api.ensureIndexVisible(node.rowIndex, "top");
      }
      const current = findRow();
      setRowBottom(
        current?.isConnected
          ? Math.ceil(current.getBoundingClientRect().bottom)
          : null,
      );
    };
    const schedule = () => {
      win.cancelAnimationFrame(frame);
      frame = win.requestAnimationFrame(layoutRow);
    };
    layoutRow();
    revealColumn(api, column, grid);
    win?.addEventListener("resize", schedule);
    return () => {
      win?.removeEventListener("resize", schedule);
      win?.cancelAnimationFrame(frame);
      restoreGridHeight?.();
      gridRef.current = null;
    };
  }, [open, api, node, column, event]);

  // Every way out (Save, Cancel, Close, Escape, a tap outside) returns
  // focus to the cell once the sheet has let go of it.
  const close = () => {
    const cell = cellRef.current;
    onClose();
    if (!cell) return;
    const win = gridRef.current?.ownerDocument.defaultView ?? window;
    win.setTimeout(
      () => focusGridCell({ ...cell, sheet: sheetRef.current }),
      0,
    );
  };

  const save = () => {
    if (text !== (params?.value == null ? "" : String(params.value))) {
      const nextParams = { ...params, newValue: text };
      Object.defineProperty(nextParams, "oldValue", {
        value: params?.value,
        enumerable: false,
      });
      onCellValueChanged(nextParams);
    }
    revealColumn(api, column, gridRef.current);
    close();
  };

  return (
    <Drawer
      anchor="bottom"
      open={open}
      onClose={close}
      // The cell, not the element focused when the sheet opened (it may be
      // gone by now), takes focus back: see close().
      disableRestoreFocus
      BackdropProps={{
        sx: (theme) => ({
          backgroundColor: alpha(theme.palette.grey[900], 0.24),
        }),
      }}
      PaperProps={{
        ref: sheetRef,
        sx: {
          // A short grid may not be able to scroll the row all the way to
          // the top. Use the space below it while keeping the editor usable.
          maxHeight:
            rowBottom == null
              ? "45dvh"
              : `max(${MIN_SHEET_HEIGHT}px, min(45dvh, calc(100dvh - ${rowBottom + ROW_GAP}px)))`,
          borderTopLeftRadius: 16,
          borderTopRightRadius: 16,
        },
      }}
    >
      <Stack sx={{ p: 2, gap: 1.5, minHeight: 0 }}>
        <Stack
          direction="row"
          alignItems="center"
          gap={1}
          sx={{ flexShrink: 0 }}
        >
          <Typography
            typography="m2"
            fontWeight="fontWeightBold"
            noWrap
            sx={{ flex: 1, minWidth: 0 }}
          >
            {title}
          </Typography>
          <IconButton onClick={close} aria-label="Close">
            <Iconify icon="solar:close-circle-linear" />
          </IconButton>
        </Stack>
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            p: 1,
            minHeight: 36,
            overflowY: "auto",
          }}
        >
          <InputBase
            multiline
            fullWidth
            autoFocus
            minRows={4}
            value={text}
            onChange={(e) => setText(e.target.value)}
            inputProps={{
              "aria-label": title,
              maxLength: 100000,
            }}
            sx={{ typography: "s1", "& textarea": { resize: "none" } }}
          />
        </Box>
        <Stack direction="row" gap={1} sx={{ flexShrink: 0 }}>
          <Button fullWidth variant="outlined" color="inherit" onClick={close}>
            Cancel
          </Button>
          <Button fullWidth variant="contained" color="primary" onClick={save}>
            Save
          </Button>
        </Stack>
      </Stack>
    </Drawer>
  );
};

TextCellSheet.propTypes = {
  open: PropTypes.bool,
  params: PropTypes.object,
  onClose: PropTypes.func,
  onCellValueChanged: PropTypes.func,
};

export default TextCellSheet;
