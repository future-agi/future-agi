import { primaryFont } from "src/theme/typography";

export const MAX_KEY_NAME_WIDTH = 360;
const CELL_PADDING = 28;

// Measure the loaded rows, not just the visible cells in the virtualized grids.
export function keyNameColumnWidth(
  rows,
  { minWidth, maxWidth = MAX_KEY_NAME_WIDTH, fontSize, includeAccess = false },
) {
  if (!rows.length || minWidth === maxWidth) return minWidth;
  const context =
    typeof CanvasRenderingContext2D !== "undefined"
      ? document.createElement("canvas").getContext("2d")
      : null;
  if (!context) return minWidth;

  context.font = `11px ${primaryFont}`;
  // The outlined chip adds 8 px of margin, 22 px of padding and 2 px of border.
  const chipWidth = includeAccess
    ? context.measureText("Read-only").width + 32
    : 0;
  context.font = `${fontSize}px ${primaryFont}`;

  let width = minWidth;
  for (const row of rows) {
    const textWidth = context.measureText(row.key_name ?? "").width;
    const accessWidth = row.scope === "observe:read" ? chipWidth : 0;
    width = Math.max(width, textWidth + accessWidth + CELL_PADDING);
    if (width >= maxWidth) return maxWidth;
  }
  return Math.ceil(width);
}
