import { useRef } from "react";

// A double click on a step's tile: the first click opens its drawer, the
// second lands on the backdrop that just came up under it.
const SETTLE_MS = 500;

/**
 * A drawer's close handler that ignores a click on its backdrop in the
 * moment after it opened. Escape and its buttons close it at any time. The
 * component that calls it is mounted while the drawer is open.
 */
export function useSettledClose(onClose) {
  const opened = useRef(Date.now());
  if (!onClose) return undefined;
  return (event, reason) => {
    if (reason === "backdropClick" && Date.now() - opened.current < SETTLE_MS)
      return;
    onClose(event, reason);
  };
}
