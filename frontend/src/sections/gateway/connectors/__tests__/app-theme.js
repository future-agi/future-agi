import { createTheme } from "@mui/material/styles";

import { palette } from "src/theme/palette";
import { shadows } from "src/theme/shadows";
import { typography } from "src/theme/typography";
import { customShadows } from "src/theme/custom-shadows";
import { componentsOverrides } from "src/theme/overrides";

// The theme the app builds (theme/index.jsx): the design-system palette and
// every component override, so chip and link styles are the shipped ones.
export function appTheme(mode = "light") {
  const theme = createTheme({
    palette: palette(mode),
    customShadows: customShadows(mode),
    shadows: shadows(mode),
    typography,
  });
  theme.components = componentsOverrides(theme);
  return theme;
}

// A colour as jsdom reports it, so "#B8AFFF" and "rgb(184, 175, 255)"
// compare equal.
export function resolvedColour(colour) {
  const probe = document.createElement("span");
  probe.style.color = colour;
  document.body.appendChild(probe);
  const value = getComputedStyle(probe).color;
  probe.remove();
  return value;
}
