import React from "react";
import { render, screen } from "src/utils/test-utils";
import { describe, expect, it, vi } from "vitest";

vi.mock("recharts", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    ResponsiveContainer: ({ children }) => (
      <div data-testid="responsive-container">{children}</div>
    ),
    LineChart: ({ children }) => <div data-testid="line-chart">{children}</div>,
    CartesianGrid: () => null,
    XAxis: () => null,
    YAxis: () => null,
    Tooltip: () => null,
    ReferenceLine: () => null,
    Line: ({ connectNulls, dataKey }) => (
      <div
        data-testid="trend-line"
        data-connect-nulls={String(Boolean(connectNulls))}
        data-key={dataKey}
      />
    ),
  };
});

import { TrendLine } from "../DashboardCharts";

describe("TrendLine connectNulls", () => {
  it("joins data points across null values in TrendLine", () => {
    render(
      <TrendLine
        rows={[
          { idx: 1, latency: 120 },
          { idx: 2, latency: null },
          { idx: 3, latency: 180 },
        ]}
        xKey="idx"
        valueKey="latency"
        valueLabel="Latency"
      />,
    );

    const line = screen.getByTestId("trend-line");
    expect(line).toHaveAttribute("data-connect-nulls", "true");
    expect(line).toHaveAttribute("data-key", "latency");
  });

  it("does not render a line chart when all values are null", () => {
    render(
      <TrendLine
        rows={[
          { idx: 1, latency: null },
          { idx: 2, latency: null },
        ]}
        xKey="idx"
        valueKey="latency"
        valueLabel="Latency"
      />,
    );

    expect(screen.queryByTestId("trend-line")).toBeNull();
  });
});
