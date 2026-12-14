import { createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";
import { customShadows } from "../../../custom-shadows";
import { palette } from "../../../palette";
import { TOUCH_TARGET_MEDIA, TOUCH_TARGET_SIZE } from "../../../sizes";
import { componentsOverrides } from "../../index";

const COARSE_MOBILE = "@media (max-width:600px) and (pointer: coarse)";

const components = (mode) =>
  componentsOverrides(
    createTheme({
      palette: palette(mode),
      customShadows: customShadows(mode),
    }),
  );

// Button's root override is a function returning an array of style objects;
// flatten it the way emotion would.
const buttonRoot = (theme, ownerState) =>
  Object.assign(
    {},
    ...theme.MuiButton.styleOverrides.root({ ownerState }).filter(Boolean),
  );

describe.each(["light", "dark"])("touch targets (%s theme)", (mode) => {
  const c = components(mode);

  it("uses the coarse-pointer phone media query and the 44px WCAG target", () => {
    expect(TOUCH_TARGET_MEDIA).toBe(COARSE_MOBILE);
    expect(TOUCH_TARGET_SIZE).toBe(44);
  });

  it("gives Button a 44px minimum height on touch phones only", () => {
    for (const variant of ["contained", "outlined", "text"]) {
      const styles = buttonRoot(c, {
        variant,
        color: "primary",
        size: "small",
      });
      expect(styles[COARSE_MOBILE]).toEqual({ minHeight: 44 });
      // Desktop sizing is not raised to the touch target.
      expect(styles.minHeight).not.toBe(44);
    }
  });

  it("gives IconButton a 44px square minimum on touch phones only", () => {
    const root = c.MuiIconButton.styleOverrides.root;
    expect(root[COARSE_MOBILE]).toEqual({ minHeight: 44, minWidth: 44 });
    expect(root.minHeight).toBeUndefined();
    expect(root.minWidth).toBeUndefined();
  });

  it("gives MenuItem a 44px minimum height on touch phones only", () => {
    const root = c.MuiMenuItem.styleOverrides.root;
    expect(root[COARSE_MOBILE]).toEqual({ minHeight: 44 });
    expect(root.minHeight).toBe(30);
  });
});
