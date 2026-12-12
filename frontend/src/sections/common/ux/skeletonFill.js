import { alpha } from "@mui/material/styles";

// MUI's skeleton is a faint 11% of the text colour: nearly invisible on the
// dark surface, and about as faint on white. Both modes draw it from the text
// colour: 20% of white on dark, 14% of the primary text on light.
export const SKELETON_FILL_SX = {
  bgcolor: (theme) =>
    theme.palette.mode === "dark"
      ? alpha(theme.palette.common.white, 0.2)
      : alpha(theme.palette.text.primary, 0.14),
};
