import { createContext, useContext } from "react";

/**
 * What the turns and the list of one open conversation share:
 * - `model`: readConversation's answer, for what a turn needs of the others;
 * - `wide`: two columns or one; `lang`: the conversation's language, if known;
 * - `rows`: how many lines a long message of the user keeps, by the turn's
 *   place, where the room above the reply decides that (useReaderPlace);
 * - `kept`: a Map in which a turn keeps what was unfolded in it, for as long
 *   as the conversation can be come back to;
 * - `act`: `go(index, "ask" | "reply")` goes to a turn, `toWords(id, {mouse})`
 *   to the words that carry this letter, `toClaim(id, element, {mouse})` from
 *   them back to where the letter is explained. The same object for as long
 *   as the conversation is open.
 */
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
