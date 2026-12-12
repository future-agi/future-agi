import React from "react";
import { describe, expect, it, vi } from "vitest";
import { createTheme } from "@mui/material/styles";
import { fireEvent, render } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import VolumeBarChart from "../VolumeBarChart";
import SparklineCell from "../SparklineCell";

const lineProps = vi.hoisted(() => ({ current: null }));

/* eslint-disable react/prop-types -- pass-through chart mocks */
vi.mock("recharts", () => ({
  ResponsiveContainer: ({ children }) => <div>{children}</div>,
  LineChart: ({ children }) => <div>{children}</div>,
  Line: (props) => {
    lineProps.current = props;
    return null;
  },
}));
/* eslint-enable react/prop-types */

const themeFor = (mode) => createTheme({ palette: palette(mode) });

// Relative luminance and contrast ratio per WCAG 2.x.
const toRgb = (color) => {
  const hex = color.trim().match(/^#([0-9a-f]{6})$/i);
  if (hex) {
    return [0, 2, 4].map((i) => parseInt(hex[1].slice(i, i + 2), 16));
  }
  const rgb = color.match(/rgba?\(([^)]+)\)/);
  if (rgb)
    return rgb[1]
      .split(",")
      .slice(0, 3)
      .map((v) => Number(v));
  throw new Error(`Unparsed colour ${color}`);
};
const luminance = (color) => {
  const [r, g, b] = toRgb(color).map((v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
const contrast = (a, b) => {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};

const MODES = ["light", "dark"];

describe("Projects list Volume (30d) bars are readable", () => {
  it.each(MODES)(
    "draws the bars in text.secondary with at least 3:1 contrast in %s mode",
    (mode) => {
      const theme = themeFor(mode);
      const { container } = render(
        <VolumeBarChart dailyVolume={[1, 4, 0, 9, 2]} height={22} />,
        { theme },
      );
      const bars = Array.from(container.firstChild.firstChild.children);
      expect(bars).toHaveLength(5);
      const filled = bars.filter((_, idx) => idx !== 2);
      const expected = toRgb(theme.palette.text.secondary).join(", ");
      const { paper, default: page } = theme.palette.background;
      filled.forEach((bar) => {
        const drawn = getComputedStyle(bar).backgroundColor;
        expect(drawn).toBe(`rgb(${expected})`);
        expect(contrast(drawn, paper)).toBeGreaterThanOrEqual(3);
        expect(contrast(drawn, page)).toBeGreaterThanOrEqual(3);
      });
    },
  );

  it.each(MODES)("marks the hovered bar in text.primary in %s mode", (mode) => {
    const theme = themeFor(mode);
    const { container } = render(
      <VolumeBarChart dailyVolume={[1, 4, 9]} height={22} />,
      { theme },
    );
    const bars = Array.from(container.firstChild.firstChild.children);
    fireEvent.mouseEnter(bars[1]);
    const primary = toRgb(theme.palette.text.primary).join(", ");
    const secondary = toRgb(theme.palette.text.secondary).join(", ");
    expect(getComputedStyle(bars[1]).backgroundColor).toBe(`rgb(${primary})`);
    expect(getComputedStyle(bars[0]).backgroundColor).toBe(`rgb(${secondary})`);
  });
});

// SparklineCell is not mounted by any route today (getProjectColumnDefs has
// no caller); it already strokes in primary.main, a palette colour that
// clears 3:1 in both modes. This guards that.
describe("Project sparkline is readable", () => {
  it.each(MODES)(
    "strokes the line in primary.main with at least 3:1 contrast in %s mode",
    (mode) => {
      const theme = themeFor(mode);
      lineProps.current = null;
      render(
        <SparklineCell
          data={{ daily_volume: [1, 3, 2], last_30_days_vol: 6 }}
        />,
        { theme },
      );
      expect(lineProps.current).not.toBeNull();
      expect(lineProps.current.stroke).toBe(theme.palette.primary.main);
      const { paper, default: page } = theme.palette.background;
      expect(contrast(lineProps.current.stroke, paper)).toBeGreaterThanOrEqual(
        3,
      );
      expect(contrast(lineProps.current.stroke, page)).toBeGreaterThanOrEqual(
        3,
      );
    },
  );
});
