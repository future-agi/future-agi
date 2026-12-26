// A picker (prompt or model list) opened from the New experiment drawer is a
// sheet INSIDE it: it rises from the bottom of the drawer, as tall as its
// content, over a dimmed drawer (the experiment stays in view above it), and
// keeps its own scroll. It covers nothing outside the drawer. A click on the
// dimmed drawer, Back, Close or Escape closes it. Pickers that find no drawer
// around their anchor keep opening as popovers. Phones keep their bottom
// sheet.

import { rightDrawerLayer } from "src/utils/drawerLayer";

export const DRAWER_SELECTOR = '[data-testid="experiment-drawer"]';

// The dimmed drawer behind the sheet (the phone sheet's scrim).
const SHEET_SCRIM = "rgba(9, 9, 11, 0.4)";

/** The drawer element around `el`, or null. */
export function drawerOf(el) {
  return el?.closest?.(DRAWER_SELECTOR) ?? null;
}

/**
 * A click handler for the sheet's root: a click on the dimmed drawer (the
 * root itself, outside the sheet) calls `close`.
 */
export function closeOnScrim(close) {
  return (event) => {
    if (event.target === event.currentTarget) close?.(event);
  };
}

/** Popover props that open a Popover as a sheet in `container` (the drawer). */
export function panelPopoverProps(container) {
  return {
    container,
    anchorReference: "none",
    hideBackdrop: true,
    disableScrollLock: true,
    sx: {
      position: "absolute",
      inset: 0,
      zIndex: 3,
      borderRadius: "8px",
      bgcolor: SHEET_SCRIM,
    },
    paperSx: {
      position: "absolute",
      top: "auto",
      left: 0,
      right: 0,
      bottom: 0,
      width: "100%",
      height: "auto",
      maxWidth: "100%",
      // The drawer's title stays in view above the sheet.
      maxHeight: "calc(100% - 72px)",
      display: "flex",
      flexDirection: "column",
      borderRadius: "12px 12px 8px 8px",
      boxShadow: "none",
      border: "1px solid",
      borderColor: "divider",
      borderBottom: 0,
      overflow: "hidden",
    },
  };
}

// Below md the app shows its 48 px top bar (OmegaMobileBar, at the theme's
// appBar layer). The New experiment drawer covers it there: a full-screen
// sheet with its title and Close in view. From md up it keeps its 1099
// layer, under the shell's own layers.
export const EXPERIMENT_DRAWER_Z_WIDE = 1099;

/**
 * The New experiment drawer's root z-index, per breakpoint: above the app's
 * top bars below md, 1099 from md up. Both stay under MUI's drawer and modal
 * layers, so pickers, menus and dialogs opened from it still show on top.
 */
export function experimentDrawerLayer(theme) {
  return rightDrawerLayer(theme, EXPERIMENT_DRAWER_Z_WIDE);
}

/** Phone and tablet: a full-screen sheet with square corners. */
export const EXPERIMENT_DRAWER_RADIUS = { xs: 0, md: "8px" };
export const EXPERIMENT_DRAWER_HEIGHT = { xs: "100dvh", md: "100vh" };
