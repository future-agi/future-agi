import { describe, expect, it } from "vitest";
import {
  computeStaticChartBounds,
  getSimpleLineChartConfig,
} from "../common";
import { staticThresholdBands } from "../alertThresholdBands";

const mockTheme = {
  palette: {
    mode: "light",
    text: { primary: "rgb(0, 0, 0)", tertiary: "rgb(100, 100, 100)" },
    error: { main: "rgb(200, 0, 0)" },
    warning: { main: "rgb(200, 150, 0)" },
    success: { main: "rgb(0, 150, 0)" },
    primary: { main: "rgb(0, 100, 200)" },
    charts: { series: ["rgb(0, 100, 200)"] },
  },
};

describe("static alert chart y-axis bounds", () => {
  it("expands y-axis max to show Critical and Warning thresholds above the data", () => {
    const apiData = {
      result: [
        { timestamp: "2026-11-11T12:00:00Z", value: 10 },
        { timestamp: "2026-11-11T12:05:00Z", value: 20 },
      ],
    };
    const { min, max } = computeStaticChartBounds([10, 20], [500, 200]);
    expect(max).toBe(550);
    expect(min).toBe(9);

    const thresholds = staticThresholdBands(mockTheme, {
      thresholdOperator: "greater_than",
      critical: { value: 500 },
      warning: { value: 200 },
      max,
      min,
      dangerAlpha: 0.2,
    });
    const config = getSimpleLineChartConfig(
      apiData,
      { seriesName: "Latency", unitKey: "latency", thresholds },
      { theme: mockTheme },
    );

    expect(config.options.yaxis[0].max).toBeGreaterThanOrEqual(500);
    expect(config.options.yaxis[0].max).toBe(550);
    expect(config.options.yaxis[0].min).toBe(9);
  });

  it("expands y-axis min to show thresholds below the data for less_than alerts", () => {
    const apiData = {
      result: [
        { timestamp: "2026-11-11T12:00:00Z", value: 150 },
        { timestamp: "2026-11-11T12:05:00Z", value: 200 },
      ],
    };
    const { min, max } = computeStaticChartBounds([150, 200], [40, 80]);
    expect(min).toBe(36);
    expect(max).toBe(220);

    const thresholds = staticThresholdBands(mockTheme, {
      thresholdOperator: "less_than",
      critical: { value: 40 },
      warning: { value: 80 },
      max,
      min,
      dangerAlpha: 0.2,
    });
    const config = getSimpleLineChartConfig(
      apiData,
      { seriesName: "Score", unitKey: "latency", thresholds },
      { theme: mockTheme },
    );

    expect(config.options.yaxis[0].min).toBeLessThanOrEqual(40);
    expect(config.options.yaxis[0].min).toBe(36);
    expect(config.options.yaxis[0].max).toBe(220);
  });

  it("ignores null/non-finite thresholds and keeps share metrics on [0, 1]", () => {
    const { min, max } = computeStaticChartBounds([10, 20], [null, "", NaN]);
    expect(min).toBe(9);
    expect(max).toBe(110);

    const config = getSimpleLineChartConfig(
      { result: [{ timestamp: "2026-11-11T12:00:00Z", value: 0.2 }] },
      {
        seriesName: "Error rate",
        unitKey: "llm_api_failure_rates",
        thresholds: [{ value: 1.5, y2: 0.8 }],
      },
      { theme: mockTheme },
    );
    expect(config.options.yaxis[0].min).toBe(0);
    expect(config.options.yaxis[0].max).toBe(1);
  });
});
