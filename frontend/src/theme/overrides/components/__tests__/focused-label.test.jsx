import React from "react";
import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { TextField } from "@mui/material";
import { palette } from "../../../palette";
import { typography } from "../../../typography";
import { customShadows } from "../../../custom-shadows";
import { dsShape } from "../../../ds-tokens";
import { componentsOverrides } from "../../index";

// The label of a focused field sits above it and has no fill of its own: a
// filled, padded label showed as a band behind the text in dark mode.
describe.each(["light", "dark"])("focused field label in %s", (mode) => {
  const theme = createTheme({
    palette: palette(mode),
    typography,
    customShadows: customShadows(mode),
    shape: dsShape,
  });
  theme.components = componentsOverrides(theme);

  const labelOf = (name) => {
    const input = screen.getByLabelText(name);
    const root = input.closest(".MuiFormControl-root");
    return root.querySelector("label");
  };
  const mount = (props = {}) =>
    render(
      <ThemeProvider theme={theme}>
        <TextField label="Message" {...props} />
      </ThemeProvider>,
    );

  it("keeps a transparent background and no padding when focused", () => {
    mount();
    const input = screen.getByLabelText("Message");
    const before = getComputedStyle(labelOf("Message"));
    const padBefore = before.padding;
    fireEvent.focus(input);
    const label = labelOf("Message");
    expect(label.className).toContain("Mui-focused");
    const style = getComputedStyle(label);
    expect(["", "transparent", "rgba(0, 0, 0, 0)"]).toContain(
      style.backgroundColor,
    );
    expect(style.padding).toBe(padBefore);
    expect(style.padding).toBe("0px");
  });

  it("does the same for a multiline field", () => {
    mount({ multiline: true, minRows: 2 });
    fireEvent.focus(screen.getByLabelText("Message"));
    const style = getComputedStyle(labelOf("Message"));
    expect(["", "transparent", "rgba(0, 0, 0, 0)"]).toContain(
      style.backgroundColor,
    );
    expect(style.padding).toBe("0px");
  });
});
