// Below md the app shows its 48 px top bar (OmegaMobileBar, at the theme's
// appBar layer; the older header sits one above it). A right-side drawer that
// lives under the shell's layers from md up covers that bar on phones and
// tablets, so its title and Close stay in view. The phone layer stays under
// MUI's drawer and modal layers, so pickers, menus and dialogs opened from the
// drawer still show on top.

/**
 * A right drawer's z-index per breakpoint: above the app's top bars below md,
 * `wide` (its current layer) from md up.
 */
export function rightDrawerLayer(theme, wide) {
  return { xs: theme.zIndex.appBar + 2, md: wide };
}

/**
 * A right drawer paper's width per breakpoint: the whole screen on phones,
 * so its left edge (title, fields) never sits off screen and it is never a
 * sliver, and `wide` (its current width) from sm up. Leave `wide` out for a
 * drawer that sizes to its content from sm up.
 */
export function rightDrawerPaperWidth(wide = "auto") {
  return { xs: "100vw", sm: wide };
}

/**
 * Root `sx` for a right drawer whose paper sizes to its content (a form or
 * panel as wide as min(…, 100vw)). On a phone the paper is never wider than
 * the screen and drops its 1px left border, which would otherwise make it
 * one pixel wider than the screen and start it at x=-1; the sheet starts at
 * the screen's left edge, so the border is not needed there. From sm up
 * nothing changes: no max width and the 1px border. Set on the Drawer
 * itself so it also wins over the theme's border for temporary drawers.
 */
export const RIGHT_DRAWER_CONTENT_FITS_PHONE = {
  "& .MuiDrawer-paper": {
    maxWidth: { xs: "100vw", sm: "none" },
    borderLeftWidth: { xs: 0, sm: "1px" },
  },
};

/**
 * The least height a phone sheet keeps when a host's floor pushes it down:
 * its own Back bar, the row's header, the tabs and a few lines of the body.
 */
export const PHONE_SHEET_MIN_HEIGHT = 320;

/**
 * Where a phone sheet (an open row that fills the screen) starts, in px from
 * the viewport top. With no floor it covers the whole screen. A host whose
 * page heading must stay readable and clickable while the row is open (Back,
 * the title and an in-flow status line) passes that heading's bottom as
 * `floor`; the sheet then starts there and keeps the rest of the screen.
 * It never starts so low that it is shorter than PHONE_SHEET_MIN_HEIGHT.
 */
export function phoneSheetTop(floor, viewportHeight) {
  if (!Number.isFinite(floor) || floor <= 0) return 0;
  const room = Number.isFinite(viewportHeight)
    ? viewportHeight - PHONE_SHEET_MIN_HEIGHT
    : 0;
  return Math.max(0, Math.min(Math.round(floor), room));
}
