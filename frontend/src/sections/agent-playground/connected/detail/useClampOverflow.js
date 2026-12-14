import { useLayoutEffect, useRef, useState } from "react";

/**
 * Whether a height-clamped element hides part of its text. Measured on the
 * element itself (scrollHeight past clientHeight), and again whenever its
 * size changes, so the "show more" button follows the real clipping at any
 * width rather than a guess from characters or line breaks. While `open`
 * the clamp is off, so the last measurement is kept.
 */
export default function useClampOverflow(content, open) {
  const ref = useRef(null);
  const [overflows, setOverflows] = useState(false);

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || open) return undefined;
    const measure = () => setOverflows(el.scrollHeight > el.clientHeight + 1);
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [content, open]);

  return [ref, overflows];
}
