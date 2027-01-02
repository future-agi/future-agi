import React from "react";
import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen } from "src/utils/test-utils";
import WidgetChart from "../WidgetChart";
import {
  DASHBOARD_QUERY_STALE_TIME_MS,
  WIDGET_VIEWPORT_ROOT_MARGIN,
} from "../hooks/useDashboardWidgetQueryCache";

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
    return <div data-testid="apex-line" />;
  },
}));

vi.mock("../ChartLegend", () => ({
  default: () => <div data-testid="chart-legend" />,
}));

const makeWidget = (id, metricName = "Latency") => ({
  id,
  query_config: {
    metrics: [{ name: metricName, aggregation: "avg" }],
    time_range: { preset: "7D" },
  },
  chart_config: { chart_type: "line" },
});

const makeExactResponse = (value, completedAt = "2026-08-03T02:00:00Z") => ({
  data: {
    result: {
      query_complete: true,
      query_status: "complete",
      query_sampled: false,
      query_completed_at: completedAt,
      metrics: [
        {
          name: "Latency",
          aggregation: "avg",
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
          series: [
            {
              name: "total",
              data: [{ timestamp: "2026-07-09T00:00:00Z", value }],
            },
          ],
        },
      ],
    },
  },
});

function createQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
}

function installFunctionalIntersectionObserver() {
  const originalIO = window.IntersectionObserver;
  const instances = [];

  class MockIntersectionObserver {
    constructor(callback, options = {}) {
      this.callback = callback;
      this.rootMargin = options.rootMargin ?? "0px";
      this.thresholds = [0];
      this.observed = new Set();
      this.disconnected = false;
      instances.push(this);
    }

    observe(target) {
      this.observed.add(target);
    }

    unobserve(target) {
      this.observed.delete(target);
    }

    disconnect() {
      this.disconnected = true;
      this.observed.clear();
    }

    trigger(target, isIntersecting) {
      if (this.disconnected || !this.observed.has(target)) return;
      this.callback([{ target, isIntersecting }]);
    }
  }

  window.IntersectionObserver = MockIntersectionObserver;

  return {
    instances,
    triggerAll(isIntersecting) {
      instances.forEach((inst) => {
        Array.from(inst.observed).forEach((el) =>
          inst.trigger(el, isIntersecting),
        );
      });
    },
    restore() {
      window.IntersectionObserver = originalIO;
    },
  };
}

