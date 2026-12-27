import { describe, expect, it } from "vitest";
import {
  confusionHeatmap,
  distributionChart,
  formatStat,
  scatterSeries,
  trendChart,
  toApiWindow,
} from "../scoreAnalyticsCharts";

describe("score analytics chart mapping", () => {
  it("labels numeric histogram buckets by their range", () => {
    const chart = distributionChart({
      kind: "numeric",
      n: 6,
      buckets: [
        { lower: 0, upper: 2.5, count: 1 },
        { lower: 2.5, upper: 5, count: 5 },
      ],
      categories: [],
    });
    expect(chart.categories).toEqual(["0–2.5", "2.5–5"]);
    expect(chart.series).toEqual([{ name: "Scores", data: [1, 5] }]);
  });

  it("labels a single-value bucket by the value", () => {
    const chart = distributionChart({
      kind: "numeric",
      n: 3,
      buckets: [{ lower: 3, upper: 3, count: 3 }],
      categories: [],
    });
    expect(chart.categories).toEqual(["3"]);
  });

  it("counts categorical values", () => {
    const chart = distributionChart({
      kind: "categorical",
      n: 3,
      buckets: [],
      categories: [
        { value: "up", count: 2 },
        { value: "down", count: 1 },
      ],
    });
    expect(chart.categories).toEqual(["up", "down"]);
    expect(chart.series[0].data).toEqual([2, 1]);
  });

  it("plots the daily mean for numeric scores", () => {
    const chart = trendChart(
      [
        { date: "2026-11-01", n: 2, mean: 3, ratios: [] },
        { date: "2026-11-02", n: 1, mean: 5.25, ratios: [] },
      ],
      "numeric",
    );
    expect(chart.categories).toEqual(["2026-11-01", "2026-11-02"]);
    expect(chart.series).toEqual([{ name: "Daily mean", data: [3, 5.25] }]);
  });

  it("plots one percentage line per category", () => {
    const chart = trendChart(
      [
        {
          date: "2026-11-01",
          n: 3,
          mean: null,
          ratios: [
            { value: "up", ratio: 2 / 3 },
            { value: "down", ratio: 1 / 3 },
          ],
        },
        {
          date: "2026-11-02",
          n: 1,
          mean: null,
          ratios: [
            { value: "up", ratio: 0 },
            { value: "down", ratio: 1 },
          ],
        },
      ],
      "categorical",
    );
    expect(chart.series).toEqual([
      { name: "up", data: [66.7, 0] },
      { name: "down", data: [33.3, 100] },
    ]);
  });

  it("maps agreement points and the confusion matrix", () => {
    expect(
      scatterSeries([
        { x: 1, y: 2, trace_id: "t1" },
        { x: 3, y: 4, trace_id: "t2" },
      ]),
    ).toEqual([
      {
        name: "Traces",
        data: [
          [1, 2],
          [3, 4],
        ],
      },
    ]);
    expect(
      confusionHeatmap({
        labels: ["fail", "pass"],
        matrix: [
          [4, 1],
          [1, 4],
        ],
      }),
    ).toEqual({
      categories: ["fail", "pass"],
      series: [
        { name: "fail", data: [40, 10] },
        { name: "pass", data: [10, 40] },
      ],
    });
  });

  it("formats missing statistics as a dash", () => {
    expect(formatStat(null)).toBe("—");
    expect(formatStat(undefined)).toBe("—");
    expect(formatStat(0.61234)).toBe("0.61");
  });

  it("sends the picked local window with its local timezone offset", () => {
    const start = new Date(2026, 10, 1, 0, 0, 0);
    const end = new Date(2026, 10, 8, 0, 0, 0);
    const window = toApiWindow(["2026-11-01 00:00:00", "2026-11-08 00:00:00"]);
    expect(window.start_date).toMatch(
      /^2026-11-01T00:00:00\.000[+-]\d{2}:\d{2}$/,
    );
    expect(window.end_date).toMatch(
      /^2026-11-08T00:00:00\.000[+-]\d{2}:\d{2}$/,
    );
    expect(new Date(window.start_date).toISOString()).toBe(start.toISOString());
    expect(new Date(window.end_date).toISOString()).toBe(end.toISOString());
    expect(toApiWindow(null)).toEqual({});
  });
});
