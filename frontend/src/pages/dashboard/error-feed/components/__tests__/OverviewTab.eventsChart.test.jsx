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
import { render } from "src/utils/test-utils";
import OverviewTab from "../OverviewTab";

const state = vi.hoisted(() => ({ data: {}, charts: [] }));

vi.mock("apexcharts", () => ({
  default: class {
    constructor(_el, options) {
      state.charts.push(options);
    }

    render() {}

    destroy() {}

    updateOptions() {}
  },
}));

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedOverview: () => ({ data: state.data, isLoading: false }),
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({
    data: undefined,
    isLoading: false,
    isError: false,
  }),
}));

vi.mock("src/api/shared-links", () => ({
  useSharedIssueTrace: () => ({ data: undefined, isLoading: false }),
}));

vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));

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
    state.charts = [];
  });

  it("labels each bucket with its own calendar day", () => {
    state.data = {
      representative_total: 0,
      representative_traces: [],
      events_over_time: [{ date: "2026-12-20", errors: 5, users: 2 }],
    };

    render(<OverviewTab _error={{ cluster_id: "E-1" }} />);

    const options = state.charts.find((o) => o.chart?.type === "line");
    const [events, users] = options.series;
    const x = events.data[0].x;
    expect(options.xaxis.labels.formatter(x)).toBe("Dec 20");
    expect(options.tooltip.x.formatter(x)).toBe("Dec 20, 2026");
    expect(users.data[0]).toEqual({ x, y: 2 });
  });
});
