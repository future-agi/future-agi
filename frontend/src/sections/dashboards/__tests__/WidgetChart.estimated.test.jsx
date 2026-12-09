import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen } from "src/utils/test-utils";
import WidgetChart from "../WidgetChart";
import { QUERY_FAILED_RETRY_MESSAGE } from "src/utils/queryReadState";

const h = vi.hoisted(() => ({
  query: { data: null, isPending: false, isError: false, mutate: vi.fn() },
}));

vi.mock("src/hooks/useDashboards", () => ({
  useDashboardQuery: () => h.query,
}));
vi.mock("react-apexcharts", () => ({
  default: (props) => (
    <div
      data-testid={`apex-${props.type}`}
      data-series={JSON.stringify(props.series)}
    />
  ),
}));
vi.mock("../ChartLegend", () => ({ default: () => <div /> }));

const ESTIMATED_LABEL = "Estimated (sampled)";
const widget = {
  id: "w-estimated",
  query_config: {
    metrics: [{ name: "Tokens", aggregation: "sum" }],
    breakdowns: [{ name: "project" }],
  },
  chart_config: { chart_type: "line" },
};

// SDK trace sampling estimates are still complete dashboard reads. They must
// not be confused with query_sampled (an incomplete/bounded query result).
const queryResult = (estimated, value = 12) => ({
  data: {
    result: {
      ...(estimated === undefined ? {} : { estimated }),
      query_complete: true,
      query_status: "complete",
      query_sampled: false,
      query_exact: true,
      query_completed_at: "2026-11-01T02:00:00Z",
      metrics: [
        {
          name: "Tokens",
          aggregation: "sum",
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
          series: [
            {
              name: "proj-a",
              aggregate_value: value,
              data: [{ timestamp: "2026-11-01T00:00:00Z", value }],
            },
            {
              name: "proj-b",
              aggregate_value: value * 2,
              data: [
                { timestamp: "2026-11-01T00:00:00Z", value: value * 2 },
              ],
            },
          ],
        },
      ],
    },
  },
});

const plottedValue = () =>
  JSON.parse(screen.getByTestId("apex-line").getAttribute("data-series"))[0]
    .data[0].y;

const expectVariantRendered = (chartType) => {
  if (chartType === "line") {
    expect(plottedValue()).toBe(12);
  } else if (chartType === "pie") {
    expect(screen.getByTestId("apex-donut")).toHaveAttribute(
      "data-series",
      JSON.stringify([12, 24]),
    );
  } else if (chartType === "table") {
    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(screen.getByText(/^12(?:\.0+)?$/)).toBeInTheDocument();
  } else {
    expect(screen.getByText(/^12(?:\.0+)?$/)).toBeInTheDocument();
    expect(screen.getByText(/^24(?:\.0+)?$/)).toBeInTheDocument();
  }
};

beforeEach(() => {
  h.query.data = null;
  h.query.isPending = false;
  h.query.isError = false;
  h.query.mutate.mockReset();
});

