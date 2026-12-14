import { useEffect, useRef } from "react";
import { drawSignal, SIGNAL_H, SIGNAL_W, STILL_T } from "./draw-signal";

const reducedMotion = () =>
  typeof window !== "undefined" &&
  window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

// Sizes the canvas to its box, covers it with the 1440 x 900 drawing and runs
// one rAF loop. Reduced motion gets a single still frame.
export default function useSignalCanvas(mode) {
  const ref = useRef(null);

  useEffect(() => {
    const cv = ref.current;
    if (!cv || typeof cv.getContext !== "function") return undefined;
    // jsdom (tests) has no canvas.
    if (/jsdom/i.test(navigator.userAgent)) return undefined;
    const ctx = cv.getContext("2d");
    if (!ctx) return undefined;
    let raf = 0;
    const t0 = performance.now();
    const still = reducedMotion();
    // The canvas sits inside .sg, where the design-system tokens are defined.
    const accent = getComputedStyle(cv)
      .getPropertyValue("--ds-accent-solid")
      .trim();

    const fit = () => {
      const w = cv.clientWidth || window.innerWidth;
      const h = cv.clientHeight || window.innerHeight;
      const dpr = Math.min(2, window.devicePixelRatio || 1);
      cv.width = Math.round(w * dpr);
      cv.height = Math.round(h * dpr);
      // Phones show a band of the drawing at full size, cropped around the
      // focal point; larger screens cover the frame.
      const phone = window.innerWidth <= 760;
      const s = phone ? 1 : Math.max(w / SIGNAL_W, h / SIGNAL_H);
      const ox = phone
        ? mode === "login"
          ? -860
          : -330
        : (w - SIGNAL_W * s) / 2;
      const oy = phone ? -300 : (h - SIGNAL_H * s) / 2;
      ctx.setTransform(s * dpr, 0, 0, s * dpr, ox * dpr, oy * dpr);
    };
    const frame = (now) => {
      drawSignal(ctx, mode, still ? STILL_T : now - t0, accent);
      if (!still) raf = requestAnimationFrame(frame);
    };
    const onResize = () => {
      fit();
      if (still) frame(0);
    };

    fit();
    if (still) frame(0);
    else raf = requestAnimationFrame(frame);
    window.addEventListener("resize", onResize);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("resize", onResize);
    };
  }, [mode]);

  return ref;
}
