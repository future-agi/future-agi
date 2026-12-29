import { useLayoutEffect, useRef, useState } from "react";

/**
 * The height that lets an element reach the bottom of the window from where
 * it actually starts — so a header or chart above it can change height
 * without pushing what's at its bottom (pagination) off screen.
 * Opt in to observing preceding content when layout above the grid can shift.
 * Returns null until measured; pair it with a CSS fallback.
 */
export default function useFitHeight(
  ref,
  { gap = 16, min = 320, observeAbove = false } = {},
) {
  const [height, setHeight] = useState(null);
  const lastHeight = useRef(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const fitHeight = () => {
      const top = el.getBoundingClientRect().top;
      const nextHeight = Math.max(
        min,
        Math.round(window.innerHeight - top - gap),
      );
      if (nextHeight === lastHeight.current) return;
      lastHeight.current = nextHeight;
      setHeight(nextHeight);
    };
    fitHeight();
    window.addEventListener("resize", fitHeight);
    const ro =
      typeof ResizeObserver !== "undefined"
        ? new ResizeObserver(fitHeight)
        : null;
    /* A chart above can load later and move the element down without
       resizing its own parent, so watch every box around it: any of them
       changing size can shift where it starts. */
    for (
      let node = el.parentElement;
      ro && node && node !== document.documentElement;
      node = node.parentElement
    ) {
      ro.observe(node);
    }
    let mo;
    let frame = null;
    if (observeAbove) {
      const boundary = el.closest("main, body");
      let watchedAbove = new Set();
      let aboveDirty = false;
      const watchAbove = () => {
        if (!ro) return;
        const preceding = new Set();
        // The scroll pane can move when a header or notice grows above it.
        for (
          let child = el;
          child !== boundary && child.parentElement;
          child = child.parentElement
        ) {
          for (
            let sibling = child.previousElementSibling;
            sibling;
            sibling = sibling.previousElementSibling
          ) {
            preceding.add(sibling);
            if (!watchedAbove.has(sibling)) {
              ro.observe(sibling, { box: "border-box" });
            }
          }
        }
        for (const sibling of watchedAbove) {
          if (!preceding.has(sibling)) ro.unobserve(sibling);
        }
        watchedAbove = preceding;
      };
      watchAbove();
      if (boundary && typeof MutationObserver !== "undefined") {
        // Content edits above the grid can move it without resizing a watched box.
        // Also handle child changes on its ancestors to refresh the sibling chain.
        mo = new MutationObserver((records) => {
          aboveDirty ||= records.some(
            ({ type, target }) =>
              type === "childList" && target !== el && target.contains(el),
          );
          if (
            frame !== null ||
            (!aboveDirty &&
              !records.some(({ target }) => {
                const position = el.compareDocumentPosition(target);
                return (
                  !(position & Node.DOCUMENT_POSITION_DISCONNECTED) &&
                  (position & Node.DOCUMENT_POSITION_PRECEDING) !== 0
                );
              }))
          ) {
            return;
          }
          frame = requestAnimationFrame(() => {
            frame = null;
            if (aboveDirty) {
              aboveDirty = false;
              watchAbove();
            }
            fitHeight();
          });
        });
        mo.observe(boundary, {
          childList: true,
          characterData: true,
          subtree: true,
        });
      }
    }
    return () => {
      window.removeEventListener("resize", fitHeight);
      ro?.disconnect();
      mo?.disconnect();
      if (frame !== null) cancelAnimationFrame(frame);
    };
  }, [ref, gap, min, observeAbove]);
  return height;
}
