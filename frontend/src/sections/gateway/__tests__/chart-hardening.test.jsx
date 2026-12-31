// Gateway charts over little, no or malformed data: one bucket still shows, no
// traffic says so, and no label reads "NaN".
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import CostAnalytics from "../analytics/CostAnalytics";
import ErrorAnalytics from "../analytics/ErrorAnalytics";
import LatencyAnalytics from "../analytics/LatencyAnalytics";
import UsageCharts from "../analytics/UsageCharts";
import GuardrailAnalyticsTab from "../guardrails/GuardrailAnalyticsTab";
import RequestVolumeStrip from "../logs/RequestVolumeStrip";
import McpAnalyticsTrendChart from "../mcp/calls/McpAnalyticsTrendChart";

const state = vi.hoisted(() => ({ data: null, charts: [], rules: [] }));
const answer = () => ({ data: state.data, isLoading: false, isError: false });

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    state.charts.push(props);
    return <div data-testid={`chart-${props.type}`} />;
  },
}));
vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));
vi.mock("../analytics/hooks/useAnalyticsUsage", () => ({
  useAnalyticsUsage: () => answer(),
}));
vi.mock("../analytics/hooks/useAnalyticsLatency", () => ({
  useAnalyticsLatency: () => answer(),
}));
vi.mock("../analytics/hooks/useAnalyticsErrors", () => ({
  useAnalyticsErrors: () => answer(),
}));
vi.mock("../analytics/hooks/useAnalyticsCost", () => ({
  useAnalyticsCost: () => answer(),
}));
vi.mock("../logs/hooks/useRequestLogs", async (importOriginal) => ({
  ...(await importOriginal()),
  useOldestRequestTime: () => ({ data: "2026-12-29T00:00:00Z" }),
  useRequestVolume: () => answer(),
}));
vi.mock("../guardrails/hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: () => false,
}));
vi.mock("../guardrails/hooks/useGuardrailKpis", () => ({
  useGuardrailKpis: () => ({
    overview: { data: { total_requests: 12 } },
    rules: { data: state.rules },
    trends: { data: state.data },
    items: [],
  }),
}));

const T0 = "2026-12-30T08:00:00Z";
const T1 = "2026-12-30T09:00:00Z";
const T2 = "2026-12-30T10:00:00Z";

function draw(element, data) {
  state.data = data;
  render(element);
  return state.charts;
}
const dotsOf = (chart) =>
  (chart.options.markers?.discrete || []).map((dot) => [
    dot.seriesIndex,
    dot.dataPointIndex,
  ]);

beforeEach(() => {
  state.charts = [];
  state.rules = [];
});

describe("a point with no neighbour is drawn as a dot", () => {
  it("in both usage charts", () => {
    const charts = draw(<UsageCharts granularity="hour" />, {
      series: [
        { bucket: T0, request_count: 4, input_tokens: 9, output_tokens: 2 },
      ],
    });
    expect(charts.map(dotsOf)).toEqual([
      [[0, 0]],
      [
        [0, 0],
        [1, 0],
      ],
    ]);
  });

  it("in the latency chart, between buckets without requests", () => {
    const point = (bucket, count) => ({
      bucket,
      request_count: count,
      p50_ms: 10,
      p95_ms: 20,
      p99_ms: 30,
    });
    const [chart] = draw(<LatencyAnalytics granularity="hour" />, {
      summary: { total_requests: 1 },
      timeseries: [point(T0, 0), point(T1, 1), point(T2, 0)],
    });
    expect(dotsOf(chart)).toEqual([
      [0, 1],
      [1, 1],
      [2, 1],
    ]);
  });

  it("in the error-rate chart", () => {
    const charts = draw(<ErrorAnalytics granularity="hour" />, {
      total_errors: 1,
      breakdown: [{ name: "500", error_count: 1 }],
      error_timeseries: [{ bucket: T0, error_count: 1, error_rate: 50 }],
    });
    expect(dotsOf(charts.find((c) => c.type === "area"))).toEqual([[0, 0]]);
  });

  it("in the guardrail matches chart", () => {
    const [chart] = draw(<GuardrailAnalyticsTab gatewayId="gw" />, {
      series: [{ timestamp: T0, trigger_count: 3 }],
    });
    expect(dotsOf(chart)).toEqual([[0, 0]]);
  });

  it("in the MCP tool call chart", () => {
    render(
      <McpAnalyticsTrendChart
        buckets={[{ label: "Dec 30", total_calls: 3, success_calls: 2 }]}
      />,
    );
    expect(dotsOf(state.charts[0])).toEqual([
      [0, 0],
      [1, 0],
    ]);
  });
});

describe("a range with nothing to draw says so", () => {
  it("shows no flat zero lines over zero-filled usage buckets", () => {
    draw(<UsageCharts granularity="hour" />, {
      series: [T0, T1].map((bucket) => ({
        bucket,
        request_count: 0,
        input_tokens: 0,
        output_tokens: 0,
      })),
    });
    expect(screen.getAllByText("No requests in this range.")).toHaveLength(2);
    expect(state.charts).toEqual([]);
  });

  it("does not deny the requests of a range without tokens", () => {
    draw(<UsageCharts granularity="hour" />, {
      series: [{ bucket: T0, request_count: 2, input_tokens: 0 }],
    });
    expect(screen.getByText("No tokens in this range.")).toBeInTheDocument();
    expect(screen.queryByText("No requests in this range.")).toBeNull();
  });

  it("agrees with the error groups when there are no errors", () => {
    draw(<ErrorAnalytics granularity="hour" />, {
      total_errors: 0,
      total_requests: 0,
      breakdown: [],
      error_timeseries: [
        { bucket: T0, error_count: 0, total_count: 0, error_rate: 0 },
      ],
    });
    expect(screen.getAllByText("No errors in this range.")).toHaveLength(2);
    expect(state.charts).toEqual([]);
  });

  it("still charts errors so rare that their rate rounds to zero", () => {
    draw(<ErrorAnalytics granularity="hour" />, {
      total_errors: 1,
      breakdown: [{ name: "500", error_count: 1 }],
      error_timeseries: [{ bucket: T0, error_count: 1, error_rate: 0 }],
    });
    expect(screen.queryByText("No errors in this range.")).toBeNull();
  });

  it.each([[[]], [[{ timestamp: T0, trigger_count: 0 }]]])(
    "names a guardrail window without matches: %j",
    (series) => {
      draw(<GuardrailAnalyticsTab gatewayId="gw" />, { series });
      expect(
        screen.getByText("No matches in this window."),
      ).toBeInTheDocument();
      expect(state.charts).toEqual([]);
    },
  );
});

