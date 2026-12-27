import { useLayoutEffect, useRef } from "react";

/** Whether a box goes on to the right of what it shows, kept as
 * `data-more` on it: `[ref, onScroll]`. */
export default function useGoesOn() {
  const ref = useRef(null);
  const look = () => {
    const el = ref.current;
    if (!el) return;
    const more = el.scrollWidth - el.clientWidth - el.scrollLeft > 2;
    el.toggleAttribute("data-more", more);
  };
  useLayoutEffect(() => {
    look();
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(look);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  return [ref, look];
}
