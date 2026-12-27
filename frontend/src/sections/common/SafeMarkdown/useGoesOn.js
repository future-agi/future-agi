import { useLayoutEffect, useRef } from "react";

/** Whether a box goes on to the right of what it shows, kept as `data-more` on
 * it, and as `data-wide` whether what it holds is wider than the box, however
 * far it is scrolled: `[ref, onScroll]`. It looks again when `stamp` changes. */
export default function useGoesOn(stamp = null) {
  const ref = useRef(null);
  const look = () => {
    const el = ref.current;
    if (!el) return;
    const over = el.scrollWidth - el.clientWidth;
    el.toggleAttribute("data-more", over - el.scrollLeft > 2);
    el.toggleAttribute("data-wide", over > 2);
  };
  useLayoutEffect(() => {
    look();
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(look);
    observer.observe(el);
    return () => observer.disconnect();
  }, [stamp]);
  return [ref, look];
}
