import { palette } from "src/theme/palette";
import { buildChartSeriesColorMap } from "../chartColors";
import React from "react";
import { afterEach, describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor } from "src/utils/test-utils";
import WidgetChart from "../WidgetChart";
import { TABLE_BUCKET_LIMIT, formatLocalBucketTimestamp } from "../widgetUtils";
import {
  AGGREGATION_POLL_MAX_ATTEMPTS,
  AGGREGATION_POLLING_PAUSED_MESSAGE,
  AGGREGATION_POLL_TIMEOUT_MS,
  AGGREGATION_REQUEST_TIMEOUT_MS,
} from "src/utils/queryReadState";
import WidgetPieCharts from "../WidgetPieCharts";
import { NO_DATA_FOR_RANGE_MESSAGE } from "../constants";

const h = vi.hoisted(() => ({
  query: { data: null, isPending: false, isError: false, mutate: vi.fn() },
  apex: vi.fn(),
}));

vi.mock("src/hooks/useDashboards", () => ({
  useDashboardQuery: () => h.query,
}));

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    h.apex(props);
    return (
      <div
        data-testid={`apex-${props.type}`}
        data-series={JSON.stringify(props.series)}
        data-labels={JSON.stringify(props.options?.labels ?? null)}
        data-colors={JSON.stringify(props.options?.colors ?? null)}
        data-yaxis={JSON.stringify(props.options?.yaxis ?? null)}
      />
    );
  },
}));

vi.mock("../ChartLegend", () => ({
  default: (props) => (
    <div
      data-testid="chart-legend"
      data-items={JSON.stringify(props.items)}
      data-colors={JSON.stringify(props.colors)}
    />
  ),
}));

const baseWidget = {
  id: "w-1",
  query_config: {
    metrics: [{ name: "Latency", aggregation: "avg" }],
  },
  chart_config: { chart_type: "line" },
};

const queryResult = (points) => ({
  data: {
    result: {
      query_complete: true,
      query_status: "complete",
      query_sampled: false,
      query_completed_at: "2026-08-03T02:00:00Z",
      metrics: [
        {
          name: "Latency",
          aggregation: "avg",
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
          series: [{ name: "total", data: points }],
        },
      ],
    },
  },
});

const NO_DATA_MESSAGE = /No data available for this time period/i;
const PREPARING_MESSAGE = /Loading results/i;

describe("WidgetChart — empty time-range state", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.query.isPending = false;
    h.query.isError = false;
    h.query.data = null;
  });

  it("shows the empty-range message when the metric's series has zero data points", () => {
    h.query.data = queryResult([]);
    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    expect(screen.getByText(NO_DATA_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByTestId("apex-line")).not.toBeInTheDocument();
  });

  it("renders the chart, not the empty-range message, once the series has data points", () => {
    h.query.data = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 12 },
      { timestamp: "2026-07-09T01:00:00Z", value: 18 },
    ]);
    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
    expect(screen.queryByText(NO_DATA_MESSAGE)).not.toBeInTheDocument();
  });

  it("restores a saved stable-key series selection through the exact-result series builder", () => {
    const response = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 12 },
    ]);
    response.data.result.metrics[0].id = "latency-metric";
    response.data.result.metrics[0].series = [
      {
        name: "us",
        data: [{ timestamp: "2026-07-09T00:00:00Z", value: 12 }],
      },
      {
        name: "eu",
        data: [{ timestamp: "2026-07-09T00:00:00Z", value: 18 }],
      },
    ];
    h.query.data = response;

    render(
      <WidgetChart
        widget={{
          ...baseWidget,
          chart_config: {
            chart_type: "line",
            visible_series: ["latency-metric|avg|eu"],
          },
        }}
        globalDateRange={null}
      />,
    );

    expect(h.apex.mock.calls.at(-1)[0].series.map(({ name }) => name)).toEqual([
      "eu",
    ]);
  });

  it("shows the API's first series by default, not re-ranked by summed buckets", () => {
    // 11 series, one more than the chart shows, in the API's ranked order.
    // "narrow" ranks first but has the lowest bucket sum; summing hides it.
    const response = queryResult([]);
    response.data.result.metrics[0].series = [
      {
        name: "narrow",
        aggregate_value: 99,
        data: [{ timestamp: "2026-07-09T00:00:00Z", value: 99 }],
      },
      ...Array.from({ length: 10 }, (_, i) => ({
        name: `wide-${i + 1}`,
        aggregate_value: 50,
        data: [
          { timestamp: "2026-07-09T00:00:00Z", value: 50 },
          { timestamp: "2026-07-09T01:00:00Z", value: 50 },
        ],
      })),
    ];
    h.query.data = response;

    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    const drawn = h.apex.mock.calls.at(-1)[0].series.map(({ name }) => name);
    expect(drawn).toHaveLength(10);
    expect(drawn).toContain("narrow");
    expect(drawn).not.toContain("wide-10");
  });

  it("hides a group-by's Other by default when 10 values and Other arrive", () => {
    // The API ranks group-by values largest first and sends Other last.
    const response = queryResult([]);
    response.data.result.metrics[0].series = [
      ...Array.from({ length: 10 }, (_, i) => ({
        name: `tier-${i + 1}`,
        aggregate_value: 100 - i,
        data: [{ timestamp: "2026-07-09T00:00:00Z", value: 100 - i }],
      })),
      {
        name: "other",
        aggregate_value: 500,
        data: [{ timestamp: "2026-07-09T00:00:00Z", value: 500 }],
      },
    ];
    h.query.data = response;

    render(
      <WidgetChart
        widget={{
          ...baseWidget,
          query_config: {
            ...baseWidget.query_config,
            group_by: { type: "attribute", key: "customer.tier", limit: 10 },
          },
        }}
        globalDateRange={null}
      />,
    );

    const drawn = h.apex.mock.calls.at(-1)[0].series.map(({ name }) => name);
    expect(drawn).toEqual(Array.from({ length: 10 }, (_, i) => `tier-${i + 1}`));
  });

  it("connects exact line points across null buckets without coercing zeroes", () => {
    h.query.data = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 12 },
      { timestamp: "2026-07-09T01:00:00Z", value: null },
      { timestamp: "2026-07-09T02:00:00Z", value: 0 },
      { timestamp: "2026-07-09T03:00:00Z", value: 18 },
    ]);

    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    const renderedData = h.apex.mock.calls.at(-1)[0].series[0].data;
    expect(renderedData.map((point) => point.y)).toEqual([12, 0, 18]);
    expect(renderedData.map((point) => point.x)).toEqual([
      new Date("2026-07-09T00:00:00Z").getTime(),
      new Date("2026-07-09T02:00:00Z").getTime(),
      new Date("2026-07-09T03:00:00Z").getTime(),
    ]);
    expect(
      h.query.data.data.result.metrics[0].series[0].data[1].value,
    ).toBeNull();
  });

  it("keeps null buckets in table data and renders them as a dash", () => {
    h.query.data = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 12 },
      { timestamp: "2026-07-09T01:00:00Z", value: null },
    ]);

    render(
      <WidgetChart
        widget={{ ...baseWidget, chart_config: { chart_type: "table" } }}
        globalDateRange={null}
      />,
    );

    expect(screen.getByText("-")).toBeInTheDocument();
    expect(
      h.query.data.data.result.metrics[0].series[0].data[1].value,
    ).toBeNull();
    expect(h.apex).not.toHaveBeenCalled();
  });

  it("says how many groups were left out, beside a chart and beside an empty one", () => {
    const withOmitted = (points, count) => {
      const answer = queryResult(points);
      answer.data.result.metrics[0].breakdown_values_omitted = count;
      return answer;
    };
    h.query.data = withOmitted(
      [{ timestamp: "2026-07-09T00:00:00Z", value: 12 }],
      3,
    );
    const { unmount } = render(
      <WidgetChart widget={baseWidget} globalDateRange={null} />,
    );
    expect(h.apex).toHaveBeenCalled();
    expect(
      screen.getByText(/^3 groups with links are not shown/),
    ).toBeInTheDocument();
    unmount();

    h.query.data = withOmitted([], 1);
    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);
    expect(screen.getByText(NO_DATA_MESSAGE)).toBeInTheDocument();
    expect(
      screen.getByText(/^1 group with a link is not shown/),
    ).toBeInTheDocument();
  });

  // Regression guard: hasNoDataForRange must stay ABOVE the metric-card/table/pie/
  // horizontal early returns so those widget types show this message too, instead of
  // falling into their own type-specific render with an empty series.
  it("shows the empty-range message for a pie widget with zero data points, not the pie render", () => {
    h.query.data = queryResult([]);
    const pieWidget = { ...baseWidget, chart_config: { chart_type: "pie" } };
    render(<WidgetChart widget={pieWidget} globalDateRange={null} />);

    expect(screen.getByText(NO_DATA_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByTestId("apex-pie")).not.toBeInTheDocument();
  });
});

