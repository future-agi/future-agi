// Compact spacing: theme.spacing(n) is 70% of MUI's 8px step, snapped to the
// 2px grid, so sx={{ p: 2 }} is 12px (was 16) and gap: 1 is 6px (was 8).
// Any non-zero step stays at least 2px.

export const SPACING_UNIT = 8;
export const SPACING_SCALE = 0.7;

export function spacing(factor) {
  if (typeof factor === "string") return factor;
  const px = factor * SPACING_UNIT * SPACING_SCALE;
  if (px === 0) return 0;
  const snapped = Math.max(2, Math.round(Math.abs(px) / 2) * 2);
  return Math.sign(px) * snapped;
}
