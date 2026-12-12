import { expect } from "vitest";

import { CELL_PADDING_PX, minimumWidth } from "../../components/__tests__/gridFit";

// The longer half of the widest ruled event time, "Nov 30, 2025," over
// "11:59 PM" (the whole text is 133 px at Inter 400 12 px, 134 in gridFit's
// CELL_TEXT_PX). Not browser-measured: about 6.05 px a character over the
// 13 characters, rounded up.
export const EVENT_TIME_HALF_PX = 79;

/**
 * A grid column that shows an event time keeps the whole ruled text on screen:
 * room for the longer half and the cell's padding, and a cell that breaks the
 * text over two lines (balanced) instead of cutting it with an ellipsis.
 */
export function expectEventTimeColumn(col, label = col?.headerName) {
  expect(col, `${label} column`).toBeTruthy();
  expect(minimumWidth(col), `${label} minimum width`).toBeGreaterThanOrEqual(
    EVENT_TIME_HALF_PX + CELL_PADDING_PX,
  );
  expect(col.cellStyle, `${label} cell style`).toMatchObject({
    whiteSpace: "normal",
    textWrap: "balance",
  });
}
