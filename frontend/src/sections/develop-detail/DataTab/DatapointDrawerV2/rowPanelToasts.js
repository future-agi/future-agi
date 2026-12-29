import { useLayoutEffect, useRef } from "react";
import { syncToastPlacement } from "src/components/snackbar/toastPlacement";

// The docked Row view floats over the grid's right side (RowView's
// ROW_OVERLAY_SX) but is neither a drawer nor a dialog, so toast placement
// (components/snackbar/toastPlacement.js) did not see it: the undo toast
// after `Add a blank row` sat bottom right, over the panel. Marking the panel
// as a custom right panel (`data-fa-overlay-panel`) moves the toast column
// left of it while there is room (and leaves it where it is otherwise).
export const ROW_PANEL_SELECTOR = '[data-testid="row-panel"]';
const OVERLAY_PANEL_ATTR = "data-fa-overlay-panel";

/** Mark every open Row panel under `root` for toast placement. */
export function markRowPanelForToasts(root) {
  if (typeof root?.querySelectorAll !== "function") return false;
  let found = false;
  root.querySelectorAll(ROW_PANEL_SELECTOR).forEach((el) => {
    found = true;
    if (!el.hasAttribute(OVERLAY_PANEL_ATTR))
      el.setAttribute(OVERLAY_PANEL_ATTR, "");
  });
  return found;
}

/**
 * Keep the Row panel inside `ref` marked: after every render, so a panel
 * that opens (or remounts) later is marked before the next placement.
 */
export function useRowPanelClearsToasts(ref) {
  const openRef = useRef(false);
  useLayoutEffect(() => {
    const hasPanel = markRowPanelForToasts(ref?.current);
    if (hasPanel !== openRef.current) {
      openRef.current = hasPanel;
      syncToastPlacement();
    }
  });
}
