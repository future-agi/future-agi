import { createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";
import { customShadows } from "../../../custom-shadows";
import { palette } from "../../../palette";
import { dsSize } from "../../../ds-tokens";
import { componentsOverrides } from "../../index";

// The same query Button, IconButton and ToggleButton use for their 44px
// touch targets.
const COARSE_MOBILE = "@media (max-width: 600px) and (pointer: coarse)";

const components = (mode) =>
  componentsOverrides(
    createTheme({
      palette: palette(mode),
      customShadows: customShadows(mode),
    }),
  );

describe.each(["light", "dark"])("touch targets (%s theme)", (mode) => {
  const c = components(mode);

  it("gives MenuItem a 44px minimum height on touch phones only", () => {
    const root = c.MuiMenuItem.styleOverrides.root;
    expect(root[COARSE_MOBILE]).toEqual({ minHeight: 44 });
    // Desktop and mouse/trackpad rows keep their compact height.
    expect(root.minHeight).toBe(dsSize.row.compact);
  });

  it("matches the Button and IconButton touch-target query", () => {
    expect(c.MuiIconButton.styleOverrides.root[COARSE_MOBILE]).toEqual({
      minWidth: 44,
      minHeight: 44,
    });
  });
});
