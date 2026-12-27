import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CostAnalytics from "./CostAnalytics";
import ErrorAnalytics from "./ErrorAnalytics";
import LatencyAnalytics from "./LatencyAnalytics";
import ModelComparison from "./ModelComparison";

// Log storage off: the gateway counts a request but stores no log. The tabs
// add those requests up and say what is not known about them.

const { state, answer } = vi.hoisted(() => {
  const shared = { data: null, series: null };
  return {
    state: shared,
    answer: () => ({ data: shared.data, isLoading: false }),
  };
});
vi.mock("./hooks/useAnalyticsCost", () => ({ useAnalyticsCost: answer }));
vi.mock("./hooks/useAnalyticsErrors", () => ({ useAnalyticsErrors: answer }));
vi.mock("./hooks/useAnalyticsLatency", () => ({ useAnalyticsLatency: answer }));
vi.mock("./hooks/useAnalyticsModels", () => ({ useAnalyticsModels: answer }));
vi.mock("react-apexcharts", () => ({
  default: ({ series }) => {
    state.series = series;
    return <div data-testid="chart" />;
  },
}));
vi.mock("../components/frame", async (original) => ({
  ...(await original()),
  GatewayGrid: () => null,
}));

const show = (Tab, data, props) => {
  state.data = data;
  state.series = null;
  render(
    <Tab start="2026-11-09T08:00:00Z" end="2026-11-09T10:00:00Z" {...props} />,
  );
};
const note = () => screen.queryByText(/stored log|No log is stored for the \d/);

describe("the Latency tab", () => {
  const point = (requests, minute, value) => ({
    bucket: `2026-11-09T09:${minute}:00Z`,
    request_count: requests,
    p50_ms: value,
    p95_ms: value,
    p99_ms: value,
  });

  it("says which requests the percentiles are from", () => {
    show(
      LatencyAnalytics,
      {
        summary: { total_requests: 1064, stored_requests: 41, p50_ms: 100 },
        timeseries: [point(41, "00", 100), point(1023, "05", null)],
      },
      { granularity: "minute" },
    );
    expect(note()).toHaveTextContent(
      "The percentiles are from the 41 requests with a stored log, the average is from all 1,064.",
    );
    // No log in the second bucket: a gap, not 0 ms.
    expect(state.series[0].data.map(({ y }) => y)).toEqual([100, null]);
  });

  it("shows the average alone when no request has a log", () => {
    show(
      LatencyAnalytics,
      {
        summary: {
          total_requests: 2,
          stored_requests: 0,
          avg_ms: 200,
          p50_ms: null,
          p95_ms: null,
          p99_ms: null,
        },
        timeseries: [point(2, "00", null)],
      },
      { granularity: "minute" },
    );
    const summary = screen.getByRole("group", { name: "Latency summary" });
    expect(summary).toHaveTextContent(/P50—P95—P99—Average200 ms/);
    expect(note()).toHaveTextContent(
      "No log is stored for the 2 requests in this range, so only the average is known.",
    );
    expect(screen.queryByTestId("chart")).toBeNull();
    expect(
      screen.getByText("No log is stored for the requests in this range."),
    ).toBeInTheDocument();
  });

  it.each([
    ["every request has a log", { total_requests: 2, stored_requests: 2 }],
    ["the API does not say", { total_requests: 2 }],
    ["there is no request", { total_requests: 0, stored_requests: 0 }],
  ])("has no note when %s", (_, summary) => {
    show(
      LatencyAnalytics,
      { summary, timeseries: [point(summary.total_requests, "00", 5)] },
      { granularity: "minute" },
    );
    expect(note()).toBeNull();
  });
});

describe("the Errors tab", () => {
  const errors = (name, unstored) => ({
    total_requests: 9,
    total_errors: 4,
    unstored_errors: unstored,
    breakdown: [{ name, error_count: 4 }],
    error_timeseries: [],
  });

  it.each([
    ["status_code", "unknown"],
    ["error_category", "No category"],
  ])("says where the errors without a log are, by %s", (groupBy, group) => {
    show(ErrorAnalytics, errors("unknown", 3), {
      groupBy,
      granularity: "hour",
    });
    expect(note()).toHaveTextContent(
      `3 errors in this range have no stored log and are under “${group}”.`,
    );
  });

  it("names no group when theirs is not among the listed ones", () => {
    show(ErrorAnalytics, errors("500", 1), {
      groupBy: "status_code",
      granularity: "hour",
    });
    expect(note()).toHaveTextContent(
      /^1 error in this range has no stored log\.$/,
    );
  });

  it.each([
    ["model", 3],
    ["provider", 3],
    ["status_code", 0],
    ["status_code", undefined],
  ])("has no note by %s with %s unstored", (groupBy, unstored) => {
    show(ErrorAnalytics, errors("gpt-4o", unstored), {
      groupBy,
      granularity: "hour",
    });
    expect(note()).toBeNull();
  });
});

describe("the Cost tab", () => {
  const cost = (name, unstored) => ({
    total_cost: "2",
    unpriced_requests: 0,
    unstored_requests: unstored,
    breakdown: [
      { name, total_cost: "2", request_count: 5, unpriced_requests: 0 },
    ],
  });

  it.each([
    ["unknown", "unknown"],
    ["Other", "Other"],
  ])("says the requests without a log are under %s", (name, group) => {
    show(CostAnalytics, cost(name, 1), { groupBy: "user_id" });
    expect(note()).toHaveTextContent(
      `1 request in this range has no stored log and is under “${group}”.`,
    );
  });

  it.each(["model", "provider", "api_key_id"])(
    "has no note by %s, which the gateway counts",
    (groupBy) => {
      show(CostAnalytics, cost("a", 3), { groupBy });
      expect(note()).toBeNull();
    },
  );
});

describe("the Models tab", () => {
  const model = (requests, stored) => ({
    model: "gpt-4o",
    provider: "openai",
    request_count: requests,
    stored_requests: stored,
  });

  it.each([
    ["some have no log", model(5, 2), true],
    ["all have one", model(5, 5), false],
    ["the API does not say", model(5, undefined), false],
  ])("says where P95 is from when %s", (_, row, shown) => {
    show(ModelComparison, { models: [row] });
    expect(
      screen.queryAllByText(/P95 latency is from requests with a stored log\./),
    ).toHaveLength(shown ? 1 : 0);
  });
});