describe("WidgetChart — queued exact refresh", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.query.isPending = false;
    h.query.isError = false;
    h.query.data = null;
  });

  afterEach(() => vi.useRealTimers());

  it("never presents the pre-request frame as a completed empty widget", () => {
    h.query.mutate.mockImplementation(() => {});

    render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
      />,
    );

    expect(screen.getByText(PREPARING_MESSAGE)).toBeInTheDocument();
    expect(
      screen.queryByText("No output for the selected inputs."),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(NO_DATA_MESSAGE)).not.toBeInTheDocument();
  });

  it("polls a cold pending read without refresh and settles only on exact completion", async () => {
    vi.useFakeTimers();
    const pendingResponse = {
      data: {
        result: {
          metrics: [],
          query_complete: false,
          query_status: "pending",
          query_sampled: false,
          query_refreshing: true,
        },
      },
    };
    const completedResponse = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 12 },
    ]);
    const onQuerySettled = vi.fn();
    h.query.mutate
      .mockImplementationOnce((_request, options) =>
        options?.onSuccess?.(pendingResponse),
      )
      .mockImplementationOnce((_request, options) =>
        options?.onSuccess?.(completedResponse),
      );

    render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
    );

    expect(h.query.mutate).toHaveBeenCalledOnce();
    expect(screen.getByText(PREPARING_MESSAGE)).toBeInTheDocument();
    expect(onQuerySettled).not.toHaveBeenCalled();

    await act(async () => vi.advanceTimersByTime(1000));

    expect(h.query.mutate).toHaveBeenCalledTimes(2);
    expect(h.query.mutate.mock.calls[1][0]).toEqual(
      expect.objectContaining({
        queryConfig: baseWidget.query_config,
        refresh: false,
        signal: expect.any(Object),
      }),
    );
    expect(onQuerySettled).toHaveBeenCalledOnce();
    expect(onQuerySettled).toHaveBeenCalledWith(
      expect.objectContaining({
        dashboardId: "dashboard-1",
        exact: true,
        updatedAt: new Date("2026-08-03T02:00:00Z"),
      }),
    );
    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
  });

  it("keeps one stable pending state while a background poll is in flight", async () => {
    vi.useFakeTimers();
    const pendingResponse = {
      data: {
        result: {
          metrics: [],
          query_complete: false,
          query_status: "pending",
          query_sampled: false,
          query_refreshing: true,
        },
      },
    };
    h.query.mutate
      .mockImplementationOnce((_request, options) =>
        options?.onSuccess?.(pendingResponse),
      )
      .mockImplementationOnce(() => {});

    const { rerender } = render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
      />,
    );

    expect(screen.getByText(PREPARING_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();

    await act(async () => vi.advanceTimersByTimeAsync(1000));
    expect(h.query.mutate).toHaveBeenCalledTimes(2);

    h.query.isPending = true;
    rerender(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
      />,
    );

    expect(screen.getByText(PREPARING_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  });

  it("renders a complete rollup without reporting it as exact", () => {
    const rollupResponse = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 12 },
    ]);
    Object.assign(rollupResponse.data.result, {
      query_exact: false,
      query_provenance: "materialized_rollup",
    });
    const onQuerySettled = vi.fn();
    h.query.mutate.mockImplementation((_request, options) =>
      options?.onSuccess?.(rollupResponse),
    );

    render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
    );

    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
    expect(onQuerySettled).toHaveBeenCalledWith(
      expect.objectContaining({ exact: false, updatedAt: null }),
    );
  });

  it("keeps cached exact data visible and treats terminal refresh failure as unsettled", async () => {
    vi.useFakeTimers();
    const cachedResponse = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 12 },
    ]);
    cachedResponse.data.result.query_refreshing = true;
    const failedResponse = structuredClone(cachedResponse);
    failedResponse.data.result.query_refreshing = false;
    failedResponse.data.result.query_refresh_failed = true;
    const onQuerySettled = vi.fn();
    h.query.data = cachedResponse;
    h.query.mutate
      .mockImplementationOnce((_request, options) =>
        options?.onSuccess?.(cachedResponse),
      )
      .mockImplementationOnce((_request, options) =>
        options?.onSuccess?.(failedResponse),
      );

    render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
    );

    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
    expect(onQuerySettled).not.toHaveBeenCalled();

    await act(async () => vi.advanceTimersByTime(1000));

    expect(onQuerySettled).toHaveBeenCalledWith(
      expect.objectContaining({ exact: false, updatedAt: null }),
    );
    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
    expect(screen.queryByText(PREPARING_MESSAGE)).not.toBeInTheDocument();
    expect(
      screen.getByText("We couldn't load this data. Please retry in a moment."),
    ).toBeInTheDocument();
  });

  it("stops retrying after three consecutive polling transport failures", async () => {
    vi.useFakeTimers();
    const pendingResponse = {
      data: {
        result: {
          metrics: [],
          query_complete: false,
          query_status: "pending",
          query_sampled: false,
          query_refreshing: true,
        },
      },
    };
    const onQuerySettled = vi.fn();
    h.query.mutate
      .mockImplementationOnce((_request, options) =>
        options?.onSuccess?.(pendingResponse),
      )
      .mockImplementation((_request, options) =>
        options?.onError?.(new Error("transport failed")),
      );

    render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
    );

    await act(async () => vi.advanceTimersByTimeAsync(7_010));

    expect(h.query.mutate).toHaveBeenCalledTimes(4);
    expect(onQuerySettled).toHaveBeenCalledOnce();
    expect(onQuerySettled).toHaveBeenCalledWith(
      expect.objectContaining({ exact: false }),
    );
    expect(
      screen.getByText("We couldn't load this data. Please retry in a moment."),
    ).toBeInTheDocument();

    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(h.query.mutate).toHaveBeenCalledTimes(4);
  });

  it("shows a finite retry state for an immediate transport failure", () => {
    const onQuerySettled = vi.fn();
    h.query.mutate.mockImplementation((_request, options) =>
      options?.onError?.(new Error("transport failed")),
    );

    render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
    );

    expect(screen.queryByText(PREPARING_MESSAGE)).not.toBeInTheDocument();
    expect(
      screen.getByText("We couldn't load this data. Please retry in a moment."),
    ).toBeInTheDocument();
    expect(onQuerySettled).toHaveBeenCalledOnce();
    expect(onQuerySettled).toHaveBeenCalledWith(
      expect.objectContaining({ exact: false, updatedAt: null }),
    );
  });

  it("leaves a cold spinner after the component deadline even when the mutation adapter stays pending", async () => {
    vi.useFakeTimers();
    h.query.isPending = true;
    h.query.mutate.mockImplementation(() => {});
    const onQuerySettled = vi.fn();

    render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
    );

    expect(screen.getByRole("progressbar")).toBeInTheDocument();

    await act(async () =>
      vi.advanceTimersByTimeAsync(AGGREGATION_REQUEST_TIMEOUT_MS),
    );

    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
    expect(
      screen.getByText("We couldn't load this data. Please retry in a moment."),
    ).toBeInTheDocument();
    expect(onQuerySettled).toHaveBeenCalledOnce();
    expect(onQuerySettled).toHaveBeenCalledWith(
      expect.objectContaining({ exact: false, updatedAt: null }),
    );
  });

  it("keeps cached exact data, stops at the finite budget, and resumes on explicit refresh", async () => {
    vi.useFakeTimers();
    const cachedResponse = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 12 },
    ]);
    const pendingResponse = {
      data: {
        result: {
          metrics: [],
          query_complete: false,
          query_status: "pending",
          query_sampled: false,
          query_refreshing: true,
        },
      },
    };
    const onQuerySettled = vi.fn();
    const completedResponse = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 24 },
    ]);
    h.query.data = cachedResponse;
    h.query.mutate.mockImplementation((_request, options) =>
      options?.onSuccess?.(pendingResponse),
    );

    const { rerender } = render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
        refreshRequestId={0}
      />,
    );

    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
    expect(h.query.mutate).toHaveBeenCalledOnce();
    await act(async () => vi.advanceTimersByTimeAsync(500_000));

    const boundedRequestCount = h.query.mutate.mock.calls.length;
    expect(boundedRequestCount).toBeLessThanOrEqual(
      AGGREGATION_POLL_MAX_ATTEMPTS + 1,
    );
    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
    expect(screen.getByText(AGGREGATION_POLLING_PAUSED_MESSAGE)).toBeVisible();
    expect(
      screen.queryByText(
        "We couldn't load this data. Please retry in a moment.",
      ),
    ).not.toBeInTheDocument();
    expect(onQuerySettled).toHaveBeenCalledWith(
      expect.objectContaining({ exact: false, pollingPaused: true }),
    );

    await act(async () => vi.advanceTimersByTimeAsync(500_000));
    expect(h.query.mutate).toHaveBeenCalledTimes(boundedRequestCount);

    h.query.mutate.mockImplementationOnce((_request, options) =>
      options?.onSuccess?.(completedResponse),
    );
    rerender(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
        refreshRequestId={1}
      />,
    );
    await act(async () => vi.advanceTimersByTimeAsync(10));

    expect(h.query.mutate).toHaveBeenCalledTimes(boundedRequestCount + 1);
    expect(onQuerySettled).toHaveBeenCalledWith(
      expect.objectContaining({ exact: true }),
    );
    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
  });

  it("pauses a cold pending widget without turning it into a load failure", async () => {
    vi.useFakeTimers();
    const pendingResponse = {
      data: {
        result: {
          metrics: [],
          query_complete: false,
          query_status: "pending",
          query_sampled: false,
          query_refreshing: true,
        },
      },
    };
    const onQuerySettled = vi.fn();
    h.query.mutate.mockImplementation((_request, options) =>
      options?.onSuccess?.(pendingResponse),
    );

    render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
    );

    await act(async () => vi.advanceTimersByTimeAsync(500_000));

    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
    expect(screen.getByText(AGGREGATION_POLLING_PAUSED_MESSAGE)).toBeVisible();
    expect(
      screen.queryByText(
        "We couldn't load this data. Please retry in a moment.",
      ),
    ).not.toBeInTheDocument();
    expect(onQuerySettled).toHaveBeenCalledWith(
      expect.objectContaining({ exact: false, pollingPaused: true }),
    );
  });

  it("keeps polling a widget the server reports as queued past two windows, then renders it", async () => {
    vi.useFakeTimers();
    const queuedResponse = {
      data: {
        result: {
          metrics: [],
          query_complete: false,
          query_status: "pending",
          query_sampled: false,
          query_refreshing: true,
          query_queued: true,
        },
      },
    };
    const runningResponse = structuredClone(queuedResponse);
    delete runningResponse.data.result.query_queued;
    const completedResponse = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 12 },
    ]);
    const onQuerySettled = vi.fn();
    h.query.mutate.mockImplementation((_request, options) =>
      options?.onSuccess?.(queuedResponse),
    );

    render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
    );

    await act(async () =>
      vi.advanceTimersByTimeAsync(2 * AGGREGATION_POLL_TIMEOUT_MS + 20_000),
    );

    expect(screen.queryByText(AGGREGATION_POLLING_PAUSED_MESSAGE)).toBeNull();
    expect(screen.getByText(PREPARING_MESSAGE)).toBeInTheDocument();
    expect(onQuerySettled).not.toHaveBeenCalled();
    const queuedRequestCount = h.query.mutate.mock.calls.length;
    await act(async () => vi.advanceTimersByTimeAsync(10_000));
    expect(h.query.mutate.mock.calls.length).toBeGreaterThan(
      queuedRequestCount,
    );

    h.query.mutate
      .mockImplementationOnce((_request, options) =>
        options?.onSuccess?.(runningResponse),
      )
      .mockImplementationOnce((_request, options) =>
        options?.onSuccess?.(completedResponse),
      );
    await act(async () => vi.advanceTimersByTimeAsync(20_000));

    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
    expect(screen.queryByText(AGGREGATION_POLLING_PAUSED_MESSAGE)).toBeNull();
    expect(onQuerySettled).toHaveBeenCalledOnce();
    expect(onQuerySettled).toHaveBeenCalledWith(
      expect.objectContaining({ exact: true, pollingPaused: false }),
    );
  });

  it("still pauses a pending widget after one window when the server never reports it as queued", async () => {
    vi.useFakeTimers();
    const pendingResponse = {
      data: {
        result: {
          metrics: [],
          query_complete: false,
          query_status: "pending",
          query_sampled: false,
          query_refreshing: true,
        },
      },
    };
    const onQuerySettled = vi.fn();
    h.query.mutate.mockImplementation((_request, options) =>
      options?.onSuccess?.(pendingResponse),
    );

    render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
    );

    await act(async () =>
      vi.advanceTimersByTimeAsync(AGGREGATION_POLL_TIMEOUT_MS + 10_000),
    );

    expect(screen.getByText(AGGREGATION_POLLING_PAUSED_MESSAGE)).toBeVisible();
    expect(onQuerySettled).toHaveBeenCalledOnce();
    expect(onQuerySettled).toHaveBeenCalledWith(
      expect.objectContaining({ exact: false, pollingPaused: true }),
    );
    const pausedRequestCount = h.query.mutate.mock.calls.length;
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(h.query.mutate).toHaveBeenCalledTimes(pausedRequestCount);
  });

  it("times out an unresolved request while preserving the previous exact snapshot", async () => {
    vi.useFakeTimers();
    const cachedResponse = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 12 },
    ]);
    const onQuerySettled = vi.fn();
    h.query.data = cachedResponse;
    h.query.mutate.mockImplementation(() => {});

    render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
    );

    expect(h.query.mutate).toHaveBeenCalledOnce();
    const requestSignal = h.query.mutate.mock.calls[0][0].signal;
    expect(requestSignal.aborted).toBe(false);
    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
    expect(onQuerySettled).not.toHaveBeenCalled();

    await act(async () =>
      vi.advanceTimersByTimeAsync(AGGREGATION_REQUEST_TIMEOUT_MS),
    );

    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
    expect(
      screen.getByText("We couldn't load this data. Please retry in a moment."),
    ).toBeInTheDocument();
    expect(onQuerySettled).toHaveBeenCalledOnce();
    expect(onQuerySettled).toHaveBeenCalledWith(
      expect.objectContaining({ exact: false, updatedAt: null }),
    );
    expect(requestSignal.aborted).toBe(true);

    await act(async () =>
      vi.advanceTimersByTimeAsync(AGGREGATION_REQUEST_TIMEOUT_MS * 2),
    );
    expect(h.query.mutate).toHaveBeenCalledOnce();
    expect(onQuerySettled).toHaveBeenCalledOnce();
  });

  it("aborts a cold hung request and leaves a finite retry state", async () => {
    vi.useFakeTimers();
    const onQuerySettled = vi.fn();
    h.query.mutate.mockImplementation(() => {});

    render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
    );

    const requestSignal = h.query.mutate.mock.calls[0][0].signal;
    expect(requestSignal.aborted).toBe(false);
    expect(screen.getByText(PREPARING_MESSAGE)).toBeInTheDocument();

    await act(async () =>
      vi.advanceTimersByTimeAsync(AGGREGATION_REQUEST_TIMEOUT_MS),
    );

    expect(requestSignal.aborted).toBe(true);
    expect(screen.queryByText(PREPARING_MESSAGE)).not.toBeInTheDocument();
    expect(
      screen.getByText("We couldn't load this data. Please retry in a moment."),
    ).toBeInTheDocument();
    expect(onQuerySettled).toHaveBeenCalledOnce();
  });

  it("aborts an obsolete request and ignores its late response after the query scope changes", () => {
    const requests = [];
    const callbacks = [];
    const onQuerySettled = vi.fn();
    h.query.mutate.mockImplementation((request, options) => {
      requests.push(request);
      callbacks.push(options);
    });

    const view = render(
      <WidgetChart
        widget={baseWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
    );
    expect(requests).toHaveLength(1);

    const nextWidget = {
      ...baseWidget,
      query_config: {
        metrics: [{ name: "Cost", aggregation: "sum" }],
      },
    };
    view.rerender(
      <WidgetChart
        widget={nextWidget}
        dashboardId="dashboard-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
    );

    expect(requests).toHaveLength(2);
    expect(requests[0].signal.aborted).toBe(true);
    expect(requests[1].signal.aborted).toBe(false);

    act(() => {
      callbacks[0].onSuccess(
        queryResult([{ timestamp: "2026-07-09T00:00:00Z", value: 999 }]),
      );
    });
    expect(onQuerySettled).not.toHaveBeenCalled();

    act(() => {
      callbacks[1].onSuccess(
        queryResult([{ timestamp: "2026-07-09T00:00:00Z", value: 24 }]),
      );
    });
    expect(onQuerySettled).toHaveBeenCalledOnce();
    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
  });
});

