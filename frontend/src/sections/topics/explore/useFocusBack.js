import { useEffect, useLayoutEffect, useRef } from "react";

// The session screen lies over the page and is gone once it is closed, also by
// Back, so its drawer can't give the focus back: whoever opened it does.

const holder = () => {
  const at = document.activeElement;
  return at && at !== document.body ? at : null;
};

/** Gives an element the focus, if it is still on the page; whether it has it. */
export function focusAgain(element) {
  if (!element?.isConnected) return false;
  element.focus?.({ preventScroll: true });
  return document.activeElement === element;
}

/**
 * For as long as something lies over the page. `opening` is another value
 * whenever the page opens something there; `giveBack(from)` is called once it
 * is gone and nothing else took the focus, with what had it at that opening.
 */
export default function useFocusBack(opening, giveBack) {
  const from = useRef(null);
  const give = useRef(giveBack);
  give.current = giveBack;
  // Before the screen takes the focus.
  useLayoutEffect(() => {
    from.current = holder();
  }, [opening]);
  useEffect(
    () => () => {
      setTimeout(() => {
        if (!holder()) give.current(from.current);
      });
    },
    [],
  );
}
