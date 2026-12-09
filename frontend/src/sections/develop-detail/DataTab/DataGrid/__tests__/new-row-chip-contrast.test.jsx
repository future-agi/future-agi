// OME-146 item 13: the grid's "New" chip on a pending row reads in dark mode.
// Its label colour must be a solid (opaque) colour with readable contrast on
// the dark surface; light mode keeps its look (warning.dark on the soft tint).
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

const { Null } = vi.hoisted(() => ({ Null: () => null }));
vi.mock("src/components/iconify", () => ({ default: Null }));
vi.mock("src/sections/common/Datasets/datasetKind", () => ({
  useDatasetKind: () => ({ kind: "rows", dataset: null, isLoading: false }),
}));

import { RowNumberCell } from "../SystemCells";

const parseRgb = (css) => {
  const m = css.match(/rgba?\(([^)]+)\)/);
  if (m) {
    const [r, g, b, a = "1"] = m[1].split(",").map((s) => s.trim());
    return { r: +r, g: +g, b: +b, a: +a };
  }
  const hex = css.replace("#", "");
  return {
    r: parseInt(hex.slice(0, 2), 16),
    g: parseInt(hex.slice(2, 4), 16),
    b: parseInt(hex.slice(4, 6), 16),
    a: 1,
  };
};
const luminance = ({ r, g, b }) => {
  const ch = (v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b);
};
const contrast = (a, b) => {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};

const renderChip = (mode) => {
  const theme = createTheme({ palette: palette(mode) });
  render(
    <ThemeProvider theme={theme}>
      <RowNumberCell
        data={{ row_id: "draft-1", __pending: "new" }}
        context={{ datasetId: "ds-chip" }}
      />
    </ThemeProvider>,
  );
  const chip = screen.getByText("New").closest(".MuiChip-root");
  return { theme, color: getComputedStyle(chip).color };
};

afterEach(cleanup);

describe("grid New chip on a pending row", () => {
  it("uses a solid, readable label colour in dark mode", () => {
    const { theme, color } = renderChip("dark");
    const fg = parseRgb(color);
    expect(fg.a).toBe(1);
    const bg = parseRgb(theme.palette.background.default);
    expect(contrast(fg, bg)).toBeGreaterThanOrEqual(4.5);
  });

  it("keeps the light-mode label colour", () => {
    const { theme, color } = renderChip("light");
    const want = parseRgb(theme.palette.warning.dark);
    expect(parseRgb(color)).toEqual(want);
  });
});