describe("WidgetChart — bounded dashboard read state", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.query.isPending = false;
    h.query.isError = false;
    h.query.data = null;
  });

  it("fails a bounded sampled metric closed instead of rendering estimates", () => {
    h.query.data = {
      data: {
        result: {
          metrics: [
            {
              name: "final_status",
              aggregation: "count_distinct",
              query_complete: false,
              query_status: "sampled",
              query_error_code: "sample_limit",
              query_sampling_strategy: "bounded_physical_rows_per_time_bucket",
              query_sampling_interval_seconds: 86400,
              query_sample_limit: 8192,
              query_sample_per_bucket: 128,
              series: [
                {
                  name: "total",
                  data: [{ timestamp: "2026-07-09T00:00:00Z", value: 12 }],
                },
              ],
            },
          ],
        },
      },
    };

    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    expect(screen.getByText(PREPARING_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByTestId("apex-line")).not.toBeInTheDocument();
    expect(h.apex).not.toHaveBeenCalled();
  });

  it.each(["metric", "table", "pie", "bar"])(
    "fails sampled payloads closed for the %s render path",
    (chartType) => {
      h.query.data = {
        data: {
          result: {
            metrics: [
              {
                name: "final_status",
                aggregation: "count_distinct",
                query_complete: false,
                query_status: "sampled",
                query_error_code: "sample_limit",
                query_sampling_strategy:
                  "bounded_physical_rows_per_time_bucket",
                query_sampling_interval_seconds: 86400,
                query_sample_limit: 8192,
                query_sample_per_bucket: 128,
                series: [
                  {
                    name: "total",
                    data: [{ timestamp: "2026-07-09T00:00:00Z", value: 12 }],
                  },
                ],
              },
            ],
          },
        },
      };

      render(
        <WidgetChart
          widget={{ ...baseWidget, chart_config: { chart_type: chartType } }}
          globalDateRange={null}
        />,
      );

      expect(screen.getByText(PREPARING_MESSAGE)).toBeInTheDocument();
      expect(h.apex).not.toHaveBeenCalled();
    },
  );

  it("does not plot a malformed sampled metric even when it contains points", () => {
    h.query.data = {
      data: {
        result: {
          metrics: [
            {
              name: "Latency",
              aggregation: "avg",
              query_complete: false,
              query_status: "sampled",
              query_error_code: "query_failed",
              query_sampling_strategy: "bounded_physical_rows_per_time_bucket",
              query_sampling_interval_seconds: 86400,
              query_sample_limit: 8192,
              query_sample_per_bucket: 128,
              series: [
                {
                  name: "total",
                  data: [{ timestamp: "2026-07-09T00:00:00Z", value: 999 }],
                },
              ],
            },
          ],
        },
      },
    };

    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    expect(screen.getByText(PREPARING_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByTestId("apex-line")).not.toBeInTheDocument();
    expect(h.apex).not.toHaveBeenCalled();
  });

  it("does not plot a degraded read-budget metric as exact data", () => {
    h.query.data = {
      data: {
        result: {
          metrics: [
            {
              name: "Latency",
              aggregation: "avg",
              query_complete: false,
              query_status: "degraded",
              query_error_code: "read_budget_exceeded",
              series: [
                {
                  name: "total",
                  data: [{ timestamp: "2026-07-09T00:00:00Z", value: 999 }],
                },
              ],
            },
          ],
        },
      },
    };

    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    expect(screen.getByText(PREPARING_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByTestId("apex-line")).not.toBeInTheDocument();
    expect(h.apex).not.toHaveBeenCalled();
  });

  it.each([
    [
      "sampled",
      {
        query_complete: false,
        query_status: "sampled",
        query_error_code: "sample_limit",
        query_sampling_strategy: "bounded_physical_rows_per_time_bucket",
        query_sampling_interval_seconds: 86400,
        query_sample_limit: 8192,
        query_sample_per_bucket: 128,
      },
    ],
    [
      "degraded",
      {
        query_complete: false,
        query_status: "degraded",
        query_error_code: "read_budget_exceeded",
      },
    ],
    ["error", { queryReadState: "error" }],
  ])(
    "fails the whole widget closed for complete + %s metrics",
    (_, unavailableState) => {
      const metricPoint = {
        name: "total",
        data: [{ timestamp: "2026-07-09T00:00:00Z", value: 12 }],
      };
      h.query.data = {
        data: {
          result: {
            metrics: [
              {
                name: "Latency",
                aggregation: "avg",
                query_complete: true,
                query_status: "complete",
                query_sampled: false,
                series: [metricPoint],
              },
              {
                name: "Cost",
                aggregation: "sum",
                ...unavailableState,
                series: [
                  {
                    ...metricPoint,
                    data: [{ ...metricPoint.data[0], value: 999 }],
                  },
                ],
              },
            ],
          },
        },
      };

      render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

      expect(screen.getByText(PREPARING_MESSAGE)).toBeInTheDocument();
      expect(screen.queryByTestId("apex-line")).not.toBeInTheDocument();
      expect(h.apex).not.toHaveBeenCalled();
    },
  );

  it("keeps the last exact chart when a manual refresh returns sampled data", async () => {
    const exactResponse = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 12 },
      { timestamp: "2026-07-09T01:00:00Z", value: null },
    ]);
    const sampledResponse = {
      data: {
        result: {
          metrics: [
            {
              name: "Latency",
              aggregation: "avg",
              query_complete: false,
              query_status: "sampled",
              query_error_code: "sample_limit",
              query_sampling_strategy: "bounded_physical_rows_per_time_bucket",
              query_sampling_interval_seconds: 3600,
              query_sample_limit: 8192,
              query_sample_per_bucket: 128,
              series: [
                {
                  name: "total",
                  data: [{ timestamp: "2026-07-09T00:00:00Z", value: 999 }],
                },
              ],
            },
          ],
        },
      },
    };
    let response = exactResponse;
    h.query.data = exactResponse;
    h.query.mutate.mockImplementation((_request, options) => {
      options?.onSuccess?.(response);
    });

    const { rerender } = render(
      <WidgetChart
        widget={baseWidget}
        globalDateRange={null}
        refreshRequestId={0}
      />,
    );
    expect(h.apex.mock.calls.at(-1)[0].series[0].data[0].y).toBe(12);

    response = sampledResponse;
    rerender(
      <WidgetChart
        widget={baseWidget}
        globalDateRange={null}
        refreshRequestId={1}
      />,
    );

    await waitFor(() => expect(h.query.mutate).toHaveBeenCalledTimes(2));
    expect(h.apex.mock.calls.at(-1)[0].series[0].data[0].y).toBe(12);
    expect(h.apex.mock.calls.at(-1)[0].series[0].data).toHaveLength(1);
    expect(
      exactResponse.data.result.metrics[0].series[0].data[1].value,
    ).toBeNull();
    expect(h.query.mutate.mock.calls.at(-1)[0]).toEqual(
      expect.objectContaining({
        queryConfig: baseWidget.query_config,
        refresh: true,
        signal: expect.any(Object),
      }),
    );
    await waitFor(() =>
      expect(screen.queryByText(/sampled estimates/i)).not.toBeInTheDocument(),
    );
    expect(screen.queryByText(PREPARING_MESSAGE)).not.toBeInTheDocument();
  });

  it("keeps the last exact chart on a relative-range manual refresh when the refresh read is not exact", async () => {
    const exactResponse = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 42 },
    ]);
    const sampledResponse = {
      data: {
        result: {
          metrics: [
            {
              name: "Latency",
              aggregation: "avg",
              query_complete: false,
              query_status: "sampled",
              series: [
                {
                  name: "total",
                  data: [{ timestamp: "2026-07-09T00:00:00Z", value: 999 }],
                },
              ],
            },
          ],
        },
      },
    };
    let response = exactResponse;
    h.query.data = exactResponse;
    h.query.mutate.mockImplementation((_request, options) => {
      options?.onSuccess?.(response);
    });

    const initialRange = {
      start: "2026-07-02T10:00:00.000Z",
      end: "2026-07-09T10:00:00.000Z",
    };
    const refreshedRange = {
      start: "2026-07-02T10:05:00.000Z",
      end: "2026-07-09T10:05:00.000Z",
    };
    const switchedRange = {
      start: "2026-06-09T10:05:00.000Z",
      end: "2026-07-09T10:05:00.000Z",
    };

    const { rerender } = render(
      <WidgetChart
        widget={baseWidget}
        globalDateRange={initialRange}
        refreshRequestId={0}
      />,
    );
    expect(h.apex.mock.calls.at(-1)[0].series[0].data[0].y).toBe(42);

    // Manual refresh moves the relative preset window forward and increments refreshRequestId.
    response = sampledResponse;
    rerender(
      <WidgetChart
        widget={baseWidget}
        globalDateRange={refreshedRange}
        refreshRequestId={1}
      />,
    );

    await waitFor(() => expect(h.query.mutate).toHaveBeenCalledTimes(2));
    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
    expect(h.apex.mock.calls.at(-1)[0].series[0].data[0].y).toBe(42);

    // Switching to a different range without a manual refresh must NOT keep the old chart.
    rerender(
      <WidgetChart
        widget={baseWidget}
        globalDateRange={switchedRange}
        refreshRequestId={1}
      />,
    );
    await waitFor(() => expect(h.query.mutate).toHaveBeenCalledTimes(3));
    expect(screen.queryByTestId("apex-line")).toBeNull();
  });
});

