import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";

const chartCalls = vi.hoisted(() => []);

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    chartCalls.push(props);
    return <div data-testid="mock-apex-chart" />;
  },
}));

import UsageChart, { formatUsageBucketUtc } from "../UsageChart";

describe("UsageChart UTC bucket rendering", () => {
  it("renders daily UTC buckets with datetimeUTC=true and UTC tooltip date", () => {
    chartCalls.length = 0;
    const dec20Utc = "2026-12-20T00:00:00+00:00";
    const dec21Utc = "2026-12-21T00:00:00+00:00";

    render(
      <UsageChart
        data={[
          { timestamp: dec20Utc, calls: 3, pass_count: 3, fail_count: 0 },
          { timestamp: dec21Utc, calls: 0, pass_count: 0, fail_count: 0 },
        ]}
      />,
    );

    expect(chartCalls.length).toBeGreaterThan(0);
    const { options } = chartCalls[chartCalls.length - 1];
    expect(options.xaxis.labels.datetimeUTC).toBe(true);
    const formatted = options.tooltip.x.formatter(
      new Date(dec20Utc).getTime(),
    );
    expect(formatted).toContain("20");
    expect(formatted).toContain("Dec");
    expect(formatted).toContain("2026");
    expect(formatted).toContain("UTC");
  });

  it("includes UTC hour and minute in tooltip for sub-daily buckets", () => {
    chartCalls.length = 0;
    const t1 = "2026-12-20T12:00:00+00:00";
    const t2 = "2026-12-20T18:00:00+00:00";

    render(
      <UsageChart
        data={[
          { timestamp: t1, calls: 2, pass_count: 2, fail_count: 0 },
          { timestamp: t2, calls: 5, pass_count: 4, fail_count: 1 },
        ]}
      />,
    );

    const { options } = chartCalls[chartCalls.length - 1];
    expect(options.xaxis.labels.datetimeUTC).toBe(true);
    const formatted = options.tooltip.x.formatter(new Date(t2).getTime());
    expect(formatted).toContain("18:00");
    expect(formatted).toContain("UTC");
  });

  it("returns empty string for non-finite timestamps", () => {
    expect(formatUsageBucketUtc(Number.NaN)).toBe("");
  });
});
