import { createTheme, getContrastRatio } from "@mui/material/styles";
import { expect, it } from "vitest";
import { palette } from "src/theme/palette";
import { button } from "../button";

it.each(["light", "dark"])(
  "keeps the destructive confirmation label readable on hover in %s mode",
  (mode) => {
    const theme = createTheme({ palette: palette(mode) });
    const ownerState = { color: "error", variant: "contained", size: "medium" };
    const root = button(theme).MuiButton.styleOverrides.root({ ownerState });
    const style = Object.assign({}, ...root.flat());
    const hover = style["&:hover"];
    const label =
      hover.color ?? style.color ?? theme.palette.error.contrastText;
    expect(
      getContrastRatio(hover.backgroundColor, label),
    ).toBeGreaterThanOrEqual(4.5);
  },
);
