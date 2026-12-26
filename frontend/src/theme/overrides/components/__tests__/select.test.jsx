import { FormControl, InputLabel } from "@mui/material";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { palette } from "src/theme/palette";
import { select } from "../select";

const makeTheme = (mode) => {
  const base = createTheme({ palette: palette(mode) });
  return createTheme(base, { components: select(base) });
};

const renderLabelStyle = (mode, variant) => {
  const theme = makeTheme(mode);
  const text = `${mode}-${variant}`;
  render(
    <ThemeProvider theme={theme}>
      <FormControl variant={variant} focused>
        <InputLabel shrink>{text}</InputLabel>
      </FormControl>
    </ThemeProvider>,
  );
  return getComputedStyle(screen.getByText(text));
};

describe("select theme override", () => {
  it("targets only non-outlined focused labels so outlined labels do not shift", () => {
    // jsdom can't rank padding by specificity against MuiInputLabel's padding: 0,
    // so check borderColor from the same rule to confirm selector scoping.
    expect(renderLabelStyle("light", "filled").borderColor).not.toBe("");
    expect(renderLabelStyle("light", "outlined").borderColor).toBe("");
  });

  it("keeps focused select label background transparent in both light and dark mode", () => {
    for (const mode of ["light", "dark"]) {
      const base = createTheme({ palette: palette(mode) });
      const rule =
        select(base).MuiFormControl.styleOverrides.root[".MuiFormLabel-root"][
          "&.MuiInputLabel-shrink.Mui-focused:not(.MuiInputLabel-outlined)"
        ];
      expect(rule.backgroundColor).toBe("transparent");

      for (const variant of ["filled", "standard", "outlined"]) {
        const bg = renderLabelStyle(mode, variant).backgroundColor;
        expect(["", "transparent", "rgba(0, 0, 0, 0)"]).toContain(bg);
      }
    }
  });
});