// A pie must never combine unrelated metrics into one donut. With a breakdown
// each metric gets its own pie; without one, render the per-metric scalar cards.
describe("WidgetChart — pie with multiple metrics", () => {
  const pt = (value, hour = 0) => ({
    timestamp: `2026-07-09T0${hour}:00:00Z`,
    value,
  });

  const multiMetricResult = (metrics) => ({
    data: {
      result: {
        query_complete: true,
        query_status: "complete",
        query_sampled: false,
        query_completed_at: "2026-08-26T00:00:00Z",
        metrics: metrics.map((metric) => ({
          ...metric,
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
        })),
      },
    },
  });

  const pieWidget = (metrics, breakdowns = []) => ({
    id: "w-pie",
    query_config: { metrics, breakdowns },
    chart_config: { chart_type: "pie" },
  });

  beforeEach(() => {
    vi.clearAllMocks();
    h.query.isPending = false;
    h.query.isError = false;
    h.query.data = null;
  });

  it.each([
    [true, "hides the total and says how many values are shown"],
    [false, "shows the total when the breakdown is complete"],
  ])("capped breakdown=%s: %s", (truncated) => {
    h.query.data = multiMetricResult([
      {
        name: "Traces",
        aggregation: "count",
        unit: "",
        series: Array.from({ length: 100 }, (_, i) => ({
          name: `user-${i}`,
          data: [pt(1)],
        })),
        ...(truncated && {
          series_total: 150,
          series_truncated: true,
          series_shown: 100,
        }),
      },
    ]);
    render(
      <WidgetChart
        widget={pieWidget(
          [{ name: "Traces", aggregation: "count" }],
          [{ name: "user" }],
        )}
        globalDateRange={null}
      />,
    );

    const caption = screen.queryByText(
      "Top 100 of 150 values; total not shown",
    );
    if (truncated) expect(caption).toBeInTheDocument();
    else expect(caption).not.toBeInTheDocument();

    const donutCalls = h.apex.mock.calls.filter(([p]) => p.type === "donut");
    const { labels } = donutCalls.at(-1)[0].options.plotOptions.pie.donut;
    expect(labels.total.show).toBe(!truncated);
    expect(labels.value.show).toBe(!truncated);
  });

  it("renders one donut per metric when three metrics are broken down", () => {
    h.query.data = multiMetricResult([
      {
        name: "Tokens",
        aggregation: "avg",
        unit: "tokens",
        series: [
          { name: "proj-a", data: [pt(10), pt(20, 1)] },
          { name: "proj-b", data: [pt(30), pt(40, 1)] },
        ],
      },
      {
        name: "Input Tokens",
        aggregation: "avg",
        unit: "tokens",
        series: [
          { name: "proj-a", data: [pt(5), pt(7, 1)] },
          { name: "proj-b", data: [pt(9), pt(11, 1)] },
        ],
      },
      {
        name: "Latency",
        aggregation: "max",
        unit: "ms",
        series: [
          { name: "proj-a", data: [pt(100), pt(200, 1)] },
          { name: "proj-b", data: [pt(300), pt(400, 1)] },
        ],
      },
    ]);
    render(
      <WidgetChart
        widget={pieWidget(
          [
            { name: "Tokens", aggregation: "avg" },
            { name: "Input Tokens", aggregation: "avg" },
            { name: "Latency", aggregation: "max" },
          ],
          [{ name: "project" }],
        )}
        globalDateRange={null}
      />,
    );

    const donuts = screen.getAllByTestId("apex-donut");
    expect(donuts).toHaveLength(3);

    // Each donut holds ONLY its own metric's slices, valued by that metric's
    // own aggregation: avg for the token metrics, max for latency.
    const seriesOf = (el) => JSON.parse(el.getAttribute("data-series"));
    const labelsOf = (el) => JSON.parse(el.getAttribute("data-labels"));
    expect(donuts.map(seriesOf)).toEqual([
      [15, 35],
      [6, 10],
      [200, 400],
    ]);
    donuts.forEach((d) => expect(labelsOf(d)).toEqual(["proj-a", "proj-b"]));
  });

  it("renders a single donut for one metric broken down, the case that is already correct", () => {
    h.query.data = multiMetricResult([
      {
        name: "Latency",
        aggregation: "avg",
        unit: "ms",
        series: [
          { name: "proj-a", data: [pt(100), pt(200, 1)] },
          { name: "proj-b", data: [pt(300), pt(400, 1)] },
        ],
      },
    ]);
    render(
      <WidgetChart
        widget={pieWidget(
          [{ name: "Latency", aggregation: "avg" }],
          [{ name: "project" }],
        )}
        globalDateRange={null}
      />,
    );

    const donuts = screen.getAllByTestId("apex-donut");
    expect(donuts).toHaveLength(1);
    expect(JSON.parse(donuts[0].getAttribute("data-series"))).toEqual([
      150, 350,
    ]);
  });

  it("falls back to per-metric numbers instead of full circles when there is no breakdown", () => {
    h.query.data = multiMetricResult([
      {
        name: "Tokens",
        aggregation: "sum",
        unit: "tokens",
        series: [{ name: "total", data: [pt(10), pt(20, 1)] }],
      },
      {
        name: "Latency",
        aggregation: "max",
        unit: "ms",
        series: [{ name: "total", data: [pt(100), pt(200, 1)] }],
      },
    ]);
    render(
      <WidgetChart
        widget={pieWidget([
          { name: "Tokens", aggregation: "sum" },
          { name: "Latency", aggregation: "max" },
        ])}
        globalDateRange={null}
      />,
    );

    expect(screen.queryByTestId("apex-donut")).not.toBeInTheDocument();
    // sum of buckets for Tokens, max of buckets for Latency — each formatted
    // in its OWN unit, not a blanked shared mixed-unit config.
    expect(screen.getByText("30.00 tokens")).toBeInTheDocument();
    expect(screen.getByText("200.00 ms")).toBeInTheDocument();
  });

  it("keeps every metric's slices when the flat series list exceeds the global top-10 cap", () => {
    // 2 metrics x 6 breakdown values = 12 series. A global top-10 filter would
    // starve the lower-valued metric; the per-metric cap must apply instead.
    const bd = (n) => `p${n}`;
    h.query.data = multiMetricResult([
      {
        name: "Big",
        aggregation: "sum",
        unit: "tokens",
        series: Array.from({ length: 6 }, (_, i) => ({
          name: bd(i),
          data: [pt((i + 1) * 100)],
        })),
      },
      {
        name: "Small",
        aggregation: "sum",
        unit: "tokens",
        series: Array.from({ length: 6 }, (_, i) => ({
          name: bd(i),
          data: [pt(i + 1)],
        })),
      },
    ]);
    render(
      <WidgetChart
        widget={pieWidget(
          [
            { name: "Big", aggregation: "sum" },
            { name: "Small", aggregation: "sum" },
          ],
          [{ name: "project" }],
        )}
        globalDateRange={null}
      />,
    );

    const donuts = screen.getAllByTestId("apex-donut");
    expect(donuts).toHaveLength(2);
    const seriesOf = (el) => JSON.parse(el.getAttribute("data-series"));
    expect(seriesOf(donuts[0])).toHaveLength(6);
    expect(seriesOf(donuts[1])).toHaveLength(6);
    expect(seriesOf(donuts[1])).toEqual([1, 2, 3, 4, 5, 6]);
  });

  it("keeps a panel for an all-zero metric instead of silently dropping it", () => {
    // A metric the user added must never just vanish — that reads as the add
    // having failed. Real case: traces that record no time-to-first-token.
    h.query.data = multiMetricResult([
      {
        name: "Latency",
        aggregation: "avg",
        unit: "ms",
        series: [
          { name: "proj-a", data: [pt(100)] },
          { name: "proj-b", data: [pt(300)] },
        ],
      },
      {
        name: "Time to First Token",
        aggregation: "median",
        unit: "ms",
        series: [
          { name: "proj-a", data: [pt(0)] },
          { name: "proj-b", data: [pt(0)] },
        ],
      },
    ]);
    render(
      <WidgetChart
        widget={pieWidget(
          [
            { name: "Latency", aggregation: "avg" },
            { name: "Time to First Token", aggregation: "median" },
          ],
          [{ name: "project" }],
        )}
        globalDateRange={null}
      />,
    );

    // One drawable ring, and the zero metric still has its own labelled panel.
    expect(screen.getAllByTestId("apex-donut")).toHaveLength(1);
    expect(
      screen.getByText("Nothing to chart for this metric"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Time to First Token \(median\)/),
    ).toBeInTheDocument();
  });

  it("shows the no-data message rather than a blank canvas when every bucket is null", () => {
    h.query.data = multiMetricResult([
      {
        name: "Tokens",
        aggregation: "avg",
        unit: "tokens",
        series: [
          { name: "proj-a", data: [pt(null), pt(null, 1)] },
          { name: "proj-b", data: [pt(null), pt(null, 1)] },
        ],
      },
    ]);
    render(
      <WidgetChart
        widget={pieWidget(
          [{ name: "Tokens", aggregation: "avg" }],
          [{ name: "project" }],
        )}
        globalDateRange={null}
      />,
    );

    expect(screen.queryByTestId("apex-donut")).not.toBeInTheDocument();
    expect(screen.getByText(NO_DATA_MESSAGE)).toBeInTheDocument();
  });
});

// Review comment 4 on PR #2074: the guard lived at one of the two call sites,
// so the editor and the saved widget answered all-null data differently.
describe("WidgetPieCharts — nothing to draw in any metric", () => {
  const group = (metricIndex, metricName, hasValues, slices = []) => ({
    metricIndex,
    metricName,
    aggregation: "sum",
    unit: "",
    hasValues,
    slices,
  });
  const renderPies = (groups) =>
    render(
      <WidgetPieCharts
        groups={groups}
        colorFor={() => "#000000"}
        baseFormatConfig={{}}
        fallbackDecimals={2}
      />,
    );

  it("shows a single no-data message, not one panel per metric", () => {
    renderPies([group(0, "Tokens", false), group(1, "Latency", false)]);
    expect(screen.getByText(NO_DATA_FOR_RANGE_MESSAGE)).toBeInTheDocument();
    expect(
      screen.queryAllByText(/Nothing to chart for this metric/),
    ).toHaveLength(0);
  });

  it("still renders per-metric panels when one metric has data", () => {
    renderPies([
      group(0, "Tokens", true, [{ name: "alpha", value: 5 }]),
      group(1, "Latency", false),
    ]);
    expect(screen.queryByText(NO_DATA_FOR_RANGE_MESSAGE)).toBeNull();
    expect(
      screen.getByText(/Nothing to chart for this metric/),
    ).toBeInTheDocument();
  });
});

