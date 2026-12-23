import { alpha, type SxProps, type Theme } from "@mui/material/styles";
import { TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { FIXED_WIDTHS } from "./scenarioColumnWidths";

export const HEAD_OFFSET = TABLE_HEADER_HEIGHT.default;

// The left edge of the pinned number column: past the checkboxes, if shown.
export const numberLeft = (locked: boolean) =>
  locked ? 0 : FIXED_WIDTHS.select;

export const rightPinnedEdgeSx = {
  boxShadow: (theme: Theme) =>
    `-1px 0 0 ${theme.palette.divider}, -8px 0 10px -6px ${alpha(
      theme.palette.common.black,
      0.1,
    )}`,
};
export const leftPinnedEdgeSx = {
  boxShadow: (theme: Theme) => `1px 0 0 ${theme.palette.divider}`,
};
export const pinnedBodyCellSx = {
  position: "sticky",
  zIndex: 1,
  bgcolor: "background.paper",
  transition: "background-image 120ms ease",
  ".MuiTableRow-hover:hover &": {
    backgroundImage: (theme: Theme) =>
      `linear-gradient(${theme.palette.action.hover}, ${theme.palette.action.hover})`,
  },
} satisfies SxProps<Theme>;

export const selectableCheckboxSx = { p: 0 };
