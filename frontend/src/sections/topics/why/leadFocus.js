import { useEffect, useRef, useState } from "react";

// Double-clicking a change's chip in the Checked strip jumps to that
// change's row under the waterfall: the row opens, scrolls into view, takes
// the keyboard focus and is highlighted for a moment.

// How long the row the strip jumped to stays highlighted.
export const FLASH_MS = 1400;

/**
 * For one row standing for `eventIds`: `{ ref, flash }`. When `focus`
 * (`{ eventId, n }`, a new `n` per jump) names one of them, the row opens
 * with `setOpen(true)` when it is `expandable`, scrolls into view, its
 * first control takes the focus, and `flash` is true for FLASH_MS.
 */
export function useLeadFocus(focus, eventIds, setOpen, expandable) {
  const ref = useRef(null);
  const [flash, setFlash] = useState(false);
  const hit =
    Boolean(focus?.eventId) &&
    Array.isArray(eventIds) &&
    eventIds.includes(focus.eventId);
  const jump = hit ? focus.n : null;
  useEffect(() => {
    if (jump === null) return undefined;
    if (expandable) setOpen(true);
    const node = ref.current;
    node?.scrollIntoView?.({ behavior: "smooth", block: "center" });
    const control = node?.querySelector?.("button, [tabindex='0']");
    control?.focus?.({ preventScroll: true });
    setFlash(true);
    const timer = setTimeout(() => setFlash(false), FLASH_MS);
    return () => clearTimeout(timer);
  }, [jump, expandable, setOpen]);
  return { ref, flash };
}

// The highlight on a row the strip jumped to.
export const flashSx = (flash) => ({
  bgcolor: flash ? "action.selected" : "transparent",
  transition: "background-color 300ms",
});
