import { useEffect, useRef, useState } from "react";

/**
 * Room to keep under the last row of a scrolling drawer body so a sticky
 * footer never covers it: the footer's height plus 16 px. Before the footer
 * is measured, 16 px.
 */
export const footerClearance = (footerHeight) => {
  const h = Number.isFinite(footerHeight) ? Math.max(0, footerHeight) : 0;
  return Math.round(h) + 16;
};

/**
 * Measures the footer and the refusal line above its buttons (either can grow
 * or appear) and returns [ref for the footer, ref for the refusal line, px of
 * clearance for the body].
 */
export function useFooterClearance() {
  const footerRef = useRef(null);
  const refusalRef = useRef(null);
  const [height, setHeight] = useState(0);
  useEffect(() => {
    const read = () => {
      const heights = [footerRef.current, refusalRef.current].map((el) =>
        el ? el.getBoundingClientRect().height : 0,
      );
      setHeight(heights[0] + heights[1]);
    };
    read();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(read);
    [footerRef.current, refusalRef.current].forEach(
      (el) => el && observer.observe(el),
    );
    return () => observer.disconnect();
  });
  return [footerRef, refusalRef, footerClearance(height)];
}
