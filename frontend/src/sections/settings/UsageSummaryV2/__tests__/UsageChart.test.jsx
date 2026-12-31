import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import UsageChart from "../UsageChart";
import { usageBars } from "../usage-chart-bars";

const mocks = vi.hoisted(() => ({ get: vi.fn(), chart: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: {
    settings: { v2: { usageTimeSeries: "/usage/v2/usage-time-series/" } },
  },
}));
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    mocks.chart(props);
    return <div data-testid="usage-chart" />;
  },
}));

const DEC_31 = new Date("2026-12-31T01:00:00Z");
const labels = (bars) => bars.map((bar) => bar.label);
const usages = (bars) => bars.map((bar) => bar.usage);

describe("the bars of a month", () => {
  it("has one for each day so far, and 0 for a day without usage", () => {
    const bars = usageBars(
      [
        { date: "2026-12-04", usage: 3 },
        { date: "2026-12-02", usage: 1.5 },
      ],
      { period: "2026-12", now: Date.parse("2026-12-05T23:30:00Z") },
    );
    expect(labels(bars)).toEqual(["Dec 1", "Dec 2", "Dec 3", "Dec 4", "Dec 5"]);
    expect(usages(bars)).toEqual([0, 1.5, 0, 3, 0]);
  });

  it("covers the whole of a month that is over", () => {
    const bars = usageBars([{ date: "2026-02-10", usage: 1 }], {
      period: "2026-02",
      now: DEC_31.getTime(),
    });
    expect(bars).toHaveLength(28);
    expect(bars[27].label).toBe("Feb 28");
  });

  it("keeps a day the server counts and this computer has not reached", () => {
    const bars = usageBars([{ date: "2026-12-03", usage: 1 }], {
      period: "2026-12",
      now: Date.parse("2026-12-02T23:59:00Z"),
    });
    expect(bars.at(-1)).toEqual({ label: "Dec 3", usage: 1 });
  });

  it.each([
    [undefined],
    [[]],
    [
      [
        { date: null, usage: 1 },
        { date: "soon", usage: 1 },
      ],
    ],
    [[{ date: "2026-12-01", usage: "many" }]],
  ])("has none for %o", (series) => {
    expect(usageBars(series, { period: "2026-12" })).toEqual([]);
  });
});

it("has one bar for each month of a range, across the year", () => {
  const bars = usageBars([{ date: "2026-12-01", usage: 7 }], {
    period: "2026-11",
    periodEnd: "2027-01",
  });
  expect(bars).toEqual([
    { label: "Nov 2026", usage: 0 },
    { label: "Dec 2026", usage: 7 },
    { label: "Jan 2027", usage: 0 },
  ]);
});

it("adds up what a range has of one month", () => {
  const bars = usageBars(
    [
      { date: "2026-12-01", usage: 7 },
      { date: "2026-12-15", usage: 2 },
    ],
    { period: "2026-11", periodEnd: "2026-12" },
  );
  expect(usages(bars)).toEqual([0, 9]);
});

describe("a month that cannot be read", () => {
  const series = [{ date: "2026-02-10", usage: 1 }];
  const now = DEC_31.getTime();

  it.each(["", "2026", "2026-13", "February", null, undefined])(
    "takes the month of the usage for the period %o",
    (period) => {
      const bars = usageBars(series, { period, now });
      expect(bars).toHaveLength(28);
      expect(bars[9]).toEqual({ label: "Feb 10", usage: 1 });
    },
  );

  it.each(["", "2026-13", "soon"])("draws days for the end %o", (periodEnd) => {
    const bars = usageBars(series, { period: "2026-02", periodEnd, now });
    expect(bars).toHaveLength(28);
  });

  it("starts a range at the first month with usage", () => {
    const bars = usageBars(series, { period: "", periodEnd: "2026-03", now });
    expect(labels(bars)).toEqual(["Feb 2026", "Mar 2026"]);
  });
});

describe("the usage chart", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.useFakeTimers({ toFake: ["Date"], now: DEC_31 });
  });
  afterEach(() => vi.useRealTimers());

  const show = (series, props) => {
    mocks.get.mockResolvedValue({ data: { result: { series } } });
    render(
      <UsageChart
        dimension="events"
        period="2026-12"
        displayUnit="events"
        {...props}
      />,
    );
  };

  it("draws bars from zero, by day and without a time of day", async () => {
    show([{ date: "2026-12-29", usage: 4 }]);
    await screen.findByTestId("usage-chart");

    const { type, options, series } = mocks.chart.mock.lastCall[0];
    expect(type).toBe("bar");
    expect(options.yaxis.min).toBe(0);
    expect(options.xaxis.type).toBe("category");
    expect(options.xaxis.categories).toHaveLength(31);
    expect(options.xaxis.categories[28]).toBe("Dec 29");
    expect(series[0].data[28]).toBe(4);
    expect(series[0].data[27]).toBe(0);
    expect(screen.getByText("Daily usage")).toBeInTheDocument();
  });

  it("says that a range is by month", async () => {
    show([{ date: "2026-12-01", usage: 4 }], {
      period: "2026-10",
      periodEnd: "2026-12",
    });
    expect(await screen.findByText("Usage by month")).toBeInTheDocument();
  });

  it("says that a range of one month is by day", async () => {
    show([{ date: "2026-12-01", usage: 4 }], { periodEnd: "2026-12" });
    expect(await screen.findByText("Daily usage")).toBeInTheDocument();
  });

  it.each([[[]], [[{ date: "2026-12-29", usage: 0 }]]])(
    "says that there is no usage for %o",
    async (series) => {
      show(series);
      expect(
        await screen.findByText("No usage data for this period"),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("usage-chart")).not.toBeInTheDocument();
    },
  );
});
