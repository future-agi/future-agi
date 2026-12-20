import { createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";

import { palette } from "src/theme/palette";
import { getCompareChartConfig, getSimpleLineChartConfig } from "../common";

// In dark mode the alert chart's axis text (the "ms" y-axis title, the
// compare chart's tick labels) fell back to ApexCharts' default dark grey
// text colour, almost invisible on the dark page. The chart's foreColor must
// come from the theme's text colour in dark mode; light mode keeps the
// ApexCharts default it always had.
const THEMES = {
  light: createTheme({ palette: palette("light") }),
  dark: createTheme({ palette: palette("dark") }),
};

const COMPARE_DATA = {
  result: {
    graph_data: [
      { timestamp: "2026-11-09T00:00:00Z", value: 1 },
      { timestamp: "2026-11-10T00:00:00Z", value: 2 },
    ],
    alert_bar_data: [],
  },
};

const STATIC_DATA = {
  result: [
    { timestamp: "2026-11-09T00:00:00Z", value: 1 },
    { timestamp: "2026-11-10T00:00:00Z", value: 2 },
  ],
};

const builders = {
  "percentage-change": (opts) =>
    getCompareChartConfig(
      COMPARE_DATA,
      { seriesName: "Span Response Time" },
      opts,
    ),
  "static-threshold": (opts) =>
    getSimpleLineChartConfig(
      STATIC_DATA,
      { seriesName: "Span Response Time", unitKey: "span_response_time" },
      opts,
    ),
};

describe("alert chart axis text colour in dark mode", () => {
  for (const [name, build] of Object.entries(builders)) {
    it(`${name} chart axis text takes the dark theme text colour`, () => {
      const theme = THEMES.dark;
      const { options } = build({ isDark: true, theme });
      expect(options.chart.foreColor).toBe(theme.palette.text.secondary);
    });

    it(`${name} chart keeps the light mode default axis text colour`, () => {
      const { options } = build({ isDark: false, theme: THEMES.light });
      expect(options.chart).not.toHaveProperty("foreColor");
    });

    it(`${name} chart still builds without a theme`, () => {
      const { options } = build({ isDark: true });
      expect(options.chart).not.toHaveProperty("foreColor");
    });
  }
});
