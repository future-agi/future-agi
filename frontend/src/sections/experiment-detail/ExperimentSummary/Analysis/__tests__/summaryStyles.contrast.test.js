// The low-sample note and the in-card links read in both themes: the note has
// at least 4.5:1 contrast on the page surface, and links use the product's
// link colour (text.link), not body-text colour.
import { describe, expect, it } from "vitest";
import { createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { LINK_SX, LOW_SAMPLE_SX } from "../summaryStyles";

const toRgb = (c) => {
  if (c.startsWith("#"))
    return [1, 3, 5].map((i) => parseInt(c.slice(i, i + 2), 16));
  return c
    .match(/[\d.]+/g)
    .slice(0, 3)
    .map(Number);
};
const lum = (c) => {
  const [r, g, b] = toRgb(c).map((v) => {
    const s = v / 255;
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
const contrast = (a, b) => {
  const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};

describe.each(["light", "dark"])("%s theme", (mode) => {
  const theme = createTheme({ palette: palette(mode) });
  it("the low-sample note is at least 4.5:1 on the page surface", () => {
    const colour = LOW_SAMPLE_SX.color(theme);
    expect(
      contrast(colour, theme.palette.background.paper),
    ).toBeGreaterThanOrEqual(4.5);
  });
  it("links use the product link colour, readable on the surface", () => {
    expect(LINK_SX.color(theme)).toBe(theme.palette.text.link);
    expect(LINK_SX.textDecorationColor(theme)).toBeTruthy();
    expect(
      contrast(theme.palette.text.link, theme.palette.background.paper),
    ).toBeGreaterThanOrEqual(4.5);
  });
});
