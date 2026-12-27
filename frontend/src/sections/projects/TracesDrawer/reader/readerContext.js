import { createContext, useContext } from "react";

/** What the parts of one open conversation share: its model, whether there
 * are two columns, and what can be done (`act`, the same object for as long
 * as the conversation is open). */
export const ReaderContext = createContext(null);
export const useReader = () => useContext(ReaderContext);

// Folded words stay in the page for the browser's own search. Where a
// browser does not know that value they are simply hidden. React writes
// `hidden` as yes or no, so the value is set on the element.
const untilFound = () =>
  typeof document !== "undefined" && "onbeforematch" in document.documentElement
    ? "until-found"
    : "";

/** Hides an element until the browser's search finds words in it. */
export const hideUntilFound = (el) => el.setAttribute("hidden", untilFound());

/** Hides the blocks a message folded (`data-hide`) below `root`, and shows
 * again those it opened. */
export function hideFolded(root) {
  if (!root) return;
  root.querySelectorAll("[data-was-folded]:not([data-hide])").forEach((el) => {
    el.removeAttribute("hidden");
    el.removeAttribute("data-was-folded");
  });
  root.querySelectorAll("[data-hide]").forEach((el) => {
    hideUntilFound(el);
    el.setAttribute("data-was-folded", "");
  });
}
