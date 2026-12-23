// The setup letter's colours, shared by the grid headers and the row drawer:
// a 14% tint of the column colour behind the letter. In light mode the letter
// is the colour darkened 40% so it reads at 4.5:1 or more at 10–11px; in dark
// mode the colour itself already does.
import { alpha, darken } from "@mui/material/styles";
import { getUniqueColorPalette } from "src/utils/utils";

export const LIGHT_LETTER_DARKEN = 0.4;

/** sx colour props for the letter at `paletteIndex` (A → 0). */
export function letterBadgeSx(paletteIndex) {
  const tag = getUniqueColorPalette(paletteIndex ?? 0)?.tagBackground;
  if (!tag) return { bgcolor: "action.hover", color: "text.secondary" };
  return {
    bgcolor: alpha(tag, 0.14),
    color: (theme) =>
      theme.palette.mode === "light" ? darken(tag, LIGHT_LETTER_DARKEN) : tag,
  };
}
