// The Save version fields show the same brand-purple focus ring in dark as
// in light.
import React from "react";
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { TextField } from "@mui/material";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { customShadows } from "src/theme/custom-shadows";
import { componentsOverrides } from "src/theme/overrides";
import { BRAND_FOCUS_SX } from "../brandFocus";

afterEach(cleanup);

const mount = (mode) => {
  const theme = createTheme({
    palette: palette(mode),
    customShadows: customShadows(mode),
  });
  theme.components = componentsOverrides(theme);
  render(
    <ThemeProvider theme={theme}>
      <TextField
        label="Description"
        sx={BRAND_FOCUS_SX}
        inputProps={{ "aria-label": "Description" }}
      />
    </ThemeProvider>,
  );
  const input = screen.getByLabelText("Description");
  act(() => input.focus());
  return input.closest(".MuiOutlinedInput-root");
};

// jsdom resolves the cascade by order, not specificity, so the check reads the
// emitted rule: a focused outlined field gets the brand purple border in both
// themes.
const emittedCss = () =>
  [...document.querySelectorAll("style")]
    .map(
      (el) =>
        el.textContent +
        [...(el.sheet?.cssRules ?? [])].map((r) => r.cssText).join(""),
    )
    .join("\n");

describe("Save version focus ring", () => {
  it.each(["light", "dark"])("is brand purple in %s", (mode) => {
    mount(mode);
    const rule = emittedCss()
      .split("}")
      .find(
        (r) =>
          r.includes("Mui-focused") &&
          r.includes("notchedOutline") &&
          /7857fc/i.test(r),
      );
    expect(rule).toBeTruthy();
  });
});
