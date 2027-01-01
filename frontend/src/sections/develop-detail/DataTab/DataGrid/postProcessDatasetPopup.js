import { postProcessPopup } from "../common";

const guardedEditors = new WeakSet();
const VIEWPORT_MARGIN = 16;

export function clampPopupToViewport(popup) {
  if (!popup || typeof window === "undefined") return;
  const rect = popup.getBoundingClientRect?.();
  if (!rect || (!rect.width && !rect.height)) return;
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  if (vw <= 0 || vh <= 0) return;

  const maxLeft = Math.max(VIEWPORT_MARGIN, vw - rect.width - VIEWPORT_MARGIN);
  if (rect.right > vw - VIEWPORT_MARGIN || rect.left < VIEWPORT_MARGIN) {
    const targetLeft = Math.min(Math.max(rect.left, VIEWPORT_MARGIN), maxLeft);
    const currentLeft = Number.parseFloat(popup.style.left);
    const nextLeft = Number.isFinite(currentLeft)
      ? currentLeft + (targetLeft - rect.left)
      : targetLeft;
    popup.style.left = `${Math.max(VIEWPORT_MARGIN, Math.round(nextLeft))}px`;
  }

  const maxTop = Math.max(VIEWPORT_MARGIN, vh - rect.height - VIEWPORT_MARGIN);
  if (rect.bottom > vh - VIEWPORT_MARGIN || rect.top < VIEWPORT_MARGIN) {
    const targetTop = Math.min(Math.max(rect.top, VIEWPORT_MARGIN), maxTop);
    const currentTop = Number.parseFloat(popup.style.top);
    const nextTop = Number.isFinite(currentTop)
      ? currentTop + (targetTop - rect.top)
      : targetTop;
    popup.style.top = `${Math.max(VIEWPORT_MARGIN, Math.round(nextTop))}px`;
  }
}

/** Cancel before AG Grid's popup-close listener can take the commit path. */
export function postProcessDatasetPopup(params) {
  if (params.type !== "popupCellEditor") {
    postProcessPopup(params);
    return;
  }
  const popup = params.ePopup;
  clampPopupToViewport(popup);
  if (typeof window !== "undefined" && window.requestAnimationFrame) {
    window.requestAnimationFrame(() => clampPopupToViewport(popup));
  }
  // AG can reposition the same popup and call this hook again. The listener
  // lives on the editor element, so it is collected when that popup is removed.
  if (guardedEditors.has(popup)) return;
  guardedEditors.add(popup);
  popup.addEventListener(
    "keydown",
    (event) => {
      if (event.key !== "Escape") return;
      // AG Grid 35 defers its normal Escape cancel, but closes popups in the
      // same event. A close/blur may otherwise emit a real cell-value write.
      // Capture runs first, including for popups portalled to document.body.
      event.preventDefault();
      event.stopPropagation();
      params.api.stopEditing(true);
    },
    true,
  );
}
