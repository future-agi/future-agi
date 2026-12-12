import { useEffect, useState } from "react";

// Allow for the type icon, its gap and the menu only if there is also
// enough room for the start of the label. The title takes priority.
const MIN_HEADER_DETAILS_ROOM = 80;
const FULL_HEADER = { shift: 0, compact: false, style: undefined };

/** Fit the header contents to the intersection of the column and viewport. */
export function headerLabelLayout({ scrollLeft, scrollRight, left, width }) {
  if (![scrollLeft, left, width].every(Number.isFinite) || width <= 0)
    return FULL_HEADER;

  const shift = Math.min(width, Math.max(0, scrollLeft - left));
  const clippedRight =
    Number.isFinite(scrollRight) && scrollRight > scrollLeft
      ? Math.min(width - shift, Math.max(0, left + width - scrollRight))
      : 0;
  if (!shift && !clippedRight) return FULL_HEADER;

  const visibleWidth = width - shift - clippedRight;
  const compact = visibleWidth < MIN_HEADER_DETAILS_ROOM;
  const leftGutter = Math.min(compact ? 4 : 8, visibleWidth);
  const rightGutter = Math.min(2, visibleWidth - leftGutter);
  return {
    shift,
    compact,
    style: {
      paddingLeft: shift + leftGutter,
      paddingRight: clippedRight + rightGutter,
    },
  };
}

/** Keep header content inside the visible part as the grid scrolls or resizes. */
export function useStickyHeaderLabel(api, column) {
  const [layout, setLayout] = useState(FULL_HEADER);

  useEffect(() => {
    if (!api?.addEventListener || !column) return undefined;
    const update = (scrollLeft) => {
      const range = api.getHorizontalPixelRange?.();
      const start = scrollLeft ?? range?.left;
      const next = column.getPinned?.()
        ? FULL_HEADER
        : headerLabelLayout({
            scrollLeft: start,
            scrollRight: start + (range?.right - range?.left),
            left: column.getLeft?.(),
            width: column.getActualWidth?.(),
          });
      setLayout((prev) =>
        prev.shift === next.shift &&
        prev.compact === next.compact &&
        prev.style?.paddingLeft === next.style?.paddingLeft &&
        prev.style?.paddingRight === next.style?.paddingRight
          ? prev
          : next,
      );
    };
    const onScroll = (e) => {
      if (e?.direction === "horizontal") update(e.left);
    };
    const onLayout = () => update();
    const layoutEvents = [
      "columnMoved",
      "columnResized",
      "displayedColumnsChanged",
      "gridSizeChanged",
    ];
    update();
    api.addEventListener("bodyScroll", onScroll);
    layoutEvents.forEach((event) => api.addEventListener(event, onLayout));
    return () => {
      if (api.isDestroyed?.()) return;
      api.removeEventListener?.("bodyScroll", onScroll);
      layoutEvents.forEach((event) =>
        api.removeEventListener?.(event, onLayout),
      );
    };
  }, [api, column]);

  return api && column ? layout : FULL_HEADER;
}
