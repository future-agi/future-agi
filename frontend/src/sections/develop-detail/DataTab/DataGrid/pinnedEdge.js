import { alpha } from "@mui/material/styles";

/** The frozen (pinned-left) parts of an AG Grid, header to footer. */
export const PINNED_EDGE_SELECTOR = [
  ".ag-pinned-left-header",
  ".ag-pinned-left-cols-container",
  ".ag-pinned-left-floating-top",
  ".ag-pinned-left-floating-bottom",
]
  .map((c) => `& ${c}:not(.ag-hidden)`)
  .join(", ");

/**
 * The dataset grid's pinned Row column ends at a divider line with a soft
 * shadow painted over the cells scrolled under it, so at 390 px a cell
 * passing behind it reads as scrolled, not as clipped text beside it.
 * Theme tokens, so the edge holds in dark mode.
 */
export const pinnedEdgeSx = {
  [PINNED_EDGE_SELECTOR]: {
    position: "relative",
    zIndex: 1,
    borderRight: (theme) => `2px solid ${theme.palette.divider}`,
    boxShadow: (theme) =>
      `4px 0 8px -4px ${alpha(
        theme.palette.common.black,
        theme.palette.mode === "dark" ? 0.6 : 0.16,
      )}`,
  },
};
