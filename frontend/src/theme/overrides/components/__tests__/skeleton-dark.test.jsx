import React from "react";
import { describe, expect, it } from "vitest";
import { render } from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { Skeleton } from "@mui/material";
import { palette } from "../../../palette";
import { typography } from "../../../typography";
import { customShadows } from "../../../custom-shadows";
import { dsShape } from "../../../ds-tokens";
import { componentsOverrides } from "../../index";

const channels = (css) => css.match(/\d+(\.\d+)?/g).map(Number);
const lum = ([r, g, b]) => {
  const f = (v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
};

describe("skeleton on the dark surface", () => {
  it("stands out from the paper by at least 1.25:1", () => {
    const theme = createTheme({
      palette: palette("dark"),
      typography,
      customShadows: customShadows("dark"),
      shape: dsShape,
    });
    theme.components = componentsOverrides(theme);
    const { container } = render(
      <ThemeProvider theme={theme}>
        <Skeleton variant="rectangular" width={40} height={10} />
      </ThemeProvider>,
    );
    const bg = channels(getComputedStyle(container.firstChild).backgroundColor);
    const paper = channels(
      theme.palette.background.paper.startsWith("#")
        ? `rgb(${[1, 3, 5]
            .map((i) =>
              parseInt(theme.palette.background.paper.slice(i, i + 2), 16),
            )
            .join(",")})`
        : theme.palette.background.paper,
    );
    const [hi, lo] = [lum(bg), lum(paper)].sort((a, b) => b - a);
    expect((hi + 0.05) / (lo + 0.05)).toBeGreaterThanOrEqual(1.25);
  });
});
