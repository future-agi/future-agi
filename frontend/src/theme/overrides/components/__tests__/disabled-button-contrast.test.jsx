import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import Button from "@mui/material/Button";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { customShadows } from "src/theme/custom-shadows";
import { dsShape } from "src/theme/ds-tokens";
import { componentsOverrides } from "../../index";

const channel = (v) => {
  const c = v / 255;
  return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
};
const parse = (css) => {
  if (css.startsWith("#")) {
    return css
      .slice(1)
      .match(/../g)
      .map((h) => parseInt(h, 16));
  }
  return css
    .match(/\d+(\.\d+)?/g)
    .slice(0, 3)
    .map(Number);
};
const lum = (css) => {
  const [r, g, b] = parse(css);
  return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
};
const contrast = (a, b) => {
  const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};

describe.each(["light", "dark"])("a disabled button in %s", (mode) => {
  const theme = createTheme({
    palette: palette(mode),
    typography,
    customShadows: customShadows(mode),
    shape: dsShape,
  });
  theme.components = componentsOverrides(theme);

  it.each(["outlined", "contained"])(
    "keeps its %s label readable on the disabled surface (4:1)",
    (variant) => {
      render(
        <ThemeProvider theme={theme}>
          <Button disabled variant={variant}>
            Test on this row
          </Button>
        </ThemeProvider>,
      );
      const style = getComputedStyle(screen.getByRole("button"));
      expect(style.color).not.toBe("");
      expect(
        contrast(style.color, theme.palette.action.disabledBackground),
      ).toBeGreaterThanOrEqual(4);
    },
  );
});
