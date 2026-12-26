import { alpha } from "@mui/material/styles";
import { seriesColor } from "src/theme/data-colors";

// The one colour of the page's drawings, strong for what the headline names
// and quiet for the rest; usable as an sx value. Chart colours, not the
// button colour, which is white on dark. The quiet one is still 3 to 1
// against the page (WCAG 1.4.11), since a bar of it says something too.
export const markColor = (theme) => seriesColor(theme, 0);
export const quietMarkColor = (theme) =>
  alpha(markColor(theme), theme.palette.mode === "dark" ? 0.58 : 0.75);
// For what stands behind the one line to read: single days, counts.
export const faintMarkColor = (theme) =>
  alpha(markColor(theme), theme.palette.mode === "dark" ? 0.45 : 0.4);