// Regression guard for TH-7679. The legend used to be handed the raw palette and
// index it positionally (COLORS[i]), while the lines were coloured by a hash of
// the series name — so swatch and line agreed only by coincidence. Both must now
// come from the same per-name lookup.
describe("WidgetChart — legend swatches match the plotted line colours", () => {
  const multiSeriesResult = (aggregations) => ({
    data: {
      result: {
        query_complete: true,
        query_status: "complete",
        query_sampled: false,
        query_completed_at: "2026-08-03T02:00:00Z",
        metrics: aggregations.map((aggregation) => ({
          name: "Latency",
          aggregation,
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
          series: [
            {
              name: "total",
              data: [
                { timestamp: "2026-07-09T00:00:00Z", value: 12 },
                { timestamp: "2026-07-09T01:00:00Z", value: 18 },
              ],
            },
          ],
        })),
      },
    },
  });

  const multiWidget = (aggregations) => ({
    ...baseWidget,
    query_config: {
      metrics: aggregations.map((aggregation) => ({
        name: "Latency",
        aggregation,
      })),
    },
  });

  beforeEach(() => {
    vi.clearAllMocks();
    h.query.isPending = false;
    h.query.isError = false;
    h.query.data = null;
  });

  it("gives the legend exactly the colours the chart draws the lines with", () => {
    const aggs = ["p95", "p99", "p50"];
    h.query.data = multiSeriesResult(aggs);
    render(<WidgetChart widget={multiWidget(aggs)} globalDateRange={null} />);

    const legend = screen.getByTestId("chart-legend");
    const chart = screen.getByTestId("apex-line");

    const legendColors = JSON.parse(legend.getAttribute("data-colors"));
    const lineColors = JSON.parse(chart.getAttribute("data-colors"));

    expect(legendColors).toEqual(lineColors);
  });

  it("keeps swatch and line aligned per series name, not per position", () => {
    const aggs = ["p95", "p99", "p50"];
    h.query.data = multiSeriesResult(aggs);
    render(<WidgetChart widget={multiWidget(aggs)} globalDateRange={null} />);

    const legend = screen.getByTestId("chart-legend");
    const items = JSON.parse(legend.getAttribute("data-items"));
    const legendColors = JSON.parse(legend.getAttribute("data-colors"));
    const lineColors = JSON.parse(
      screen.getByTestId("apex-line").getAttribute("data-colors"),
    );

    expect(items).toEqual(["Latency (p95)", "Latency (p99)", "Latency (p50)"]);
    items.forEach((_, i) => {
      expect(legendColors[i]).toBe(lineColors[i]);
    });
    // The names above hash away from the identity mapping, so a positional
    // legend would disagree here — that is exactly the bug being guarded.
    expect(new Set(legendColors).size).toBe(items.length);
  });
});

// TH-7680: the y-axis left dead space above the data because ApexCharts rounded
// the max onto its own coarse ladder. Auto-scaling fills only the sides the user
// left empty in Threshold Bounds.
describe("WidgetChart — auto-scaled y-axis (TH-7680)", () => {
  const at = (hour, value) => ({
    timestamp: `2026-07-09T${String(hour).padStart(2, "0")}:00:00Z`,
    value,
  });

  const yaxisOf = (type = "line") =>
    JSON.parse(screen.getByTestId(`apex-${type}`).getAttribute("data-yaxis"));

  const renderWith = (axis_config) => {
    h.query.data = queryResult([at(0, 219), at(1, 7043), at(2, 1500)]);
    render(
      <WidgetChart
        widget={{
          ...baseWidget,
          chart_config: {
            ...baseWidget.chart_config,
            ...(axis_config ? { axis_config } : {}),
          },
        }}
        globalDateRange={null}
      />,
    );
  };

  const renderTyped = (chart_type, values, axis_config) => {
    h.query.data = queryResult(values.map((v, i) => at(i, v)));
    render(
      <WidgetChart
        widget={{
          ...baseWidget,
          chart_config: {
            ...baseWidget.chart_config,
            chart_type,
            ...(axis_config ? { axis_config } : {}),
          },
        }}
        globalDateRange={null}
      />,
    );
  };

  beforeEach(() => {
    vi.clearAllMocks();
    h.query.isPending = false;
    h.query.isError = false;
    h.query.data = null;
  });

  it("tightens the max to fit the data when no bounds are set", () => {
    renderWith(null);
    expect(yaxisOf()).toMatchObject({ min: 0, max: 7500 });
  });

  it("lets a typed max win over auto-scaling", () => {
    renderWith({ left_y: { max: "50000" } });
    expect(yaxisOf().max).toBe(50000);
  });

  // 100 sits below the series floor (219), so it clips nothing and survives
  // the Out of Bounds widening — this is the per-side mix, not the widening.
  // The auto max is re-derived from the typed min, so the step stays round
  // (100 / 1600 / 3100 ...) rather than 100 / 1580 / 3060 against a 7500 cap.
  it("mixes a typed min with an auto max, per side", () => {
    renderWith({ left_y: { min: "100" } });
    expect(yaxisOf()).toMatchObject({ min: 100, max: 7600 });
  });

  it("ignores a non-numeric bound rather than passing NaN to the chart", () => {
    renderWith({ left_y: { max: "abc" } });
    expect(yaxisOf().max).toBe(7500);
  });

  // "Out of Bounds: Visible" has to mean what it says: a typed bound that would
  // cut data off is widened so every point stays on the chart. Hidden keeps the
  // bound as a hard cap and clips. Data peaks at 7043.
  it("widens a typed max that would clip data when Out of Bounds is Visible", () => {
    renderWith({ left_y: { max: "5000", out_of_bounds: "visible" } });
    const { max } = yaxisOf();
    expect(max === undefined || max >= 7043).toBe(true);
  });

  it("clips at the typed max when Out of Bounds is Hidden", () => {
    renderWith({ left_y: { max: "5000", out_of_bounds: "hidden" } });
    expect(yaxisOf().max).toBe(5000);
  });

  it("leaves a typed max alone when no data falls outside it", () => {
    renderWith({ left_y: { max: "50000", out_of_bounds: "visible" } });
    expect(yaxisOf().max).toBe(50000);
  });

  it("widens a typed min that would clip data when Out of Bounds is Visible", () => {
    renderWith({ left_y: { min: "2000", out_of_bounds: "visible" } });
    const { min } = yaxisOf();
    expect(min === undefined || min <= 219).toBe(true);
  });

  // Nothing can be out of bounds when no bounds are typed, so the toggle has
  // nothing to act on and auto-scaling applies either way.
  it("auto-scales regardless of the toggle when no bounds are typed", () => {
    renderWith({ left_y: { out_of_bounds: "hidden" } });
    expect(yaxisOf().max).toBe(7500);
  });

  // A band sitting well above zero cannot be zero-anchored without wasting more
  // space than it saves, and handing it to ApexCharts draws it on a 190-290
  // axis off the coarse {1,2,5,10} ladder. Fit the band where it sits instead.
  it("fits a band that sits well above zero, rather than leaving it to ApexCharts", () => {
    h.query.data = queryResult([at(0, 190), at(1, 250), at(2, 210)]);
    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);
    expect(yaxisOf()).toMatchObject({ min: 180, max: 255 });
  });

  // Bars lie about the data if their baseline isn't zero — a fitted 180-255
  // axis draws a 250 bar as though it were 70. Column charts must stay
  // anchored at zero even though lines on the same band get the fitted look.
  it("anchors a column chart at zero instead of fitting the band", () => {
    renderTyped("column", [190, 210, 250]);
    expect(yaxisOf("bar")).toMatchObject({ min: 0, max: 250 });
  });

  it("still fits the same band on a line chart", () => {
    renderTyped("line", [190, 210, 250]);
    expect(yaxisOf("line")).toMatchObject({ min: 180, max: 255 });
  });

  // TH-7680 review: the warning used to read the typed bound directly,
  // regardless of Out of Bounds — so a bound widened away by "Visible" still
  // replaced the chart with "Adjust bounds to see your data" even though
  // every point renders fine. It must judge from the same resolved axis
  // driving the chart above.
  it("renders the chart, not the warning, when a clipping bound is widened by Visible", () => {
    renderWith({ left_y: { max: "100", out_of_bounds: "visible" } });
    expect(screen.queryByText(/Adjust bounds/)).toBeNull();
    expect(yaxisOf().max).toBe(7500);
  });

  it("replaces the chart with the warning when Hidden clips every point", () => {
    renderWith({ left_y: { max: "100", out_of_bounds: "hidden" } });
    expect(screen.getByText(/maximum \(100\)/)).toBeInTheDocument();
  });
});

// TH-7680 follow-up: the dual-axis branch is chosen from the series that are
// actually drawn. Hiding the only right-assigned series from the legend must
// drop back to the single-axis branch, or the left axis quietly switches
// scaling mode — same data, different axis, from a legend click.
describe("WidgetChart — dual axis follows the visible series (TH-7680)", () => {
  const at = (hour, value) => ({
    timestamp: `2026-07-09T${String(hour).padStart(2, "0")}:00:00Z`,
    value,
  });

  // The bounded-read contract landed after this suite was written: a metric
  // without a complete read state is treated as non-renderable, so the widget
  // shows "Loading results…" and never reaches the axis code under test.
  const metric = (aggregation, values) => ({
    name: "Latency",
    aggregation,
    query_complete: true,
    query_status: "complete",
    query_sampled: false,
    series: [{ name: "total", data: values.map((v, i) => at(i, v)) }],
  });

  const dualWidget = (visibleSeries, chart_type = "line") => ({
    id: "w-1",
    query_config: {
      metrics: [
        { name: "Latency", aggregation: "avg" },
        { name: "Latency", aggregation: "p95" },
      ],
    },
    chart_config: {
      chart_type,
      axis_config: { right_y: { visible: true }, series_axis: { 1: "right" } },
      ...(visibleSeries ? { visible_series: visibleSeries } : {}),
    },
  });

  const yaxisOf = (type = "line") =>
    JSON.parse(screen.getByTestId(`apex-${type}`).getAttribute("data-yaxis"));

  beforeEach(() => {
    vi.clearAllMocks();
    h.query.isPending = false;
    h.query.isError = false;
    h.query.data = null;
    // Left peaks at 7043, right is a narrow 41-51 band.
    h.query.data = {
      data: {
        result: {
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
          query_completed_at: "2026-08-03T02:00:00Z",
          metrics: [
            metric("avg", [219, 7043, 1500]),
            metric("p95", [41, 45, 51]),
          ],
        },
      },
    };
  });

  it("gives each side its own scale while both are visible", () => {
    render(<WidgetChart widget={dualWidget()} globalDateRange={null} />);
    const yaxis = yaxisOf();
    expect(Array.isArray(yaxis)).toBe(true);
    expect(yaxis[0].max).not.toBe(yaxis[1].max);
    // The narrow right band must still fit inside its own axis.
    expect(yaxis[1].max).toBeGreaterThanOrEqual(51);
  });

  it("returns to single-axis scaling when the right series is hidden", () => {
    render(
      <WidgetChart
        widget={dualWidget(["|avg|total"])}
        globalDateRange={null}
      />,
    );
    const yaxis = yaxisOf();
    expect(Array.isArray(yaxis)).toBe(false);
    // Identical to the plain single-axis widget on the same data.
    expect(yaxis).toMatchObject({ min: 0, max: 7500 });
  });

  it("anchors every entry of a dual-axis column chart at zero", () => {
    render(
      <WidgetChart
        widget={dualWidget(undefined, "column")}
        globalDateRange={null}
      />,
    );
    expect(yaxisOf("bar").every((y) => y.min === 0)).toBe(true);
  });
});

