import { describe, expect, it } from "vitest";

import { getCompareChartConfig, getSimpleLineChartConfig } from "../common";

const STATIC_DATA = {
  result: [
    { timestamp: "2026-11-09T00:00:00Z", value: 1 },
    { timestamp: "2026-11-10T00:00:00Z", value: 2 },
  ],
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

describe("daily cost alert chart unit and money tick formatting", () => {
  it("uses $ y-axis title and money formatting for static daily_cost charts", () => {
    const { options } = getSimpleLineChartConfig(STATIC_DATA, {
      seriesName: "Daily Cost",
      unitKey: "daily_cost",
    });

    expect(options.yaxis.title.text).toBe("$");
    const fmt = options.yaxis.labels.formatter;
    expect(fmt(0.000123)).toBe("0.000123");
    expect(fmt(1234.5)).toBe("1234.50");
    expect(fmt(0.6000000000000001)).toBe("0.60");
    expect(fmt(0.0005734000000000001)).toBe("0.0005734");
  });

  it("uses money tick formatting for compare daily_cost charts", () => {
    const { options } = getCompareChartConfig(COMPARE_DATA, {
      seriesName: "Daily Cost",
      unitKey: "daily_cost",
    });

    const fmt = options.yaxis.labels.formatter;
    expect(fmt(0.000123)).toBe("0.000123");
    expect(fmt(1234.5)).toBe("1234.50");
    expect(fmt(0.6000000000000001)).toBe("0.60");
  });

  it("keeps Count title and plain numeric formatting for token alert charts", () => {
    const staticChart = getSimpleLineChartConfig(STATIC_DATA, {
      seriesName: "Daily Tokens",
      unitKey: "daily_tokens_spent",
    });
    const compareChart = getCompareChartConfig(COMPARE_DATA, {
      seriesName: "Daily Tokens",
      unitKey: "daily_tokens_spent",
    });

    expect(staticChart.options.yaxis.title.text).toBe("Count");
    for (const chart of [staticChart, compareChart]) {
      const fmt = chart.options.yaxis.labels.formatter;
      expect(fmt(0.000123)).toBe("0.0001");
      expect(fmt(1234.5)).toBe("1,234.50");
    }
  });
});
