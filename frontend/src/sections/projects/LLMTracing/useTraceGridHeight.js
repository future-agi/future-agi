import { useLayoutEffect, useState } from "react";

const BOTTOM_GAP = 16;
// Keep room for the pager, the heading and a couple of rows on short screens.
const MIN_GRID_HEIGHT = 160;

export default function useTraceGridHeight(gridRef, enabled) {
  const [height, setHeight] = useState(null);

  useLayoutEffect(() => {
    const grid = gridRef.current;
    if (!grid || !enabled) return undefined;

    const main = grid.closest("main");
    let ancestors = [];
    let preceding = new Set();
    let watched = new Set();
    let frame = null;
    let chainDirty = false;

    const refit = () => {
      let bottom = window.innerHeight;
      const mainStyle = main?.clientHeight ? getComputedStyle(main) : null;
      if (
        mainStyle &&
        /^(auto|scroll|hidden|clip)$/.test(mainStyle.overflowY)
      ) {
        // The dashboard can reserve space below its content (for example,
        // for its floating action button) inside the window.
        const padding = parseFloat(mainStyle.paddingBottom) || 0;
        const mainBottom =
          main.getBoundingClientRect().top +
          main.clientTop +
          main.clientHeight -
          padding;
        bottom = Math.min(bottom, mainBottom);
      }

      // Measure the start of the grid before page scrolling. Otherwise an
      // unrelated layout update while scrolled down would grow the grid.
      const scrollOffset = ancestors.reduce(
        (total, node) => total + node.scrollTop,
        0,
      );
      const top =
        grid.getBoundingClientRect().top + scrollOffset + window.scrollY;
      setHeight(
        Math.max(MIN_GRID_HEIGHT, Math.floor(bottom - top - BOTTOM_GAP)),
      );
    };

    const observer =
      typeof ResizeObserver === "undefined" ? null : new ResizeObserver(refit);
    const canMutate = typeof MutationObserver !== "undefined";

    const schedule = () => {
      if (frame !== null) return;
      frame = window.requestAnimationFrame(() => {
        frame = null;
        if (chainDirty) {
          chainDirty = false;
          watchLayout();
        }
        refit();
      });
    };

    // A padding or margin change on content above the grid (a notice, the
    // header) moves the grid without resizing a content box we observe.
    // Above the dashboard main, a banner inserted beside an ancestor moves the
    // grid too; those ancestors are watched for added or removed children.
    const boundary = main ?? document.body;
    const siblingStyles = canMutate
      ? new MutationObserver((records) => {
          if (records.some(({ type }) => type === "childList")) {
            chainDirty = true;
          }
          schedule();
        })
      : null;

    function watchLayout() {
      const nextAncestors = [];
      const nextPreceding = new Set();
      const targets = new Set();
      for (let node = grid; node.parentElement; node = node.parentElement) {
        nextAncestors.push(node.parentElement);
        targets.add(node.parentElement);
        // The chart, toolbar and filter chips can move the grid down without
        // resizing its immediate parent, especially as lazy content loads.
        for (
          let before = node.previousElementSibling;
          before;
          before = before.previousElementSibling
        ) {
          targets.add(before);
          nextPreceding.add(before);
        }
        if (node.parentElement === document.body) break;
      }
      ancestors = nextAncestors;
      if (observer) {
        for (const node of watched) {
          if (!targets.has(node)) observer.unobserve?.(node);
        }
        for (const node of targets) {
          if (watched.has(node)) continue;
          // Padding or border growth above the grid changes only the border
          // box of a preceding sibling.
          if (nextPreceding.has(node)) {
            observer.observe(node, { box: "border-box" });
          } else {
            observer.observe(node);
          }
        }
      }
      watched = targets;
      if (siblingStyles) {
        siblingStyles.disconnect();
        nextPreceding.forEach((sibling) =>
          siblingStyles.observe(sibling, {
            attributes: true,
            attributeFilter: ["style", "class"],
          }),
        );
        nextAncestors
          .filter((ancestor) => !boundary.contains(ancestor))
          .forEach((ancestor) =>
            siblingStyles.observe(ancestor, { childList: true }),
          );
      }
      preceding = nextPreceding;
    }

    watchLayout();
    refit();
    window.addEventListener("resize", refit);

    // Content edits above the grid, or a notice inserted above the Observe
    // scroll pane, can move the grid without resizing any watched box.
    const content = canMutate
      ? new MutationObserver((records) => {
          for (const { type, target, removedNodes } of records) {
            if (
              type === "childList" &&
              target !== grid &&
              target.contains(grid)
            ) {
              chainDirty = true;
            }
            if (Array.from(removedNodes).some((node) => preceding.has(node))) {
              chainDirty = true;
            }
          }
          if (
            chainDirty ||
            records.some(({ target }) => {
              const position = grid.compareDocumentPosition(target);
              return (
                !(position & Node.DOCUMENT_POSITION_DISCONNECTED) &&
                (position & Node.DOCUMENT_POSITION_PRECEDING) !== 0 &&
                !(position & Node.DOCUMENT_POSITION_CONTAINS)
              );
            })
          ) {
            schedule();
          }
        })
      : null;
    content?.observe(boundary, {
      childList: true,
      characterData: true,
      subtree: true,
    });

    return () => {
      observer?.disconnect();
      siblingStyles?.disconnect();
      content?.disconnect();
      window.removeEventListener("resize", refit);
      if (frame !== null) window.cancelAnimationFrame(frame);
    };
  }, [gridRef, enabled]);

  return height;
}
