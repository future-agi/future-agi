import { useCallback, useLayoutEffect, useRef, useState } from "react";

// Room left under the table box for the pager row and the page's bottom gutter.
const BELOW_TABLE_PX = 88;
const PAGER_ROW_PX = 57;
const MIN_TABLE_PX = 360;

// The table box runs to the bottom of the window whatever the row count, so
// the card never hugs a few rows. Measured, because the header above it
// varies in height; re-measured on resize.
export default function useTableBoxHeight({
  bannerShown,
  pagerShown,
}: {
  bannerShown: boolean;
  pagerShown: boolean;
}) {
  const boxRef = useRef<HTMLDivElement>(null);
  const toolbarRef = useRef<HTMLDivElement>(null);
  const [measured, setMeasured] = useState<number | null>(null);
  const measure = useCallback(() => {
    const top = boxRef.current?.getBoundingClientRect().top;
    if (top == null) return;
    setMeasured(
      Math.max(MIN_TABLE_PX, window.innerHeight - top - BELOW_TABLE_PX),
    );
  }, []);
  useLayoutEffect(() => {
    measure();
    window.addEventListener("resize", measure);
    return () => window.removeEventListener("resize", measure);
  }, [measure]);
  // The toolbar wraps, and its status bar grows and shrinks with the counts,
  // so its height moves the box's top without a window resize.
  useLayoutEffect(() => {
    const toolbar = toolbarRef.current;
    if (!toolbar || typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(() => measure());
    observer.observe(toolbar);
    return () => observer.disconnect();
  }, [measure]);
  // The banner sits above the table box, so it moves the box's top.
  useLayoutEffect(() => {
    measure();
  }, [bannerShown, measure]);

  // Without a pager, the box takes the pager's room too.
  const height =
    measured == null
      ? "calc(100dvh - 400px)"
      : measured + (pagerShown ? 0 : PAGER_ROW_PX);
  return { boxRef, toolbarRef, height };
}
