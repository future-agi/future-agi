/* eslint-env node */
import React from "react";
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
import TrendsTab from "../TrendsTab";

// The windows and the no-data states are under test; the charts are stubs.
const state = vi.hoisted(() => ({
  data: {},
  calls: [],
  respond: null,
  charts: [],
}));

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
  useErrorFeedTrends: (clusterId, params) => {
    state.calls.push([clusterId, params]);
    if (state.respond) return state.respond(clusterId, params);
    return { data: state.data, isLoading: false };
  },
}));
vi.mock("react-apexcharts", () => ({ default: () => null }));
// The browser zone differs from the API's, so titles must name the API's.
vi.mock("src/sections/common/format/fmt", async (importOriginal) => ({
  ...(await importOriginal()),
  viewerTimeZone: () => "America/Los_Angeles",
}));

const error = { cluster_id: "E-1" };
const payload = (overrides) => ({
  metrics: [],
  events_over_time: [],
  score_trends: [],
  activity_heatmap: [],
  time_zone: "Asia/Kolkata",
  ...overrides,
});
const ticksOf = ({ min, max, tickAmount }) =>
  Array.from(
    { length: tickAmount + 1 },
    (_, i) => min + ((max - min) / tickAmount) * i,
  );

describe("TrendsTab windows", () => {
  beforeEach(() => {
    state.calls = [];
    state.respond = null;
    state.charts = [];
  });

  it("plots each day bucket at local midnight of that calendar day", () => {
    state.data = payload({
      events_over_time: [{ date: "2026-12-21", errors: 2, passing: 3 }],
    });
    // West of UTC, a UTC-midnight parse would land on the day before.
    const previousTz = process.env.TZ;
    process.env.TZ = "America/Los_Angeles";
    try {
      render(<TrendsTab error={error} />);

      const [errors, traffic] = state.charts[0].series;
      const localMidnight = new Date(2026, 11, 21).getTime();
      expect(localMidnight).not.toBe(Date.UTC(2026, 11, 21));
      expect(errors.data).toEqual([{ x: localMidnight, y: 2 }]);
      expect(traffic.data).toEqual([{ x: localMidnight, y: 5 }]);
    } finally {
      if (previousTz === undefined) delete process.env.TZ;
      else process.env.TZ = previousTz;
    }
  });

  it("gives the count axes distinct whole-number ticks", () => {
    state.data = payload({
      events_over_time: [
        { date: "2026-12-20", errors: 14, passing: 0 },
        { date: "2026-12-21", errors: 15, passing: 22 },
      ],
    });

    render(<TrendsTab error={error} />);

    const [errorsAxis, trafficAxis] = state.charts[0].yaxis;
    const errorTicks = ticksOf(errorsAxis);
    expect(errorTicks).toEqual([14, 15]);
    const labels = errorTicks.map(errorsAxis.labels.formatter);
    expect(new Set(labels).size).toBe(labels.length);
    expect(errorsAxis.decimalsInFloat).toBe(0);

    const trafficTicks = ticksOf(trafficAxis);
    expect(trafficTicks.every(Number.isInteger)).toBe(true);
    expect(trafficTicks[0]).toBe(0);
    expect(trafficTicks.at(-1)).toBeGreaterThanOrEqual(37);
  });

  it.each([
    { low: 3, high: 480, minStep: 1 },
    { low: 1000, high: 1180, minStep: 100 },
  ])(
    "keeps $low..$high errors on at most 5 distinct whole-number ticks",
    ({ low, high, minStep }) => {
      state.data = payload({
        events_over_time: [
          { date: "2026-12-20", errors: low, passing: 0 },
          { date: "2026-12-21", errors: high, passing: 0 },
        ],
      });

      render(<TrendsTab error={error} />);

      const [errorsAxis] = state.charts[0].yaxis;
      const step = (errorsAxis.max - errorsAxis.min) / errorsAxis.tickAmount;
      expect(errorsAxis.tickAmount).toBeLessThanOrEqual(5);
      expect(Number.isInteger(step)).toBe(true);
      expect(step).toBeGreaterThanOrEqual(minStep);
      expect(errorsAxis.min).toBeLessThanOrEqual(low);
      expect(errorsAxis.max).toBeGreaterThanOrEqual(high);
      const labels = ticksOf(errorsAxis).map(errorsAxis.labels.formatter);
      expect(new Set(labels).size).toBe(labels.length);
    },
  );

  it("keeps a flat count series on a one-step whole-number axis", () => {
    state.data = payload({
      events_over_time: [
        { date: "2026-12-20", errors: 0, passing: 0 },
        { date: "2026-12-21", errors: 0, passing: 0 },
      ],
    });

    render(<TrendsTab error={error} />);

    const [errorsAxis] = state.charts[0].yaxis;
    expect(errorsAxis).toMatchObject({ min: 0, max: 1, tickAmount: 1 });
  });

  it("asks again without the zone when the zoned request fails", () => {
    state.respond = (clusterId, params) => {
      if (params.tz) return { data: undefined, isError: true };
      if (clusterId) {
        return { data: payload({ time_zone: "UTC" }), isLoading: false };
      }
      return { data: undefined, isLoading: false };
    };

    render(<TrendsTab error={error} />);

    expect(state.calls).toContainEqual(["E-1", { days: 14 }]);
    expect(screen.getByText("Score Trends (UTC)")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows the error state when the request without the zone fails too", () => {
    state.respond = () => ({ data: undefined, isError: true });

    render(<TrendsTab error={error} />);

    expect(screen.getByRole("alert")).toBeInTheDocument();
  });

  it("asks for the 14 day window the page is labelled with", () => {
    state.data = payload();

    render(<TrendsTab error={error} />);

    expect(state.calls[0]).toEqual([
      "E-1",
      { days: 14, tz: "America/Los_Angeles" },
    ]);
    expect(screen.getByText("Last 14 days")).toBeInTheDocument();
  });

  it("hides the delta of a metric with nothing to measure", () => {
    state.data = payload({
      metrics: [
        { label: "Avg eval score", value: "—", delta: 0, unit: "" },
        { label: "Error rate", value: "12%", delta: 3, unit: "%" },
      ],
    });

    render(<TrendsTab error={error} />);

    // Only the measured card keeps its "vs prev period" delta.
    expect(screen.getAllByText("vs prev period")).toHaveLength(1);
  });

  it("says the score chart has no scores in the window", () => {
    state.data = payload();

    render(<TrendsTab error={error} />);

    expect(
      screen.getByText("No eval scores in the last 14 days."),
    ).toBeInTheDocument();
  });

  it("labels the heatmap with its own 30 day window", () => {
    state.data = payload({
      activity_heatmap: [
        Array.from({ length: 24 }, (_, hour) => ({
          day: 0,
          hour,
          value: hour === 0 ? 2 : 0,
        })),
      ],
    });

    render(<TrendsTab error={error} />);

    expect(
      screen.getByText(
        "Activity Heatmap (errors by hour, last 30 days, Asia/Kolkata)",
      ),
    ).toBeInTheDocument();
  });

  it("names the API's time zone in the bucketed chart titles", () => {
    state.data = payload({
      activity_heatmap: [[{ day: 0, hour: 0, value: 1 }]],
    });

    render(<TrendsTab error={error} />);

    expect(screen.getByText("Score Trends (Asia/Kolkata)")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Activity Heatmap (errors by hour, last 30 days, Asia/Kolkata)",
      ),
    ).toBeInTheDocument();
  });

  it("hides vs prev when a score trend has only current-half scores", () => {
    state.data = payload({
      score_trends: [
        { label: "Faithfulness", current: 0.4, prev: null, sparkline: [0.4] },
      ],
    });

    render(<TrendsTab error={error} />);

    expect(screen.getByText("0.40")).toBeInTheDocument();
    expect(screen.queryByText("vs prev")).not.toBeInTheDocument();
  });

  it("renders em-dash and hides vs prev when current half has no scores", () => {
    state.data = payload({
      score_trends: [
        { label: "Faithfulness", current: null, prev: 0.7, sparkline: [0.7] },
      ],
    });

    render(<TrendsTab error={error} />);

    expect(screen.getByText("—")).toBeInTheDocument();
    expect(screen.queryByText("vs prev")).not.toBeInTheDocument();
  });

  it("shows vs prev delta when both halves have scores and renders 0.00 cleanly", () => {
    state.data = payload({
      score_trends: [
        {
          label: "Faithfulness",
          current: 0.8,
          prev: 0.5,
          sparkline: [0.5, 0.8],
        },
        { label: "Relevancy", current: 0, prev: null, sparkline: [0] },
      ],
    });

    render(<TrendsTab error={error} />);

    expect(screen.getByText("0.80")).toBeInTheDocument();
    expect(screen.getByText("+0.30")).toBeInTheDocument();
    expect(screen.getByText("0.00")).toBeInTheDocument();
    expect(screen.getAllByText("vs prev")).toHaveLength(1);
  });
});

// Use --pool=forks: timezone changes must reach the worker's native Date.
// The offset assertion keeps a UTC-only run from masking a regression.
describe.each([
  { timezone: "America/New_York", offset: 300 },
  { timezone: "UTC", offset: 0 },
])("TrendsTab events chart days in $timezone", ({ timezone, offset }) => {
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
    state.data = payload({
      events_over_time: [
        { date: "2026-12-20", errors: 3, passing: 2, users: 1 },
      ],
    });

    render(<TrendsTab error={error} />);

    const options = state.charts.find((o) => o.chart?.type === "line");
    const [errors, traffic] = options.series;
    const x = errors.data[0].x;
    expect(options.xaxis.labels.formatter(x)).toBe("Dec 20");
    expect(options.tooltip.x.formatter(x)).toBe("Dec 20, 2026");
    expect(traffic.data[0]).toEqual({ x, y: 5 });
  });
});
