import { alpha } from "@mui/material/styles";
import { seriesColor } from "src/theme/data-colors";

// The one colour of the page's drawings, strong for what the headline names
// and quiet for the rest; usable as an sx value. Chart colours, not the
// button colour, which is white on dark.
export const markColor = (theme) => seriesColor(theme, 0);
export const quietMarkColor = (theme) =>
  alpha(markColor(theme), theme.palette.mode === "dark" ? 0.36 : 0.28);