describe("guardrail matches without a history", () => {
  it("does not deny the matches that the rules table lists", () => {
    state.rules = [{ rule: "pii-detection", trigger_count: 2 }];
    draw(<GuardrailAnalyticsTab gatewayId="gw" />, { series: [] });
    expect(
      screen.getByText("The matches below have no history over time."),
    ).toBeInTheDocument();
    expect(screen.queryByText("No matches in this window.")).toBeNull();
  });
});

describe("axis and tooltip text", () => {
  const errorCharts = () => {
    const charts = draw(<ErrorAnalytics granularity="hour" />, {
      total_errors: 2,
      breakdown: [{ name: "500", error_count: 2 }],
      error_timeseries: [{ bucket: T0, error_count: 2, error_rate: 12.345 }],
    });
    return ["area", "bar"].map((t) => charts.find((c) => c.type === t).options);
  };

  it("never reads NaN% on the error-rate chart, whose axis starts at zero", () => {
    const [area] = errorCharts();
    expect(area.yaxis.min).toBe(0);
    for (const { formatter } of [area.yaxis.labels, area.tooltip.y]) {
      expect(formatter(undefined)).toBe("—");
      expect(formatter(Number.NaN)).toBe("—");
    }
    expect(area.yaxis.labels.formatter(12.345)).toBe("12.3%");
    expect(area.tooltip.y.formatter(12.345)).toBe("12.35%");
  });

  it("labels error counts at whole numbers only", () => {
    const { formatter } = errorCharts()[1].xaxis.labels;
    expect([0, 0.2, 1, 1.2000000000000002, 2500].map(formatter)).toEqual([
      "0",
      "",
      "1",
      "",
      "2.5K",
    ]);
  });

  it("labels guardrail matches at whole numbers only", () => {
    const [chart] = draw(<GuardrailAnalyticsTab gatewayId="gw" />, {
      series: [{ timestamp: T0, trigger_count: 1 }],
    });
    const { formatter } = chart.options.yaxis.labels;
    expect([0, 0.2, 1].map(formatter)).toEqual(["0", "", "1"]);
  });

  it("reads a missing MCP value as 0 calls, and escapes the bucket's label", () => {
    render(
      <McpAnalyticsTrendChart
        buckets={[{ label: "Dec 30", total_calls: 1, success_calls: 1 }]}
      />,
    );
    const { tooltip, yaxis } = state.charts[0].options;
    expect(tooltip.y.formatter(undefined)).toBe("0 calls");
    expect(tooltip.y.formatter(1234)).toBe("1,234 calls");
    expect(tooltip.x.formatter("<img src=x>")).not.toContain("<img");
    expect(yaxis.labels.formatter(undefined)).toBe("—");
  });

  it("survives a volume tooltip for a bar that is not there", () => {
    const [chart] = draw(
      <RequestVolumeStrip filters={{}} now={Date.parse(T2)} />,
      {
        granularity: "hour",
        series: [{ bucket: T0, request_count: 1, error_count: 0 }],
      },
    );
    const { formatter } = chart.options.tooltip.y;
    const w = { config: { series: chart.series } };
    expect(formatter(1, { seriesIndex: 0, dataPointIndex: 0, w })).toBe("1");
    for (const at of [
      { seriesIndex: 0, dataPointIndex: -1, w },
      { seriesIndex: 2, dataPointIndex: 0, w },
      { seriesIndex: 0, dataPointIndex: 0 },
      undefined,
    ]) {
      expect(formatter(0, at)).toBe("0");
    }
    expect([0, 0.5, 1].map(chart.options.yaxis.labels.formatter)).toEqual([
      "0",
      "",
      "1",
    ]);
  });
});

describe("cost bars", () => {
  it("are numbers, with the API's exact amounts in the words", () => {
    const charts = draw(<CostAnalytics />, {
      total_cost: "0.0042",
      breakdown: [
        { name: "a", total_cost: "0.0042", request_count: 2 },
        { name: "b", total_cost: null, request_count: 1, unpriced_requests: 1 },
        { name: "c", total_cost: "", request_count: 1 },
      ],
    });
    const bar = charts.find((c) => c.type === "bar");
    expect(bar.series[0].data).toEqual([0.0042, 0, 0]);
    expect(bar.options.tooltip.y.formatter(0.0042, { dataPointIndex: 0 })).toBe(
      "$0.0042",
    );
    expect(bar.options.tooltip.y.formatter(0, { dataPointIndex: 1 })).toMatch(
      /^No price found/,
    );
    expect(() =>
      bar.options.tooltip.y.formatter(0, { dataPointIndex: -1 }),
    ).not.toThrow();
  });
});
