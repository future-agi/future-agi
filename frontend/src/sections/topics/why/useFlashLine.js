import { useCallback, useEffect, useRef } from "react";
import { useMediaQuery } from "@mui/material";
import { useTheme } from "@mui/material/styles";

// How long a flashed line stays outlined (ms).
export const FLASH_MS = 1300;

/**
 * A function that scrolls to the node `find()` returns, moves focus to it
 * and outlines it for FLASH_MS: the example's "Changed line" and "Rubric
 * line" links. The node's own outline comes back afterwards, and on
 * unmount; a tab stop added for the focus goes once focus leaves the node,
 * so focus is not dropped to the page. Nothing happens when `find()`
 * returns null.
 */
export default function useFlashLine(find) {
  const theme = useTheme();
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const flashed = useRef(null);
  const restore = useCallback(() => {
    const current = flashed.current;
    if (!current) return;
    flashed.current = null;
    clearTimeout(current.timer);
    const { line } = current;
    line.style.outline = current.outline;
    line.style.outlineOffset = current.offset;
    delete line.dataset.flash;
    if (!current.addedTabIndex) return;
    if (line === document.activeElement) {
      line.addEventListener("blur", () => line.removeAttribute("tabindex"), {
        once: true,
      });
    } else {
      line.removeAttribute("tabindex");
    }
  }, []);
  useEffect(() => restore, [restore]);
  return useCallback(() => {
    const line = find();
    if (!line) return;
    restore();
    const addedTabIndex = !line.hasAttribute("tabindex");
    flashed.current = {
      line,
      outline: line.style.outline,
      offset: line.style.outlineOffset,
      addedTabIndex,
      timer: setTimeout(restore, FLASH_MS),
    };
    if (addedTabIndex) line.setAttribute("tabindex", "-1");
    line.dataset.flash = "true";
    line.style.outline = `2px solid ${theme.palette.primary.main}`;
    line.style.outlineOffset = "-2px";
    line.scrollIntoView?.({
      behavior: reduceMotion ? "auto" : "smooth",
      block: "center",
    });
    line.focus?.({ preventScroll: true });
  }, [find, reduceMotion, restore, theme]);
}