describe("WidgetChart — query caching and viewport deferral", () => {
  let io;
  let originalGetBoundingClientRect;

  beforeEach(() => {
    vi.clearAllMocks();
    h.query.data = null;
    h.query.isPending = false;
    h.query.isError = false;
    h.query.mutate.mockReset();
    originalGetBoundingClientRect = Element.prototype.getBoundingClientRect;
    io = installFunctionalIntersectionObserver();
  });

  afterEach(() => {
    io?.restore();
    Element.prototype.getBoundingClientRect = originalGetBoundingClientRect;
    vi.useRealTimers();
  });

  it("defers below-the-fold widgets until near the viewport", () => {
    const offscreenRect = {
      top: 1600,
      bottom: 1880,
      left: 0,
      right: 400,
      width: 400,
      height: 280,
    };
    Element.prototype.getBoundingClientRect = () => offscreenRect;

    const queryClient = createQueryClient();
    h.query.mutate.mockImplementation((_req, options) => {
      options?.onSuccess?.(makeExactResponse(42));
    });

    render(
      <WidgetChart
        widget={makeWidget("w-below")}
        dashboardId="dash-1"
        globalDateRange={null}
      />,
      { queryClient },
    );

    expect(h.query.mutate).not.toHaveBeenCalled();
    expect(screen.queryByTestId("apex-line")).not.toBeInTheDocument();
    expect(io.instances).toHaveLength(1);
    expect(io.instances[0].rootMargin).toBe(WIDGET_VIEWPORT_ROOT_MARGIN);

    act(() => {
      io.triggerAll(false);
    });
    expect(h.query.mutate).not.toHaveBeenCalled();

    act(() => {
      io.triggerAll(true);
    });
    expect(h.query.mutate).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
    expect(io.instances[0].disconnected).toBe(true);
  });

  it("loads above-the-fold widgets immediately on mount", () => {
    Element.prototype.getBoundingClientRect = () => ({
      top: 120,
      bottom: 400,
      left: 0,
      right: 400,
      width: 400,
      height: 280,
    });

    const queryClient = createQueryClient();
    h.query.mutate.mockImplementation((_req, options) => {
      options?.onSuccess?.(makeExactResponse(19));
    });

    render(
      <WidgetChart
        widget={makeWidget("w-above")}
        dashboardId="dash-1"
        globalDateRange={null}
      />,
      { queryClient },
    );

    expect(h.query.mutate).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
    expect(io.instances).toHaveLength(0);
  });

  it("reuses cached results within 60s and refetches when stale", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-08-03T02:00:00Z"));
    Element.prototype.getBoundingClientRect = () => ({
      top: 100,
      bottom: 380,
      left: 0,
      right: 400,
      width: 400,
      height: 280,
    });

    const queryClient = createQueryClient();
    const widget = makeWidget("w-cache");
    const onQuerySettled = vi.fn();
    h.query.mutate
      .mockImplementationOnce((_req, options) => {
        options?.onSuccess?.(makeExactResponse(55, "2026-08-03T02:00:00Z"));
      })
      .mockImplementationOnce((_req, options) => {
        options?.onSuccess?.(makeExactResponse(88, "2026-08-03T02:02:00Z"));
      });

    const firstMount = render(
      <WidgetChart
        widget={widget}
        dashboardId="dash-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
      { queryClient },
    );
    expect(h.query.mutate).toHaveBeenCalledTimes(1);
    expect(h.apex.mock.calls.at(-1)[0].series[0].data[0].y).toBe(55);
    firstMount.unmount();

    // Navigate back 5 seconds later — served directly from React Query cache.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    const secondMount = render(
      <WidgetChart
        widget={widget}
        dashboardId="dash-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
      { queryClient },
    );
    expect(h.query.mutate).toHaveBeenCalledTimes(1);
    expect(h.apex.mock.calls.at(-1)[0].series[0].data[0].y).toBe(55);
    expect(onQuerySettled).toHaveBeenCalledTimes(2);
    expect(onQuerySettled).toHaveBeenLastCalledWith(
      expect.objectContaining({
        dashboardId: "dash-1",
        widgetId: "w-cache",
        exact: true,
        updatedAt: new Date("2026-08-03T02:00:00Z"),
      }),
    );
    secondMount.unmount();

    // After the 60s stale time elapses, remounting fetches fresh data.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(DASHBOARD_QUERY_STALE_TIME_MS);
    });
    render(
      <WidgetChart
        widget={widget}
        dashboardId="dash-1"
        globalDateRange={null}
        onQuerySettled={onQuerySettled}
      />,
      { queryClient },
    );
    expect(h.query.mutate).toHaveBeenCalledTimes(2);
    expect(h.apex.mock.calls.at(-1)[0].series[0].data[0].y).toBe(88);
  });

  it("bypasses cache on manual refresh and updates cached data", () => {
    Element.prototype.getBoundingClientRect = () => ({
      top: 100,
      bottom: 380,
      left: 0,
      right: 400,
      width: 400,
      height: 280,
    });

    const queryClient = createQueryClient();
    const widget = makeWidget("w-refresh");
    h.query.mutate
      .mockImplementationOnce((_req, options) => {
        options?.onSuccess?.(makeExactResponse(10));
      })
      .mockImplementationOnce((_req, options) => {
        options?.onSuccess?.(makeExactResponse(99));
      });

    const view = render(
      <WidgetChart
        widget={widget}
        dashboardId="dash-1"
        globalDateRange={null}
        refreshRequestId={0}
      />,
      { queryClient },
    );
    expect(h.query.mutate).toHaveBeenCalledTimes(1);

    view.rerender(
      <WidgetChart
        widget={widget}
        dashboardId="dash-1"
        globalDateRange={null}
        refreshRequestId={1}
      />,
    );
    expect(h.query.mutate).toHaveBeenCalledTimes(2);
    expect(h.query.mutate.mock.calls[1][0]).toEqual(
      expect.objectContaining({ refresh: true }),
    );
    expect(h.apex.mock.calls.at(-1)[0].series[0].data[0].y).toBe(99);
    view.unmount();

    // Revisit immediately sees the refreshed value from cache with 0 POSTs.
    render(
      <WidgetChart
        widget={widget}
        dashboardId="dash-1"
        globalDateRange={null}
      />,
      { queryClient },
    );
    expect(h.query.mutate).toHaveBeenCalledTimes(2);
    expect(h.apex.mock.calls.at(-1)[0].series[0].data[0].y).toBe(99);
  });

  it("settles manual refresh for offscreen widgets until visible", () => {
    Element.prototype.getBoundingClientRect = () => ({
      top: 1800,
      bottom: 2080,
      left: 0,
      right: 400,
      width: 400,
      height: 280,
    });

    const queryClient = createQueryClient();
    const widget = makeWidget("w-offscreen-refresh");
    const onQuerySettled = vi.fn();
    h.query.mutate.mockImplementation((_req, options) => {
      options?.onSuccess?.(makeExactResponse(77));
    });

    const view = render(
      <WidgetChart
        widget={widget}
        dashboardId="dash-1"
        globalDateRange={null}
        refreshRequestId={0}
        onQuerySettled={onQuerySettled}
      />,
      { queryClient },
    );
    expect(h.query.mutate).not.toHaveBeenCalled();

    view.rerender(
      <WidgetChart
        widget={widget}
        dashboardId="dash-1"
        globalDateRange={null}
        refreshRequestId={1}
        onQuerySettled={onQuerySettled}
      />,
    );
    expect(h.query.mutate).not.toHaveBeenCalled();
    expect(onQuerySettled).toHaveBeenCalledWith(
      expect.objectContaining({
        dashboardId: "dash-1",
        widgetId: "w-offscreen-refresh",
        refreshRequestId: 1,
        manualRefresh: true,
        exact: true,
      }),
    );

    // Once scrolled into view, the deferred manual refresh fires refresh=true.
    act(() => {
      io.triggerAll(true);
    });
    expect(h.query.mutate).toHaveBeenCalledTimes(1);
    expect(h.query.mutate.mock.calls[0][0]).toEqual(
      expect.objectContaining({ refresh: true }),
    );
    expect(screen.getByTestId("apex-line")).toBeInTheDocument();
  });

  it("skips caching pending/failed reads and honors invalidation", async () => {
    vi.useFakeTimers();
    Element.prototype.getBoundingClientRect = () => ({
      top: 100,
      bottom: 380,
      left: 0,
      right: 400,
      width: 400,
      height: 280,
    });

    const queryClient = createQueryClient();
    const widget = makeWidget("w-poll-error");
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
      .mockImplementationOnce((_req, options) => {
        options?.onError?.(new Error("transient failure"));
      })
      .mockImplementationOnce((_req, options) => {
        options?.onSuccess?.(pendingResponse);
      })
      .mockImplementationOnce((_req, options) => {
        options?.onSuccess?.(makeExactResponse(33));
      })
      .mockImplementationOnce((_req, options) => {
        options?.onSuccess?.(makeExactResponse(66));
      });

    // 1. Failed response is not cached; remounting retries.
    const failedView = render(
      <WidgetChart
        widget={widget}
        dashboardId="dash-1"
        globalDateRange={null}
      />,
      { queryClient },
    );
    expect(h.query.mutate).toHaveBeenCalledTimes(1);
    failedView.unmount();

    // 2. Pending response polls until settled exact completion, then caches.
    const pollView = render(
      <WidgetChart
        widget={widget}
        dashboardId="dash-1"
        globalDateRange={null}
      />,
      { queryClient },
    );
    expect(h.query.mutate).toHaveBeenCalledTimes(2);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(h.query.mutate).toHaveBeenCalledTimes(3);
    expect(h.apex.mock.calls.at(-1)[0].series[0].data[0].y).toBe(33);
    pollView.unmount();

    // 3. Invalidating the dashboards namespace forces a fresh fetch on remount.
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ["dashboards"] });
    });
    render(
      <WidgetChart
        widget={widget}
        dashboardId="dash-1"
        globalDateRange={null}
      />,
      { queryClient },
    );
    expect(h.query.mutate).toHaveBeenCalledTimes(4);
    expect(h.apex.mock.calls.at(-1)[0].series[0].data[0].y).toBe(66);
  });
});
