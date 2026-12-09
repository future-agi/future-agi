import React from "react";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import { GatewayStatusChip } from "..";

function chipColor(tone, mode = "light") {
  const theme = createTheme({ palette: palette(mode), typography });
  render(
    <ThemeProvider theme={theme}>
      <GatewayStatusChip tone={tone} label={`chip-${tone}-${mode}`} />
    </ThemeProvider>,
  );
  // The status badge draws its label in a span. jsdom ignores selector
  // specificity, so read the colour the badge sets on its label span from
  // the stylesheet rather than from the computed style.
  const badge = screen.getByText(`chip-${tone}-${mode}`).parentElement;
  const cls = [...badge.classList].find((c) => c.startsWith("css-"));
  const rule = [...document.styleSheets]
    .flatMap((sheet) => [...sheet.cssRules])
    .find((r) => r.selectorText === `.${cls} .MuiTypography-root`);
  return {
    color: rule ? rule.style.color : window.getComputedStyle(badge).color,
    theme,
  };
}

// The neutral chip ("Not enforced on this gateway",
// "Warns", "Needs a gateway plugin") was #9c9c9c on #f6f6f8, 2.54:1. The
// Future AGI status chip's opt-in neutralTextColor (TH-4088, used on Observe)
// draws it in text.secondary instead.
describe("GatewayStatusChip contrast", () => {
  it("neutral tone passes neutralTextColor: text.secondary, light and dark", () => {
    for (const mode of ["light", "dark"]) {
      const { color, theme } = chipColor("neutral", mode);
      expect(color.toLowerCase()).toBe(
        theme.palette.text.secondary.toLowerCase(),
      );
    }
  });

  it("leaves the other tones on the shared status colours", () => {
    const { color, theme } = chipColor("healthy");
    expect(color.toLowerCase()).not.toBe(
      theme.palette.text.secondary.toLowerCase(),
    );
  });
});
