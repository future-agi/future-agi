import React from "react";
import { render } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import ErrorAnalytics from "../ErrorAnalytics";

const charts = vi.hoisted(() => ({ props: [] }));

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    charts.props.push(props);
    return <div data-testid={`chart-${props.type}`} />;
  },
}));
vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));
vi.mock("../hooks/useAnalyticsErrors", () => ({
  useAnalyticsErrors: () => ({
    data: {
      breakdown: [
        { name: "403", error_count: 6 },
        { name: "429", error_count: 5 },
        { name: "502", error_count: 2 },
      ],
      error_timeseries: [],
      top_errors: [],
    },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

const LIGHT_THEME = createTheme({ palette: palette("light"), typography });

describe("OME-1803 (C0828): ErrorAnalytics breakdown bar palette", () => {
  it("uses the design-system dataMono palette instead of legacy orange/blue/red ramps", () => {
    charts.props.length = 0;

    render(
      <ThemeProvider theme={LIGHT_THEME}>
        <ErrorAnalytics
          start="2026-12-01T00:00:00Z"
          end="2026-12-10T00:00:00Z"
          granularity="hour"
        />
      </ThemeProvider>,
    );

    const barChart = charts.props.find((c) => c.type === "bar");
    expect(barChart).toBeDefined();
    const colors = barChart.options.colors;
    expect(colors).toEqual(LIGHT_THEME.palette.dataMono.slice(0, 3));
    expect(colors).not.toContain("#E9690C");
    expect(colors).not.toContain("#2E7CD6");
    expect(colors).not.toContain("#D92D20");
  });
});
