import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import OverviewTab from "../OverviewTab";

const { mockOverview, apexInstances, apexConstructor } = vi.hoisted(() => {
  const instances = [];
  const ctor = vi.fn().mockImplementation((_el, opts) => {
    const inst = {
      opts,
      render: vi.fn(),
      destroy: vi.fn(),
    };
    instances.push(inst);
    return inst;
  });
  return {
    mockOverview: vi.fn(),
    apexInstances: instances,
    apexConstructor: ctor,
  };
});

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedOverview: (...args) => mockOverview(...args),
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({ data: undefined, isLoading: false, isError: false }),
}));

vi.mock("src/api/shared-links", () => ({
  useSharedIssueTrace: () => ({ data: undefined, isLoading: false }),
}));

vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));

vi.mock("apexcharts", () => ({
  default: apexConstructor,
}));

const makeSeries = (counts) => [
  { date: "2026-12-01", errors: counts[0], users: 1 },
  { date: "2026-12-02", errors: counts[1], users: 2 },
  { date: "2026-12-03", errors: counts[2], users: 3 },
];

const makeOverview = (eventsOverTime) => ({
  representative_total: eventsOverTime.reduce((sum, d) => sum + d.errors, 0),
  events_over_time: eventsOverTime,
  representative_traces: [],
});

describe("OverviewTab EventsUsersChart redraw on equal-length data changes", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    apexInstances.length = 0;
  });

  it("rebuilds the chart when switching issues with the same number of day buckets", () => {
    const seriesA = makeSeries([2, 3, 4]);
    const seriesB = makeSeries([10, 20, 30]);

    mockOverview.mockReturnValue({
      data: makeOverview(seriesA),
      isLoading: false,
    });

    const { rerender } = render(
      <OverviewTab
        _error={{ cluster_id: "cluster-a", project_id: "proj-1", source: "scanner" }}
      />,
    );

    expect(apexConstructor).toHaveBeenCalledTimes(1);
    const firstInstance = apexInstances[0];
    expect(firstInstance.opts.series[0].data.map((p) => p.y)).toEqual([2, 3, 4]);

    mockOverview.mockReturnValue({
      data: makeOverview(seriesB),
      isLoading: false,
    });
    rerender(
      <OverviewTab
        _error={{ cluster_id: "cluster-b", project_id: "proj-1", source: "scanner" }}
      />,
    );

    expect(apexConstructor).toHaveBeenCalledTimes(2);
    expect(firstInstance.destroy).toHaveBeenCalledTimes(1);
    expect(apexInstances[1].opts.series[0].data.map((p) => p.y)).toEqual([
      10, 20, 30,
    ]);
    expect(screen.getAllByText("60").length).toBeGreaterThan(0);
  });

  it("rebuilds on an in-place refetch with higher counts and skips rebuilds when the data reference is unchanged", () => {
    const initial = makeSeries([2, 3, 4]);
    const refetched = makeSeries([2, 3, 9]);

    mockOverview.mockReturnValue({
      data: makeOverview(initial),
      isLoading: false,
    });

    const { rerender } = render(
      <OverviewTab
        _error={{ cluster_id: "cluster-a", project_id: "proj-1", source: "scanner" }}
      />,
    );

    expect(apexConstructor).toHaveBeenCalledTimes(1);

    // Rerender with the exact same events_over_time reference -> no rebuild.
    rerender(
      <OverviewTab
        _error={{ cluster_id: "cluster-a", project_id: "proj-1", source: "scanner" }}
      />,
    );
    expect(apexConstructor).toHaveBeenCalledTimes(1);

    // Refetch produces a new array of equal length with updated last-day count.
    mockOverview.mockReturnValue({
      data: makeOverview(refetched),
      isLoading: false,
    });
    rerender(
      <OverviewTab
        _error={{ cluster_id: "cluster-a", project_id: "proj-1", source: "scanner" }}
      />,
    );

    expect(apexConstructor).toHaveBeenCalledTimes(2);
    expect(apexInstances[0].destroy).toHaveBeenCalledTimes(1);
    expect(apexInstances[1].opts.series[0].data.map((p) => p.y)).toEqual([
      2, 3, 9,
    ]);
  });
});