describe("WidgetChart — SDK sampling estimate label", () => {
  describe.each(["line", "metric", "table", "pie", "bar"])(
    "%s render path",
    (chartType) => {
      it("labels an accepted estimated result without hiding its values", () => {
        h.query.data = queryResult(true);
        render(
          <WidgetChart
            widget={{ ...widget, chart_config: { chart_type: chartType } }}
          />,
        );

        expectVariantRendered(chartType);
        expect(screen.getByText(ESTIMATED_LABEL)).toBeVisible();
      });

      it.each([
        ["false", false],
        ["missing", undefined],
      ])("does not label a result whose estimated flag is %s", (_, flag) => {
        h.query.data = queryResult(flag);
        render(
          <WidgetChart
            widget={{ ...widget, chart_config: { chart_type: chartType } }}
          />,
        );

        expectVariantRendered(chartType);
        expect(screen.queryByText(ESTIMATED_LABEL)).not.toBeInTheDocument();
      });
    },
  );

  it("adds the label with an accepted estimated refresh, not from stale mutation data", () => {
    h.query.data = queryResult(false);
    const { rerender } = render(
      <WidgetChart widget={widget} refreshRequestId={0} />,
    );
    expect(screen.queryByText(ESTIMATED_LABEL)).not.toBeInTheDocument();

    rerender(<WidgetChart widget={widget} refreshRequestId={1} />);
    const [request, callbacks] = h.query.mutate.mock.calls.at(-1);
    expect(request.refresh).toBe(true);
    act(() => callbacks.onSuccess(queryResult(true, 30)));

    expect(plottedValue()).toBe(30);
    expect(screen.getByText(ESTIMATED_LABEL)).toBeVisible();
  });

  it.each([
    ["false", false],
    ["missing", undefined],
  ])("removes the label when an accepted refresh has a %s flag", (_, flag) => {
    h.query.data = queryResult(true);
    const { rerender } = render(
      <WidgetChart widget={widget} refreshRequestId={0} />,
    );
    expect(screen.getByText(ESTIMATED_LABEL)).toBeVisible();

    rerender(<WidgetChart widget={widget} refreshRequestId={1} />);
    act(() => h.query.mutate.mock.calls.at(-1)[1].onSuccess(queryResult(flag, 30)));

    expect(plottedValue()).toBe(30);
    expect(screen.queryByText(ESTIMATED_LABEL)).not.toBeInTheDocument();
  });

  it.each([true, false])(
    "preserves the accepted snapshot's estimated=%s flag when a query-sampled refresh is rejected",
    (estimated) => {
      h.query.data = queryResult(estimated);
      const { rerender } = render(
        <WidgetChart widget={widget} refreshRequestId={0} />,
      );
      const rejected = queryResult(!estimated, 999);
      rejected.data.result.query_sampled = true;
      // Mutation data may contain a rejected response; it is not the snapshot.
      h.query.data = rejected;
      rerender(<WidgetChart widget={widget} refreshRequestId={1} />);
      act(() => h.query.mutate.mock.calls.at(-1)[1].onSuccess(rejected));

      expect(plottedValue()).toBe(12);
      expect(screen.getByText(QUERY_FAILED_RETRY_MESSAGE)).toBeInTheDocument();
      if (estimated) {
        expect(screen.getByText(ESTIMATED_LABEL)).toBeVisible();
      } else {
        expect(screen.queryByText(ESTIMATED_LABEL)).not.toBeInTheDocument();
      }
    },
  );

  it.each(["result", "metric"])(
    "does not let estimated=true admit a %s-level query_sampled response",
    (level) => {
      const rejected = queryResult(true, 999);
      const target =
        level === "result"
          ? rejected.data.result
          : rejected.data.result.metrics[0];
      target.query_sampled = true;
      h.query.data = rejected;
      h.query.mutate.mockImplementation((_request, callbacks) =>
        callbacks.onSuccess(rejected),
      );

      render(<WidgetChart widget={widget} />);

      expect(screen.getByText(QUERY_FAILED_RETRY_MESSAGE)).toBeInTheDocument();
      expect(screen.queryByTestId("apex-line")).not.toBeInTheDocument();
      expect(screen.queryByText(ESTIMATED_LABEL)).not.toBeInTheDocument();
    },
  );

  it("does not carry the previous query's estimate label into a new query scope", () => {
    h.query.data = queryResult(true);
    const { rerender } = render(<WidgetChart widget={widget} />);
    expect(screen.getByText(ESTIMATED_LABEL)).toBeVisible();
    const oldCallbacks = h.query.mutate.mock.calls.at(-1)[1];

    rerender(
      <WidgetChart
        widget={{
          ...widget,
          query_config: {
            ...widget.query_config,
            metrics: [{ name: "Cost", aggregation: "sum" }],
          },
        }}
      />,
    );
    // A late response for the old query cannot restore its label or values.
    act(() => oldCallbacks.onSuccess(queryResult(true, 999)));

    expect(screen.queryByTestId("apex-line")).not.toBeInTheDocument();
    expect(screen.queryByText(ESTIMATED_LABEL)).not.toBeInTheDocument();
  });
});