describe("WidgetChart — dense-series budget (TH-7757)", () => {
  const pointsAt = (count, { everyNthHasValue = 1 } = {}) =>
    Array.from({ length: count }, (_, i) => ({
      timestamp: new Date(Date.UTC(2026, 6, 9) + i * 60_000).toISOString(),
      value: i % everyNthHasValue === 0 ? 1 : null,
    }));

  const lastChart = () => h.apex.mock.calls.at(-1)[0];

  it("animates a chart that stays within the budget", () => {
    h.query.data = queryResult(pointsAt(120));
    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    expect(lastChart().options.chart.animations).toMatchObject({
      enabled: true,
      speed: 400,
    });
    // Sparse series get one resting marker per point.
    expect(lastChart().options.markers.size).toBeGreaterThan(0);
  });

  it("draws a dense chart in one static pass", () => {
    h.query.data = queryResult(pointsAt(1200));
    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    expect(lastChart().options.chart.animations.enabled).toBe(false);
  });

  it("draws no resting markers on a dense series", () => {
    // Apex draws a node per point for any series with a marker size, and any
    // `discrete` entry makes it do so for every series, so only a zero size
    // keeps those nodes out of the DOM.
    h.query.data = queryResult(pointsAt(1200));
    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    const { markers } = lastChart().options;
    expect(markers.size).toEqual([0]);
    expect(markers.discrete ?? []).toHaveLength(0);
  });

  it("keeps the markers of a sparse series that shares a chart with a dense one", () => {
    const sparse = pointsAt(1200).map((point, i) => ({
      ...point,
      value: i % 100 === 0 ? 2 : null,
    }));
    h.query.data = queryResult(pointsAt(1200));
    h.query.data.data.result.metrics[0].series.push({
      name: "sparse",
      data: sparse,
    });
    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    expect(lastChart().options.markers.size).toEqual([0, 5]);
  });

  it("finds the hovered point by position once dense series lose their markers", () => {
    // An intersecting line tooltip only opens over a marker node, so a series
    // without markers would have no tooltip at all.
    h.query.data = queryResult(pointsAt(1200));
    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);
    expect(lastChart().options.tooltip.intersect).toBe(false);
  });

  it("keeps the intersecting tooltip while every point has a marker", () => {
    h.query.data = queryResult(pointsAt(120));
    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);
    expect(lastChart().options.tooltip.intersect).toBe(true);
  });

  it("still marks the hovered point on a dense chart", () => {
    h.query.data = queryResult(pointsAt(1200));
    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    expect(lastChart().options.markers.hover.size).toBeGreaterThan(0);
  });

  it("plots every point it was given even when the animation is dropped", () => {
    h.query.data = queryResult(pointsAt(1200));
    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    expect(lastChart().series[0].data).toHaveLength(1200);
  });

  it("charges the budget after empty buckets are dropped, not before", () => {
    // 2,000 minute buckets, 20 of them observed: the chart plots 20 points and
    // stays well inside the budget.
    h.query.data = queryResult(pointsAt(2000, { everyNthHasValue: 100 }));
    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    expect(lastChart().series[0].data).toHaveLength(20);
    expect(lastChart().options.chart.animations.enabled).toBe(true);
    expect(lastChart().options.markers.size).toBeGreaterThan(0);
  });
});

describe("WidgetChart — stacked tooltip (TH-7757)", () => {
  const lastChart = () => h.apex.mock.calls.at(-1)[0];

  it("prints a dash, not zero, for a series that did not report the bucket", () => {
    h.query.data = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 10 },
      { timestamp: "2026-07-09T01:00:00Z", value: null },
    ]);
    h.query.data.data.result.metrics[0].series.push({
      name: "other",
      data: [
        { timestamp: "2026-07-09T00:00:00Z", value: 0 },
        { timestamp: "2026-07-09T01:00:00Z", value: 4 },
      ],
    });
    render(
      <WidgetChart
        widget={{
          ...baseWidget,
          chart_config: { chart_type: "stacked_column" },
        }}
        globalDateRange={null}
      />,
    );

    const { series, options } = lastChart();
    const format = (seriesIndex, dataPointIndex) =>
      options.tooltip.y.formatter(series[seriesIndex].data[dataPointIndex].y, {
        seriesIndex,
        dataPointIndex,
        w: { config: { series } },
      });
    expect(format(0, 1)).toBe("-");
    expect(format(1, 0)).not.toBe("-");
    expect(format(0, 0)).not.toBe("-");
  });
});

describe("WidgetChart — table bucket pruning (TH-7757)", () => {
  const bucketsSpanning = (count, valueAt) =>
    Array.from({ length: count }, (_, i) => ({
      timestamp: new Date(Date.UTC(2026, 6, 9) + i * 60_000).toISOString(),
      value: valueAt(i),
    }));

  const tableWidget = {
    ...baseWidget,
    chart_config: { chart_type: "table" },
  };

  const bodyRowCount = () => document.querySelectorAll("tbody tr").length;

  it("renders one row per bucket while the table is short enough to read", () => {
    h.query.data = queryResult(bucketsSpanning(30, (i) => (i % 3 ? null : i)));
    render(<WidgetChart widget={tableWidget} globalDateRange={null} />);

    expect(bodyRowCount()).toBe(30);
  });

  it("drops empty buckets from a minute-granularity range", () => {
    // 2,000 buckets, 20 observed: the reader gets the 20 that carry data.
    h.query.data = queryResult(
      bucketsSpanning(2000, (i) => (i % 100 === 0 ? i : null)),
    );
    render(<WidgetChart widget={tableWidget} globalDateRange={null} />);

    expect(bodyRowCount()).toBe(20);
  });

  it("caps a dense range instead of rendering every bucket", () => {
    h.query.data = queryResult(bucketsSpanning(2000, (i) => i));
    render(<WidgetChart widget={tableWidget} globalDateRange={null} />);

    expect(bodyRowCount()).toBe(TABLE_BUCKET_LIMIT);
  });
});

describe("WidgetChart — line interpolation", () => {
  it("smooths without monotoneCubic, which doubles the line back on itself", () => {
    // monotoneCubic sizes each control handle from the neighbouring gaps, so a
    // tight cluster next to a long empty stretch produced a handle ~174px past
    // a 10px segment: the line ran forward, then visibly reversed. Measured on
    // dev with hand-written data, so it is the interpolation, not the payload.
    h.query.data = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 10 },
      { timestamp: "2026-07-09T01:00:00Z", value: 120 },
      { timestamp: "2026-08-30T00:00:00Z", value: 10 },
    ]);
    render(<WidgetChart widget={baseWidget} globalDateRange={null} />);

    expect(h.apex.mock.calls.at(-1)[0].options.stroke.curve).toBe("smooth");
  });
});

describe("WidgetChart — derived-metric interval on a metric card", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.query.isPending = false;
    h.query.isError = false;
  });

  const metricWidget = {
    ...baseWidget,
    chart_config: { chart_type: "metric" },
  };

  it("keeps the value heading and adds the persisted 95% interval as text", () => {
    h.query.data = queryResult([
      {
        timestamp: "2026-07-09T00:00:00Z",
        value: 0.5,
        ci_low: 0.25,
        ci_high: 0.75,
        ci_reason: "",
      },
    ]);
    render(<WidgetChart widget={metricWidget} globalDateRange={null} />);

    expect(
      screen.getByRole("heading", { name: /^0\.50*$/ }),
    ).toBeInTheDocument();
    const interval = screen.getByTestId("metric-card-interval");
    expect(interval).toHaveTextContent(/^95% interval 0\.250* – 0\.750*$/);
    expect(screen.getAllByRole("heading")).toHaveLength(1);
  });

  it("says why no interval exists instead of inventing one", () => {
    h.query.data = queryResult([
      {
        timestamp: "2026-07-09T00:00:00Z",
        value: 3,
        ci_low: null,
        ci_high: null,
        ci_reason: "single_unit_stratum",
      },
    ]);
    render(<WidgetChart widget={metricWidget} globalDateRange={null} />);

    expect(screen.getByTestId("metric-card-interval")).toHaveTextContent(
      /^No 95% interval: single unit stratum$/,
    );
    // The reason itself contains "95% interval". Only a range label starts
    // with that phrase; an unanchored match contradicts the assertion above.
    expect(screen.queryByText(/^95% interval /)).not.toBeInTheDocument();
  });

  it("shows the whole-window aggregate value instead of the bucket mean", () => {
    const points = [
      { timestamp: "2026-07-09T00:00:00Z", value: 2 },
      { timestamp: "2026-07-10T00:00:00Z", value: 2 },
      { timestamp: "2026-07-11T00:00:00Z", value: 2 },
    ];
    const result = queryResult(points);
    result.data.result.metrics[0].series[0].aggregate_value = 6;
    h.query.data = result;
    render(<WidgetChart widget={metricWidget} globalDateRange={null} />);

    expect(
      screen.getByRole("heading", { name: /^6(\.0+)?$/ }),
    ).toBeInTheDocument();
  });

  it("falls back to the bucket mean when no aggregate value is sent", () => {
    h.query.data = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 2 },
      { timestamp: "2026-07-10T00:00:00Z", value: 2 },
      { timestamp: "2026-07-11T00:00:00Z", value: 2 },
    ]);
    render(<WidgetChart widget={metricWidget} globalDateRange={null} />);

    expect(
      screen.getByRole("heading", { name: /^2(\.0+)?$/ }),
    ).toBeInTheDocument();
  });

  it("shows nothing extra for ordinary metric cards", () => {
    h.query.data = queryResult([
      { timestamp: "2026-07-09T00:00:00Z", value: 7 },
    ]);
    render(<WidgetChart widget={metricWidget} globalDateRange={null} />);

    expect(
      screen.queryByTestId("metric-card-interval"),
    ).not.toBeInTheDocument();
  });
});

describe("WidgetChart — breakdown and metric color encoding", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.query.isPending = false;
    h.query.isError = false;
    h.query.data = {
      data: {
        result: {
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
          query_completed_at: "2026-07-09T01:00:00Z",
          metrics: [
            {
              id: "latency",
              name: "Latency",
              aggregation: "avg",
              query_complete: true,
              query_status: "complete",
              query_sampled: false,
              series: [
                {
                  name: "alpha",
                  data: [{ timestamp: "2026-07-09T00:00:00Z", value: 10 }],
                },
                {
                  name: "beta",
                  data: [{ timestamp: "2026-07-09T00:00:00Z", value: 20 }],
                },
              ],
            },
            {
              id: "tokens",
              name: "Tokens",
              aggregation: "sum",
              query_complete: true,
              query_status: "complete",
              query_sampled: false,
              series: [
                {
                  name: "alpha",
                  data: [{ timestamp: "2026-07-09T00:00:00Z", value: 30 }],
                },
                {
                  name: "beta",
                  data: [{ timestamp: "2026-07-09T00:00:00Z", value: 40 }],
                },
              ],
            },
          ],
        },
      },
    };
  });

  it("passes the same breakdown-aware colors to the chart and legend", () => {
    render(
      <WidgetChart
        widget={{
          id: "w-breakdown",
          query_config: {
            metrics: [
              { id: "latency", name: "Latency", aggregation: "avg" },
              { id: "tokens", name: "Tokens", aggregation: "sum" },
            ],
            breakdowns: [{ name: "project" }],
          },
          chart_config: { chart_type: "line" },
        }}
        globalDateRange={null}
      />,
    );

    const chart = screen.getByTestId("apex-line");
    const legend = screen.getByTestId("chart-legend");
    const chartColors = JSON.parse(chart.getAttribute("data-colors"));
    const legendColors = JSON.parse(legend.getAttribute("data-colors"));
    const series = [
      {
        name: "Latency / alpha (avg)",
        breakdownName: "alpha",
        metricIndex: 0,
      },
      {
        name: "Latency / beta (avg)",
        breakdownName: "beta",
        metricIndex: 0,
      },
      {
        name: "Tokens / alpha (sum)",
        breakdownName: "alpha",
        metricIndex: 1,
      },
      {
        name: "Tokens / beta (sum)",
        breakdownName: "beta",
        metricIndex: 1,
      },
    ];
    const expectedMap = buildChartSeriesColorMap(
      series,
      palette("light").data,
      "light",
      "line",
    );

    expect(chartColors).toEqual(series.map((item) => expectedMap[item.name]));
    expect(legendColors).toEqual(chartColors);
  });
});

