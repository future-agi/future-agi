import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cssPx, rulesOf } from "src/utils/__tests__/styleRules";
import {
  FAB_GUTTER_PX,
  FAB_GUTTER_VAR,
} from "src/sections/common/ux/useFabGutter";

import CursorGridPagination from "../CursorGridPagination";

// The Observe list's pager is the last thing in a list that ends at the bottom
// of the screen, under the fixed "Ask the AI assistant" button (FalconAIFab:
// right 12px, bottom 16px, 40x40). The walk found that button over the Next
// button: 17 of 63px at 1440 and 28 of 63px at 390.
// jsdom has no layout, so this lays the pager out by hand from its own rules:
// its bottom edge on the screen's bottom edge, its 32px items sitting on its
// bottom padding, Next as the last item before its 16px right padding.

const FAB = { right: 12, bottom: 16, size: 40 };
const NEXT_WIDTH = 63;
const ITEM_HEIGHT = 32;
const SCREENS = [
  [1440, 900],
  [768, 1024],
  [390, 844],
  [360, 780],
];

const resolveVars = (value) =>
  String(value).replace(/var\((--[\w-]+),\s*([^)]+)\)/g, (_, name, fallback) =>
    (document.body.style.getPropertyValue(name) || fallback.trim()).trim(),
  );

const intersection = (a, b) => {
  const w = Math.min(a.right, b.right) - Math.max(a.left, b.left);
  const h = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
  return w > 0 && h > 0 ? { w, h } : null;
};

const renderPager = () =>
  render(
    <CursorGridPagination
      page={2}
      pageSize={25}
      hasMore
      provenNext
      rowCount={25}
      onPageChange={vi.fn()}
      onPageSizeChange={vi.fn()}
    />,
  );

const layOut = (root, [width, height]) => {
  const rules = rulesOf(root).base;
  const padBottom = cssPx(resolveVars(rules["padding-bottom"]), width);
  const padRight = cssPx(resolveVars(rules["padding-right"]), width);
  const next = {
    right: width - padRight,
    left: width - padRight - NEXT_WIDTH,
    bottom: height - padBottom,
    top: height - padBottom - ITEM_HEIGHT,
  };
  const fab = {
    right: width - FAB.right,
    left: width - FAB.right - FAB.size,
    bottom: height - FAB.bottom,
    top: height - FAB.bottom - FAB.size,
  };
  return { next, fab, padBottom };
};

afterEach(() => {
  document.body.style.removeProperty(FAB_GUTTER_VAR);
});

describe("Observe list pager and the assistant button", () => {
  it("measures the button's footprint as the gutter it reserves", () => {
    expect(FAB_GUTTER_PX).toBe(FAB.bottom + FAB.size);
  });

  it.each(SCREENS)(
    "keeps Next clear of the assistant button at %ix%i",
    (width, height) => {
      document.body.style.setProperty(FAB_GUTTER_VAR, `${FAB_GUTTER_PX}px`);
      const root = renderPager().container.firstElementChild;
      const nextButton = screen.getByRole("button", { name: "Next page" });
      expect(root.contains(nextButton)).toBe(true);
      const { next, fab } = layOut(root, [width, height]);
      expect(intersection(next, fab)).toBeNull();
      // Back, the page numbers and the page size sit on the same line, so
      // they are at least as clear.
      expect(next.bottom).toBeLessThanOrEqual(fab.top);
    },
  );

  it("adds no space while the button is hidden", () => {
    document.body.style.setProperty(FAB_GUTTER_VAR, "0px");
    const root = renderPager().container.firstElementChild;
    expect(layOut(root, [1440, 900]).padBottom).toBe(8);
  });
});
