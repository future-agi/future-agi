import { useCallback, useLayoutEffect, useRef, useState } from "react";

// The phone status counts rows loaded into the preview separately from
// rows that match the filters.

const rowsWord = (count) => (count === 1 ? "row" : "rows");

function matchText(total, totalIsLowerBound) {
  const verb = total === 1 ? "matches" : "match";
  return `${totalIsLowerBound ? "at least " : ""}${total.toLocaleString()} ${rowsWord(total)} ${verb} your filters`;
}

const allLoaded = ({ loaded, total, totalIsLowerBound }) =>
  !totalIsLowerBound && (total == null || total <= loaded);

// "5 rows loaded · 1,200 rows match your filters", or only the match count
// when every matching row is loaded.
export function previewMatchCountText({ loaded, total, totalIsLowerBound }) {
  const matching = total ?? loaded;
  if (allLoaded({ loaded, total: matching, totalIsLowerBound })) {
    return matchText(loaded, false);
  }
  return `${loaded.toLocaleString()} ${rowsWord(loaded)} loaded · ${matchText(matching, totalIsLowerBound)}`;
}

// On phones the status appears in Task settings while Matching row is
// hidden. Group picking keeps its example caption and estimate in the
// Matching row pane rather than repeating them in this line.
export function narrowPreviewStatus(
  project,
  { previewStatus, rowCount, matchingTotal, matchingTotalIsLowerBound },
  { sampling = false } = {},
) {
  if (!project) return "";
  if (previewStatus === "loading") return "Preview: finding a row…";
  if (previewStatus === "found" && sampling) return "";
  if (previewStatus === "found") {
    return previewMatchCountText({
      loaded: rowCount,
      total: matchingTotal,
      totalIsLowerBound: matchingTotalIsLowerBound === true,
    });
  }
  if (previewStatus === "partial")
    return "No matching rows found so far. Continue in Matching row.";
  if (previewStatus === "empty") return "No rows match in this time window";
  if (previewStatus === "error") return "Preview could not load";
  return "";
}

// Scroll cues occupy a sibling row, so they never cover the last visible
// field. Ignore subpixel differences at the bottom of the scroll box.
export function useMoreBelow() {
  const ref = useRef(null);
  const [moreBelow, setMoreBelow] = useState(false);
  const measure = useCallback(() => {
    const node = ref.current;
    if (node) {
      setMoreBelow(node.scrollHeight - node.clientHeight - node.scrollTop > 1);
    }
  }, []);
  useLayoutEffect(measure);
  useLayoutEffect(() => {
    const node = ref.current;
    if (!node || typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    if (node.firstElementChild) observer.observe(node.firstElementChild);
    return () => observer.disconnect();
  }, [measure]);
  return { ref, moreBelow, measure };
}

export const scrollCueSx = {
  display: "block",
  flexShrink: 0,
  borderTop: "1px solid",
  borderColor: "divider",
  textAlign: "center",
  py: 0.5,
};