// A distribution query answers with score buckets, not time buckets, and the
// widget draws them as a histogram of evaluations per score range.
describe("WidgetChart — eval score distribution", () => {
  const RETRY_MESSAGE = "We couldn't load this data. Please retry in a moment.";

  const distributionWidget = {
    id: "w-scores",
    query_config: {
      query_mode: "distribution",
      metrics: [
        {
          name: "quality-template",
          type: "eval_metric",
          output_type: "SCORE",
          aggregation: "count",
        },
      ],
    },
    chart_config: { chart_type: "distribution" },
  };

  // Shaped like the backend's distribution response: bucket bounds instead of
  // timestamps, and rows without a numeric score counted apart.
  const distributionResult = (data, unscoredCount = 0) => ({
    data: {
      result: {
        query_complete: true,
        query_status: "complete",
        query_sampled: false,
        query_completed_at: "2026-08-03T02:00:00Z",
        metrics: [
          {
            id: "quality",
            name: "Quality",
            aggregation: "count",
            unit: "",
            unscored_count: unscoredCount,
            query_complete: true,
            query_status: "complete",
            query_sampled: false,
            series: [{ name: "total", data }],
          },
        ],
      },
    },
  });

  const buckets = [
    { bucket_start: 0, bucket_end: 0.1, value: 2 },
    { bucket_start: 0.1, bucket_end: 0.2, value: 0 },
    // Edges arrive unrounded.
    { bucket_start: 0.2, bucket_end: 0.30000000000000004, value: 5 },
  ];

  beforeEach(() => {
    vi.clearAllMocks();
    // Earlier suites leave response implementations on the shared mock.
    h.query.mutate.mockReset();
    h.query.isPending = false;
    h.query.isError = false;
    h.query.data = null;
  });

  it("draws each score bucket as a bar labelled by its range", () => {
    h.query.data = distributionResult(buckets, 1);

    render(<WidgetChart widget={distributionWidget} globalDateRange={null} />);

    expect(screen.getByTestId("apex-bar")).toBeInTheDocument();
    expect(screen.queryByTestId("apex-line")).not.toBeInTheDocument();
    const { options, series } = h.apex.mock.calls.at(-1)[0];
    expect(options.xaxis.type).toBe("category");
    expect(options.xaxis.categories).toEqual(["0–0.1", "0.1–0.2", "0.2–0.3"]);
    expect(series).toEqual([{ name: "Quality (count)", data: [2, 0, 5] }]);
    expect(
      screen.getByText("1 evaluation without a numeric score is not shown."),
    ).toBeInTheDocument();
    expect(h.query.mutate.mock.calls[0][0].queryConfig).toEqual(
      distributionWidget.query_config,
    );
  });

  it("gives the histogram a text alternative naming each bucket's count", () => {
    h.query.data = distributionResult(buckets, 1);

    render(<WidgetChart widget={distributionWidget} globalDateRange={null} />);

    // Read from the same bars the chart draws: the series, then each range.
    const chart = screen.getByRole("img", {
      name: "Quality (count) score distribution: 0–0.1, 2 evaluations; 0.1–0.2, 0 evaluations; 0.2–0.3, 5 evaluations",
    });
    expect(chart).toContainElement(screen.getByTestId("apex-bar"));
    // The unscored note stays readable text outside the image.
    expect(chart).not.toContainElement(
      screen.getByText("1 evaluation without a numeric score is not shown."),
    );
  });

  it("explains an empty histogram, naming evaluations that had no numeric score", () => {
    h.query.data = distributionResult([], 3);
    const { unmount } = render(
      <WidgetChart widget={distributionWidget} globalDateRange={null} />,
    );

    expect(
      screen.getByText("No numeric scores in this period."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("3 evaluations without a numeric score are not shown."),
    ).toBeInTheDocument();
    expect(h.apex).not.toHaveBeenCalled();
    unmount();

    // With nothing unscored either, it is the ordinary empty range.
    h.query.data = distributionResult([], 0);
    render(<WidgetChart widget={distributionWidget} globalDateRange={null} />);

    expect(screen.getByText(NO_DATA_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByText(/without a numeric score/)).toBeNull();
    expect(h.apex).not.toHaveBeenCalled();
  });

  it("keeps the last histogram beside the retry message when a read fails", () => {
    h.query.data = distributionResult(buckets);
    h.query.mutate.mockImplementation((_request, options) =>
      options?.onError?.(new Error("transport failed")),
    );
    const { unmount } = render(
      <WidgetChart widget={distributionWidget} globalDateRange={null} />,
    );

    expect(screen.getByText(RETRY_MESSAGE)).toBeInTheDocument();
    expect(screen.getByTestId("apex-bar")).toBeInTheDocument();
    expect(h.apex.mock.calls.at(-1)[0].series[0].data).toEqual([2, 0, 5]);
    unmount();

    // With no earlier histogram, the retry message stands alone; it is never
    // presented as an empty distribution.
    h.apex.mockClear();
    h.query.data = null;
    render(<WidgetChart widget={distributionWidget} globalDateRange={null} />);

    expect(screen.getByText(RETRY_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByText(NO_DATA_MESSAGE)).toBeNull();
    expect(screen.queryByText("No numeric scores in this period.")).toBeNull();
    expect(h.apex).not.toHaveBeenCalled();
  });
});

describe("WidgetChart — bar vs stacked_bar horizontal rendering", () => {
  const multiBreakdownResult = {
    data: {
      result: {
        query_complete: true,
        query_status: "complete",
        query_sampled: false,
        query_completed_at: "2026-08-03T02:00:00Z",
        metrics: [
          {
            name: "Requests",
            aggregation: "sum",
            query_complete: true,
            query_status: "complete",
            query_sampled: false,
            series: [
              { name: "prod", data: [{ x: 1, y: 60 }] },
              { name: "staging", data: [{ x: 1, y: 40 }] },
            ],
          },
          {
            name: "Errors",
            aggregation: "sum",
            query_complete: true,
            query_status: "complete",
            query_sampled: false,
            series: [
              { name: "prod", data: [{ x: 1, y: 10 }] },
              { name: "staging", data: [{ x: 1, y: 5 }] },
            ],
          },
        ],
      },
    },
  };

  beforeEach(() => {
    vi.clearAllMocks();
    h.query.isPending = false;
    h.query.isError = false;
    h.query.data = multiBreakdownResult;
  });

  it("draws proportional bars below one, including widths under 1%", () => {
    const response = queryResult([]);
    response.data.result.metrics[0].series = [0.4, 0.05, 0.002, 0].map(
      (value, i) => ({
        name: `model-${i}`,
        data: [{ timestamp: "2026-07-09T00:00:00Z", value }],
      }),
    );
    h.query.data = response;
    const widget = { ...baseWidget, chart_config: { chart_type: "bar" } };
    render(<WidgetChart widget={widget} globalDateRange={null} />);

    const bars = screen.getAllByTestId("horizontal-bar-segment");
    expect(bars.map((bar) => getComputedStyle(bar).width)).toEqual([
      "100%",
      "12.5%",
      "0.5%",
      "0%",
    ]);
  });

  it("renders one row per series for bar and segmented per-metric rows for stacked_bar", () => {
    const barWidget = {
      id: "w-bar",
      query_config: {
        metrics: [
          { name: "Requests", aggregation: "sum" },
          { name: "Errors", aggregation: "sum" },
        ],
      },
      chart_config: { chart_type: "bar" },
    };
    const { unmount } = render(
      <WidgetChart widget={barWidget} globalDateRange={null} />,
    );
    expect(screen.getByTestId("horizontal-bar-chart")).toHaveAttribute(
      "data-stacked",
      "false",
    );
    expect(screen.getAllByTestId("horizontal-bar-row")).toHaveLength(4);
    expect(screen.getAllByTestId("horizontal-bar-segment")).toHaveLength(4);
    unmount();

    const stackedWidget = {
      ...barWidget,
      id: "w-stacked-bar",
      chart_config: { chart_type: "stacked_bar" },
    };
    render(<WidgetChart widget={stackedWidget} globalDateRange={null} />);
    expect(screen.getByTestId("horizontal-bar-chart")).toHaveAttribute(
      "data-stacked",
      "true",
    );
    expect(screen.getAllByTestId("horizontal-bar-row")).toHaveLength(2);
    expect(screen.getAllByTestId("horizontal-bar-segment")).toHaveLength(4);
  });
});

describe("WidgetChart — UTC bucket labels", () => {
  const dailyTraceResult = {
    data: {
      result: {
        query_complete: true,
        query_status: "complete",
        query_sampled: false,
        metrics: [
          {
            id: "trace_count",
            name: "Trace Count",
            aggregation: "count",
            unit: "",
            query_complete: true,
            query_status: "complete",
            query_sampled: false,
            series: [
              {
                name: "total",
                data: [
                  { timestamp: "2026-12-15T00:00:00+00:00", value: 1 },
                ],
              },
            ],
          },
        ],
      },
    },
  };

  beforeEach(() => {
    vi.clearAllMocks();
    h.query.mutate.mockReset();
    h.query.isPending = false;
    h.query.isError = false;
    h.query.data = dailyTraceResult;
  });

  it("sets xaxis datetimeUTC true and formats tooltip dates in UTC", () => {
    const widget = {
      id: "w-utc-line",
      query_config: {
        granularity: "day",
        metrics: [{ name: "trace_count", aggregation: "count" }],
      },
      chart_config: { chart_type: "line" },
    };

    render(<WidgetChart widget={widget} globalDateRange={null} />);

    const { options } = h.apex.mock.calls.at(-1)[0];
    expect(options.xaxis.labels.datetimeUTC).toBe(true);

    const ts = Date.parse("2026-12-15T00:00:00+00:00");
    const html = options.tooltip.custom({
      series: [[1]],
      seriesIndex: 0,
      dataPointIndex: 0,
      w: {
        globals: {
          seriesNames: ["Trace Count (count)"],
          colors: ["#2563EB"],
          seriesX: [[ts]],
        },
      },
    });
    expect(html).toContain("Dec 15, 2026");
    expect(html).not.toContain("Dec 14, 2026");
  });

  it("renders table view day buckets in UTC", () => {
    const widget = {
      id: "w-utc-table",
      query_config: {
        granularity: "day",
        metrics: [{ name: "trace_count", aggregation: "count" }],
      },
      chart_config: { chart_type: "table" },
    };

    render(<WidgetChart widget={widget} globalDateRange={null} />);

    expect(screen.getByText("Dec 15")).toBeInTheDocument();
    expect(screen.queryByText("Dec 14")).not.toBeInTheDocument();
  });

  it("shows distinct HH:mm tooltip labels for hourly buckets on line and stacked charts", () => {
    const t0 = Date.parse("2026-12-23T09:00:00Z");
    const t1 = Date.parse("2026-12-23T10:00:00Z");
    h.query.data = {
      data: {
        result: {
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
          granularity: "hour",
          metrics: [
            {
              name: "trace_count",
              aggregation: "count",
              query_complete: true,
              query_status: "complete",
              query_sampled: false,
              series: [
                {
                  name: "Trace Count",
                  data: [
                    { timestamp: "2026-12-23T09:00:00Z", value: 4 },
                    { timestamp: "2026-12-23T10:00:00Z", value: 7 },
                  ],
                },
              ],
            },
          ],
        },
      },
    };

    const lineWidget = {
      id: "w-hour-line",
      query_config: {
        granularity: "hour",
        metrics: [{ name: "trace_count", aggregation: "count" }],
      },
      chart_config: { chart_type: "line" },
    };

    render(<WidgetChart widget={lineWidget} globalDateRange={null} />);
    const lineOpts = h.apex.mock.calls.at(-1)[0].options;
    const html0 = lineOpts.tooltip.custom({
      series: [[4, 7]],
      seriesIndex: 0,
      dataPointIndex: 0,
      w: {
        globals: {
          seriesNames: ["Trace Count"],
          colors: ["rgb(37, 99, 235)"],
          seriesX: [[t0, t1]],
        },
      },
    });
    const html1 = lineOpts.tooltip.custom({
      series: [[4, 7]],
      seriesIndex: 0,
      dataPointIndex: 1,
      w: {
        globals: {
          seriesNames: ["Trace Count"],
          colors: ["rgb(37, 99, 235)"],
          seriesX: [[t0, t1]],
        },
      },
    });
    const expected0 = formatLocalBucketTimestamp(t0, "MMM d, yyyy HH:mm");
    const expected1 = formatLocalBucketTimestamp(t1, "MMM d, yyyy HH:mm");
    expect(expected0).not.toBe(expected1);
    expect(lineOpts.xaxis.labels.datetimeUTC).toBe(false);
    expect(html0).toContain(expected0);
    expect(html1).toContain(expected1);

    const stackedWidget = {
      ...lineWidget,
      id: "w-hour-stacked",
      chart_config: { chart_type: "stacked_line" },
    };
    render(<WidgetChart widget={stackedWidget} globalDateRange={null} />);
    const stackedOpts = h.apex.mock.calls.at(-1)[0].options;
    expect(stackedOpts.xaxis.labels.datetimeUTC).toBe(false);
    expect(stackedOpts.tooltip.x.formatter(t0)).toBe(expected0);
    expect(stackedOpts.tooltip.x.formatter(t1)).toBe(expected1);
  });

  it("uses response granularity rather than requested granularity when they differ", () => {
    const w0 = Date.parse("2026-12-07T00:00:00Z");
    const w1 = Date.parse("2026-12-14T00:00:00Z");
    h.query.data = {
      data: {
        result: {
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
          granularity: "week",
          metrics: [
            {
              name: "trace_count",
              aggregation: "count",
              query_complete: true,
              query_status: "complete",
              query_sampled: false,
              series: [
                {
                  name: "Trace Count",
                  data: [
                    { timestamp: "2026-12-07T00:00:00Z", value: 10 },
                    { timestamp: "2026-12-14T00:00:00Z", value: 20 },
                  ],
                },
              ],
            },
          ],
        },
      },
    };
    const widget = {
      id: "w-month-downgraded-week",
      query_config: {
        granularity: "month",
        metrics: [{ name: "trace_count", aggregation: "count" }],
      },
      chart_config: { chart_type: "stacked_line" },
    };
    render(<WidgetChart widget={widget} globalDateRange={null} />);
    const opts = h.apex.mock.calls.at(-1)[0].options;
    expect(opts.xaxis.labels.datetimeUTC).toBe(true);
    expect(opts.tooltip.x.formatter(w0)).toBe("Dec 07, 2026");
    expect(opts.tooltip.x.formatter(w1)).toBe("Dec 14, 2026");
  });
});

describe("WidgetChart sub-day local timezone formatting", () => {
  const makeResult = (granularity, timestamps) => ({
    data: {
      result: {
        query_complete: true,
        query_status: "complete",
        query_sampled: false,
        ...(granularity !== undefined ? { granularity } : {}),
        metrics: [
          {
            name: "trace_count",
            aggregation: "count",
            query_complete: true,
            query_status: "complete",
            query_sampled: false,
            series: [
              {
                name: "Trace Count",
                data: timestamps.map((timestamp, index) => ({
                  timestamp,
                  value: index + 1,
                })),
              },
            ],
          },
        ],
      },
    },
  });

  beforeEach(() => {
    vi.clearAllMocks();
    h.query.mutate.mockReset();
    h.query.isPending = false;
    h.query.isError = false;
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("renders hourly chart and table in local time (Asia/Kolkata)", () => {
    vi.stubEnv("TZ", "Asia/Kolkata");
    const t0 = Date.parse("2026-12-23T09:00:00Z");
    const t1 = Date.parse("2026-12-23T10:00:00Z");
    h.query.data = makeResult("hour", [
      "2026-12-23T09:00:00Z",
      "2026-12-23T10:00:00Z",
    ]);

    const lineWidget = {
      id: "w-ist-hour-line",
      query_config: {
        granularity: "hour",
        metrics: [{ name: "trace_count", aggregation: "count" }],
      },
      chart_config: { chart_type: "line" },
    };
    render(<WidgetChart widget={lineWidget} globalDateRange={null} />);
    const lineOpts = h.apex.mock.calls.at(-1)[0].options;
    expect(lineOpts.xaxis.labels.datetimeUTC).toBe(false);
    const html = lineOpts.tooltip.custom({
      series: [[1, 2]],
      seriesIndex: 0,
      dataPointIndex: 0,
      w: {
        globals: {
          seriesNames: ["Trace Count"],
          colors: ["rgb(37, 99, 235)"],
          seriesX: [[t0, t1]],
        },
      },
    });
    expect(html).toContain("Dec 23, 2026 14:30");
    expect(html).not.toContain("09:00");

    const stackedWidget = {
      ...lineWidget,
      id: "w-ist-hour-stacked",
      chart_config: { chart_type: "stacked_line" },
    };
    render(<WidgetChart widget={stackedWidget} globalDateRange={null} />);
    const stackedOpts = h.apex.mock.calls.at(-1)[0].options;
    expect(stackedOpts.xaxis.labels.datetimeUTC).toBe(false);
    expect(stackedOpts.tooltip.x.formatter(t0)).toBe("Dec 23, 2026 14:30");

    const tableWidget = {
      ...lineWidget,
      id: "w-ist-hour-table",
      chart_config: { chart_type: "table" },
    };
    render(<WidgetChart widget={tableWidget} globalDateRange={null} />);
    expect(screen.getByText("Dec 23, 14:30")).toBeInTheDocument();
    expect(screen.queryByText("Dec 23, 09:00")).not.toBeInTheDocument();
  });

  it("renders minute chart and table in local time (Asia/Kolkata)", () => {
    vi.stubEnv("TZ", "Asia/Kolkata");
    const t0 = Date.parse("2026-12-23T09:15:00Z");
    const t1 = Date.parse("2026-12-23T09:16:00Z");
    h.query.data = makeResult("minute", [
      "2026-12-23T09:15:00Z",
      "2026-12-23T09:16:00Z",
    ]);

    const chartWidget = {
      id: "w-ist-min-line",
      query_config: {
        granularity: "minute",
        metrics: [{ name: "trace_count", aggregation: "count" }],
      },
      chart_config: { chart_type: "stacked_line" },
    };
    render(<WidgetChart widget={chartWidget} globalDateRange={null} />);
    const opts = h.apex.mock.calls.at(-1)[0].options;
    expect(opts.xaxis.labels.datetimeUTC).toBe(false);
    expect(opts.tooltip.x.formatter(t0)).toBe("Dec 23, 2026 14:45");
    expect(opts.tooltip.x.formatter(t1)).toBe("Dec 23, 2026 14:46");

    const tableWidget = {
      ...chartWidget,
      id: "w-ist-min-table",
      chart_config: { chart_type: "table" },
    };
    render(<WidgetChart widget={tableWidget} globalDateRange={null} />);
    expect(screen.getByText("14:45")).toBeInTheDocument();
    expect(screen.queryByText("09:15")).not.toBeInTheDocument();
  });

  it("infers local sub-day formatting when granularity is auto", () => {
    vi.stubEnv("TZ", "Asia/Kolkata");
    const t0 = Date.parse("2026-12-23T09:00:00Z");
    h.query.data = makeResult(undefined, [
      "2026-12-23T09:00:00Z",
      "2026-12-23T10:00:00Z",
    ]);

    const widget = {
      id: "w-ist-auto",
      query_config: {
        granularity: "auto",
        metrics: [{ name: "trace_count", aggregation: "count" }],
      },
      chart_config: { chart_type: "stacked_line" },
    };
    render(<WidgetChart widget={widget} globalDateRange={null} />);
    const opts = h.apex.mock.calls.at(-1)[0].options;
    expect(opts.xaxis.labels.datetimeUTC).toBe(false);
    expect(opts.tooltip.x.formatter(t0)).toBe("Dec 23, 2026 14:30");
  });

  it("keeps UTC day buckets intact in America/Los_Angeles", () => {
    vi.stubEnv("TZ", "America/Los_Angeles");
    const dayTs = Date.parse("2026-12-15T00:00:00Z");
    h.query.data = makeResult("day", ["2026-12-15T00:00:00Z"]);

    const dayWidget = {
      id: "w-la-day",
      query_config: {
        granularity: "day",
        metrics: [{ name: "trace_count", aggregation: "count" }],
      },
      chart_config: { chart_type: "stacked_line" },
    };
    render(<WidgetChart widget={dayWidget} globalDateRange={null} />);
    const opts = h.apex.mock.calls.at(-1)[0].options;
    expect(opts.xaxis.labels.datetimeUTC).toBe(true);
    expect(opts.tooltip.x.formatter(dayTs)).toBe("Dec 15, 2026");

    const tableWidget = {
      ...dayWidget,
      id: "w-la-day-table",
      chart_config: { chart_type: "table" },
    };
    render(<WidgetChart widget={tableWidget} globalDateRange={null} />);
    expect(screen.getByText("Dec 15")).toBeInTheDocument();
    expect(screen.queryByText("Dec 14")).not.toBeInTheDocument();
  });

  it("wires beforeMount midnight tick fix on dashboard charts", () => {
    vi.stubEnv("TZ", "Asia/Calcutta");
    h.query.data = makeResult("hour", [
      "2026-12-31T18:00:00Z",
      "2026-12-31T19:00:00Z",
    ]);

    const widget = {
      id: "w-ist-midnight",
      query_config: {
        granularity: "hour",
        metrics: [{ name: "trace_count", aggregation: "count" }],
      },
      chart_config: { chart_type: "line" },
    };
    render(<WidgetChart widget={widget} globalDateRange={null} />);
    const opts = h.apex.mock.calls.at(-1)[0].options;
    expect(opts.xaxis.labels.datetimeUTC).toBe(false);
    expect(typeof opts.chart.events.beforeMount).toBe("function");

    const ctx = {};
    opts.chart.events.beforeMount(ctx);
    ctx.timeScale = {
      timeScaleArray: [],
      generateHourScale() {
        this.timeScaleArray.push({
          position: 30,
          value: 24,
          unit: "day",
          day: 1,
          hour: 0,
          year: 2026,
          month: 0,
        });
      },
    };
    ctx.timeScale.generateHourScale({
      firstVal: { minHour: 23, minMinute: 30, minSecond: 0 },
      currentDate: 31,
      currentMonth: 11,
      currentYear: 2026,
    });
    expect(ctx.timeScale.timeScaleArray[0]).toMatchObject({
      value: 1,
      day: 1,
      month: 0,
      year: 2027,
    });
  });
});
