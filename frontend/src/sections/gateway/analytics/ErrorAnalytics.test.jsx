import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, fireEvent, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import { palette } from "src/theme/palette";
import { monoSeriesColors } from "src/theme/data-colors";

import ErrorAnalytics from "./ErrorAnalytics";

const mockUseAnalyticsErrors = vi.fn();
const chartSpy = vi.fn();

vi.mock("./hooks/useAnalyticsErrors", () => ({
  useAnalyticsErrors: (...args) => mockUseAnalyticsErrors(...args),
}));

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    chartSpy(props);
    return <div data-testid={`chart-${props.type}`} />;
  },
}));

const SAMPLE_DATA = {
  total_errors: 13,
  overall_error_rate: 15.85,
  error_timeseries: [
    { bucket: "2026-01-01T00:00:00Z", error_rate: 12.5 },
    { bucket: "2026-01-01T01:00:00Z", error_rate: 18.2 },
  ],
  breakdown: [
    { name: "403", error_count: 6, error_rate: 7.3 },
    { name: "429", error_count: 5, error_rate: 6.1 },
    { name: "502", error_count: 2, error_rate: 2.4 },
  ],
};

describe("ErrorAnalytics", () => {
  beforeEach(() => {
    chartSpy.mockClear();
    mockUseAnalyticsErrors.mockReset();
    mockUseAnalyticsErrors.mockReturnValue({
      isLoading: false,
      data: SAMPLE_DATA,
    });
  });

  it.each([
    [
      { code: "query_timeout", message: "Choose a shorter time range." },
      "Choose a shorter time range.",
    ],
    [
      { code: "bad_request", message: "column x does not exist" },
      "Try again to load this time range.",
    ],
  ])("words a failed load for %o", (error, words) => {
    mockUseAnalyticsErrors.mockReturnValue({ isLoading: false, error });
    render(
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <ErrorAnalytics start="2026-01-01" end="2026-01-02" />
      </ThemeProvider>,
    );
    expect(screen.getByText(words)).toBeInTheDocument();
  });

  it.each(["light", "dark"])(
    "uses only design-system palette.data series colors for breakdown bars in %s mode",
    (mode) => {
      const theme = createTheme({ palette: palette(mode) });

      render(
        <ThemeProvider theme={theme}>
          <ErrorAnalytics
            start="2026-01-01"
            end="2026-01-02"
            gatewayId="gw_123"
          />
        </ThemeProvider>,
      );

      const barCall = chartSpy.mock.calls
        .map(([props]) => props)
        .find((props) => props.type === "bar");

      expect(barCall).toBeDefined();
      const { colors } = barCall.options;
      expect(colors).toEqual(monoSeriesColors(theme).slice(0, colors.length));
      expect(
        colors.every((color) => theme.palette.dataMono.includes(color)),
      ).toBe(true);
      expect(colors[0]).not.toBe(theme.palette.error.main);
    },
  );

  it("keeps palette.data series colors when switching breakdown grouping", () => {
    const theme = createTheme({ palette: palette("light") });

    render(
      <ThemeProvider theme={theme}>
        <ErrorAnalytics
          start="2026-01-01"
          end="2026-01-02"
          gatewayId="gw_123"
        />
      </ThemeProvider>,
    );

    chartSpy.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "Model" }));

    expect(mockUseAnalyticsErrors).toHaveBeenLastCalledWith(
      expect.objectContaining({ groupBy: "model" }),
    );
    const barCall = chartSpy.mock.calls
      .map(([props]) => props)
      .find((props) => props.type === "bar");

    expect(barCall).toBeDefined();
    expect(barCall.options.colors).toEqual(
      monoSeriesColors(theme).slice(0, barCall.options.colors.length),
    );
    expect(
      barCall.options.colors.every((color) =>
        theme.palette.dataMono.includes(color),
      ),
    ).toBe(true);
  });
});
