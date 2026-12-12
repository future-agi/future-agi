import { createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";
import { palette } from "src/theme/palette";
import { button } from "../button";

const rootStyle = (mode, ownerState) => {
  const theme = createTheme({ palette: palette(mode) });
  const root = button(theme).MuiButton.styleOverrides.root({ ownerState });
  return Object.assign({}, ...root.flat());
};

describe("contained buttons with the default colour (DS v0.2.5 Decision D1)", () => {
  const ownerState = { color: "inherit", variant: "contained", size: "medium" };

  it("use monochrome light surface with dark text in dark mode", () => {
    const style = rootStyle("dark", ownerState);
    expect(style.backgroundColor.toLowerCase()).toBe("#ffffff");
    expect(style.color.toLowerCase()).toBe("#27272a");
  });

  it("step to grey.400 on hover in dark mode", () => {
    const style = rootStyle("dark", ownerState);
    expect(style["&:hover"].backgroundColor.toLowerCase()).toBe("#a1a1aa");
  });

  it("use DS primary purple with white text in light mode (never charcoal)", () => {
    const style = rootStyle("light", ownerState);
    expect(style.backgroundColor.toLowerCase()).toBe("#7857fc");
    expect(style.color.toLowerCase()).toBe("#ffffff");
  });
});

describe("contained buttons with color primary (DS v0.2.5 Decision D1)", () => {
  const ownerState = { color: "primary", variant: "contained", size: "medium" };

  it("follow the DS v0.2.5 palette tokens in light and dark modes", () => {
    const darkPalette = palette("dark");
    const lightPalette = palette("light");
    expect(darkPalette.primary.main.toLowerCase()).toBe("#efeff1");
    expect(darkPalette.primary.contrastText.toLowerCase()).toBe("#09090b");
    expect(lightPalette.primary.main.toLowerCase()).toBe("#7857fc");
    expect(lightPalette.primary.contrastText.toLowerCase()).toBe("#ffffff");
    expect(rootStyle("dark", ownerState).backgroundColor).toBeUndefined();
    expect(rootStyle("light", ownerState).backgroundColor).toBeUndefined();
  });
});
