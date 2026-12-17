import { createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";
import { palette } from "src/theme/palette";
import { skeleton } from "../skeleton";

const fill = (mode) =>
  skeleton(createTheme({ palette: palette(mode) })).MuiSkeleton.styleOverrides
    .root.backgroundColor;

describe("skeleton bars", () => {
  it.each(["light", "dark"])("use the divider token in %s", (mode) => {
    expect(fill(mode)).toBe(
      createTheme({ palette: palette(mode) }).palette.divider,
    );
  });
  it("stay a quiet step in dark, not the old bright grey", () => {
    expect(fill("dark")).toBe("#232326");
  });
  it("keep their light fill", () => {
    expect(fill("light")).toBe("#E4E4E7");
  });
});
