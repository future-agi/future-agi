// Below 640px a switcher submenu (the workspace list) opens under its row,
// full width minus the 16 px gutters (SHELL-CONTRACT-1122 section 5). The
// row sits inside the menu's paper, which is itself 16 px in from the
// screen edge, so Popper's reference box is measured from the paper; the
// list must still land 16 px from the screen, not 16 px from the paper.
import { describe, expect, it } from "vitest";

import { narrowSubmenuOffset } from "./submenuOffset";

const anchorAt = (left) => ({
  getBoundingClientRect: () => new DOMRect(left, 120, 326, 32),
});

describe("workspace flyout at 390 keeps the 16 px gutter", () => {
  it("puts the list 16 px from the screen edge when the row sits inside the menu paper", () => {
    // The row is at x 37 on screen, 21 px into a paper that starts at x 16.
    const anchor = anchorAt(37);
    const [skidding, distance] = narrowSubmenuOffset(anchor)({
      reference: { x: 21, y: 104, width: 326, height: 32 },
    });
    // Popper places the list at the row's left plus the skidding.
    expect(37 + skidding).toBe(16);
    expect(distance).toBe(4);
  });

  it("keeps 16 px when the row is measured from the page itself", () => {
    const anchor = anchorAt(24);
    const [skidding] = narrowSubmenuOffset(anchor)({
      reference: { x: 24, y: 120, width: 326, height: 32 },
    });
    expect(24 + skidding).toBe(16);
  });
});
