import React from "react";
/* eslint-env node */
import {
  afterAll,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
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

  it("labels the low-volume summary as All time when showing all-time event and user totals", () => {
    mockOverview.mockReturnValue({
      data: {
        representative_total: 42,
        events_over_time: [
          { date: "2026-12-01", errors: 1, users: 0 },
          { date: "2026-12-02", errors: 2, users: 0 },
        ],
        representative_traces: [],
      },
      isLoading: false,
    });

    render(
      <OverviewTab
        _error={{
          cluster_id: "cluster-low-volume",
          project_id: "proj-1",
          source: "scanner",
          users_affected: 7,
        }}
      />,
    );

    expect(apexConstructor).not.toHaveBeenCalled();
    expect(screen.getByText("All time")).toBeInTheDocument();
    expect(screen.queryByText("Last 7 days")).not.toBeInTheDocument();
    expect(screen.getByText("42 events · 7 users")).toBeInTheDocument();
  });

  it("omits the user count suffix when users_affected is not provided", () => {
    mockOverview.mockReturnValue({
      data: {
        representative_total: 1,
        events_over_time: [{ date: "2026-12-01", errors: 1, users: 0 }],
        representative_traces: [],
      },
      isLoading: false,
    });

    render(
      <OverviewTab
        _error={{
          cluster_id: "cluster-no-users",
          project_id: "proj-1",
          source: "scanner",
        }}
      />,
    );

    expect(screen.getByText("All time")).toBeInTheDocument();
    expect(screen.getByText("1 event")).toBeInTheDocument();
    expect(screen.queryByText(/\d+\s+users?/i)).not.toBeInTheDocument();
  });
});

// Use --pool=forks: timezone changes must reach the worker's native Date.
// The offset assertion keeps a UTC-only run from masking a regression.
describe.each([
  { timezone: "America/New_York", offset: 300 },
  { timezone: "UTC", offset: 0 },
])("OverviewTab events chart days in $timezone", ({ timezone, offset }) => {
  let previousTimezone;

  beforeAll(() => {
    previousTimezone = process.env.TZ;
    process.env.TZ = timezone;
  });

  afterAll(() => {
    if (previousTimezone === undefined) delete process.env.TZ;
    else process.env.TZ = previousTimezone;
  });

  beforeEach(() => {
    expect(new Date(2026, 11, 20).getTimezoneOffset()).toBe(offset);
    vi.clearAllMocks();
    apexInstances.length = 0;
  });

  it("labels each bucket with its own calendar day", () => {
    mockOverview.mockReturnValue({
      data: {
        representative_total: 0,
        representative_traces: [],
        events_over_time: [{ date: "2026-12-20", errors: 5, users: 2 }],
      },
      isLoading: false,
    });

    render(<OverviewTab _error={{ cluster_id: "E-1" }} />);

    const options = apexInstances
      .map((inst) => inst.opts)
      .find((o) => o.chart?.type === "line");
    const [events, users] = options.series;
    const x = events.data[0].x;
    expect(options.xaxis.labels.formatter(x)).toBe("Dec 20");
    expect(options.tooltip.x.formatter(x)).toBe("Dec 20, 2026");
    expect(users.data[0]).toEqual({ x, y: 2 });
  });
});
