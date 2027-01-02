import React from "react";
import PropTypes from "prop-types";
import { IconButton } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { useAddColumnDrawerStore } from "src/sections/develop-detail/states";

/**
 * The `+` at the end of the Data grid header opens the Add Column drawer so
 * users can add any static or dynamic column on every dataset. A narrow last
 * column, pinned right at sm and up; the column catalog (View › Columns) does
 * not list it.
 */
export const ADD_COLUMN_COL_ID = "__add_column__";

const AddColumnHeader = ({ disabled = false, canAdd }) => (
  <CustomTooltip show title="Add column" placement="bottom" size="small">
    <span>
      <IconButton
        size="small"
        aria-label="Add column"
        data-testid="grid-add-column"
        disabled={disabled}
        onClick={(e) => {
          e.stopPropagation();
          if (disabled || (typeof canAdd === "function" && !canAdd())) return;
          useAddColumnDrawerStore.getState().setOpenAddColumnDrawer(true);
        }}
        sx={{
          border: "1px dashed",
          borderColor: "divider",
          color: "text.secondary",
          "&:hover": { color: "primary.main", borderColor: "primary.main" },
        }}
      >
        <Iconify icon="solar:add-linear" width={14} />
      </IconButton>
    </span>
  </CustomTooltip>
);

AddColumnHeader.propTypes = {
  datasetId: PropTypes.string,
  disabled: PropTypes.bool,
  canAdd: PropTypes.func,
};

// MUI `sm` (600 px). Below it (phones) the `+` column scrolls with the grid
// instead of being pinned right, so the last data column peeks at the edge
// and cues a sideways scroll. Read when the column defs are built; if the
// width can't be read, keep the pin.
const SM_UP_QUERY = "(min-width:600px)";
const pinRight = () =>
  globalThis.window?.matchMedia?.(SM_UP_QUERY)?.matches === false
    ? null
    : "right";

/** The `+` column for a dataset's grid: last, pinned right at sm and up. */
export const addColumnDef = (datasetId, options = {}) => ({
  colId: ADD_COLUMN_COL_ID,
  headerName: "",
  width: 48,
  minWidth: 48,
  maxWidth: 48,
  pinned: options.pinned !== undefined ? options.pinned : pinRight(),
  lockPinned: true,
  lockPosition: "right",
  resizable: false,
  sortable: false,
  suppressMovable: true,
  suppressHeaderMenuButton: true,
  suppressHeaderContextMenu: true,
  suppressNavigable: true,
  suppressColumnsToolPanel: true,
  headerComponent: AddColumnHeader,
  headerComponentParams: {
    datasetId,
    ...(options.disabled !== undefined && { disabled: options.disabled }),
    ...(typeof options.canAdd === "function" && { canAdd: options.canAdd }),
  },
  cellRenderer: () => null,
  cellStyle: { padding: 0 },
});

export default AddColumnHeader;
