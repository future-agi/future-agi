import React from "react";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({ apex: [] }));

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    state.apex.push(props);
    return <div data-testid="apex" />;
  },
}));

import ForkChart, {
  END_LABEL_ROOM,
  MARKED_NOTE,
  MARKED_NOTE_DROP,
  PLOT_END_ROOM,
  chartLabel,
  cohortDays,
  counterfactualLevel,
  evalBreaks,
  forkChartModel,
  groupLevelOf,
  heldRateSeries,
  labelInk,
  markedNoteCrowded,
  placeEndLabels,
  plotScale,
  readoutAt,
  referenceLevel,
  valueScale,
  withCounterfactual,
  withReference,
} from "../ForkChart";
import {
  countWords,
  formatValue,
  headlineOf,
  mixLevelDigits,
  oddsTiles,
  waterfallModel,
  withRangeThatSays,
} from "../whyApi";
import { PROMPT_EVENT, explanation } from "./whyFixtures";

// The fixture's series runs Nov 23 to Nov 26 (72 hours); the onset is 46
// hours in, and the levels run from it to the series' end.
const ONSET = Date.parse("2026-11-24T22:00:00+00:00");
const at = (day) => Date.parse(`2026-11-${day}T00:00:00+00:00`);

// The chart's own layout once it has drawn: a 360 x 160 plot from (40, 20),
// its axis from 50 at the bottom to 100 at the top.
const GLOBALS = {
  translateX: 40,
  gridWidth: 360,
  translateY: 20,
  gridHeight: 160,
  minYArr: [50],
  maxYArr: [100],
};

const themeFor = (mode) => createTheme({ palette: palette(mode) });

const renderChart = (result, { worse = true, mode = "light" } = {}) =>
  render(
    <ThemeProvider theme={themeFor(mode)}>
      <ForkChart result={result} worse={worse} bucket="hour" />
    </ThemeProvider>,
  );

const measure = (globals = GLOBALS) =>
  act(() => {
    state.apex.at(-1).options.chart.events.mounted(null, { globals });
  });

// The lead's comparison with the group without it at `without` ± `ci`; the
// project was at 92 before the onset.
const withoutAt = (without, ci = 1.4) => {
  const base = explanation().result;
  return explanation({
    result: {
      comparisons: {
        ...base.comparisons,
        [PROMPT_EVENT]: {
          ...base.comparisons[PROMPT_EVENT],
          without: { value: without, n: 310, items: 310, ci },
        },
      },
    },
  }).result;
};

const noise = () =>
  explanation({
    result: {
      change: {
        onset: null,
        segments: [],
        normal_band: { lo: 80, hi: 95, method: "same_weekday_4w" },
        is_noise: true,
      },
    },
  }).result;

const px = (element, side) => parseFloat(getComputedStyle(element)[side]);

// Words in an element as the budget counts them, text node by text node, so
// words in sibling elements are not run together.
function wordsIn(element) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  let words = 0;
  while (walker.nextNode()) words += countWords(walker.currentNode.textContent);
  return words;
}

beforeEach(() => {
  state.apex = [];
});

describe("readoutAt", () => {
  const model = forkChartModel(explanation().result, { bucket: "hour" });
  const labels = (readout) => readout.rows.map((row) => [row.label, row.text]);

  it("reads each point's own overall value after the onset, and no level, which is an average", () => {
    // Two points after the onset, each its own value. Neither hour has a
    // share measured: Nov 25 00:00 falls between the ramp's rows, and
    // Nov 26 00:00 after its last, at Nov 25 03:00.
    const readout = readoutAt(model, at(26), "%");
    expect(readout.when).toBe("Nov 26, 00:00 UTC");
    expect(readout.side).toBe("After");
    expect(labels(readout)).toEqual([["Overall", "61%"]]);
    const earlier = readoutAt(model, at(25), "%");
    expect(earlier.side).toBe("After");
    expect(labels(earlier)).toEqual([["Overall", "64%"]]);
  });

  it("reads the share measured in the point's own hour, a zero included", () => {
    // Hourly points from the onset; the ramp measured 23:00, 00:00 and
    // 02:00 only.
    const base = explanation().result;
    const hour = (h) => ONSET + h * 3600 * 1000;
    const iso = (h) => new Date(hour(h)).toISOString();
    const result = {
      ...base,
      series: {
        unit: "%",
        points: [0, 1, 2, 3, 4, 5].map((h) => ({
          t: iso(h),
          value: 90 - h,
          n: 50,
        })),
      },
      events: base.events.map((event) =>
        event.id === PROMPT_EVENT
          ? {
              ...event,
              ramp: [
                { t: iso(1), share: 0.3 },
                { t: iso(2), share: 0 },
                { t: iso(4), share: 0.6 },
              ],
            }
          : event,
      ),
    };
    const hourly = forkChartModel(result, { bucket: "hour" });
    const share = (h) =>
      readoutAt(hourly, hour(h), "%").rows.find((row) => row.key === "share")
        ?.text ?? null;
    expect([1, 2, 3, 4, 5].map(share)).toEqual([
      "30%",
      // Measured at 0, so read as 0.
      "0%",
      // A gap between rows: nothing carried over from the hour before.
      null,
      "60%",
      // Past the last row.
      null,
    ]);
    // Daily points hold whole days, so no hour's share is read for them.
    const daily = forkChartModel(result, { bucket: "day" });
    expect(daily.ramp).toEqual([]);
    expect(readoutAt(daily, hour(1), "%").rows.map((row) => row.key)).toEqual([
      "overall",
    ]);
  });

  it("reads the overall value only before the onset", () => {
    const readout = readoutAt(model, at(23), "%");
    expect(readout.side).toBe("Before");
    expect(labels(readout)).toEqual([["Overall", "92%"]]);
  });

  it("snaps to the nearest point", () => {
    expect(readoutAt(model, at(23) + 3 * 3600 * 1000, "%").t).toBe(at(23));
    expect(readoutAt(model, ONSET, "%").t).toBe(at(25));
  });

  it("reads the normal range, with no side, when nothing moved", () => {
    const readout = readoutAt(forkChartModel(noise()), at(26), "%");
    expect(readout.side).toBeNull();
    expect(labels(readout)).toEqual([
      ["Overall", "61%"],
      ["Normal range", "80%–95%"],
    ]);
  });

  it("draws a share's normal range between 0% and 100%", () => {
    const base = noise();
    const model = forkChartModel({
      ...base,
      change: {
        ...base.change,
        normal_band: { lo: -42, hi: 175, method: "before_change" },
      },
    });
    expect(model.band).toEqual({ lo: 0, hi: 100, at: null });
    const drawn = model.series.find((line) => line.role === "normal");
    expect(drawn.data.every(({ y }) => y[0] === 0 && y[1] === 100)).toBe(true);
    expect(labels(readoutAt(model, at(26), "%"))[1]).toEqual([
      "Normal range",
      "0%–100%",
    ]);
  });

  it("reads a same-weekday range only at the last point's weekday and hour", () => {
    // A week before the last point, then the last days: the range was read
    // for Thursdays at 00:00 UTC, the last point's weekday and hour.
    const base = noise();
    const weekly = forkChartModel({
      ...base,
      series: {
        ...base.series,
        points: [
          { t: "2026-11-19T00:00:00+00:00", value: 87, n: 120 },
          ...base.series.points,
        ],
      },
    });
    expect(weekly.band).toEqual({ lo: 80, hi: 95, at: at(26) });
    const keys = (t) => readoutAt(weekly, t, "%").rows.map((row) => row.key);
    expect(keys(at(19))).toEqual(["overall", "normal"]);
    expect(keys(at(23))).toEqual(["overall"]);
    expect(keys(at(25))).toEqual(["overall"]);
    expect(keys(at(26))).toEqual(["overall", "normal"]);
    // A range read from every point before holds at every point.
    const before = forkChartModel({
      ...base,
      change: {
        ...base.change,
        normal_band: { lo: 80, hi: 95, method: "before_change" },
      },
    });
    expect(before.band.at).toBeNull();
    expect(readoutAt(before, at(23), "%").rows.map((row) => row.key)).toEqual([
      "overall",
      "normal",
    ]);
  });

  it("has no share row when the change has no ramp", () => {
    const base = explanation().result;
    const noRamp = forkChartModel(
      {
        ...base,
        events: base.events.map((event) => ({ ...event, ramp: null })),
      },
      { bucket: "hour" },
    );
    expect(noRamp.ramp).toEqual([]);
    const keys = readoutAt(noRamp, at(26), "%").rows.map((row) => row.key);
    expect(keys).toEqual(["overall"]);
  });

  it("is null with nothing to read", () => {
    expect(readoutAt(null, at(26), "%")).toBeNull();
    expect(readoutAt(model, Number.NaN, "%")).toBeNull();
  });
});

describe("plotScale and placeEndLabels", () => {
  it("reads the plot's top, height and axis ends", () => {
    expect(plotScale({ globals: GLOBALS })).toEqual({
      top: 20,
      height: 160,
      min: 50,
      max: 100,
    });
    expect(
      plotScale({
        globals: { translateY: 20, gridHeight: 160, minY: 0, maxY: 1 },
      }),
    ).toEqual({ top: 20, height: 160, min: 0, max: 1 });
  });

  it("is null when the layout does not say", () => {
    expect(plotScale({})).toBeNull();
    const across = { translateX: 40, gridWidth: 360 };
    expect(plotScale({ globals: across })).toBeNull();
    expect(plotScale({ globals: { ...GLOBALS, maxYArr: [50] } })).toBeNull();
    expect(plotScale({ globals: { ...GLOBALS, gridHeight: 0 } })).toBeNull();
  });

  it("puts each label on its level, and pushes close ones apart", () => {
    const scale = { top: 0, height: 100, min: 0, max: 100 };
    const far = placeEndLabels(
      [
        { role: "with", value: 20 },
        { role: "without", value: 80 },
      ],
      scale,
    );
    expect(far.map((line) => [line.role, line.y])).toEqual([
      ["without", 20],
      ["with", 80],
    ]);
    const close = placeEndLabels(
      [
        { role: "with", value: 60 },
        { role: "without", value: 61 },
      ],
      scale,
    );
    expect(close[1].y - close[0].y).toBeGreaterThanOrEqual(17.99);
    // Pushed apart about where they were.
    expect((close[0].y + close[1].y) / 2).toBeCloseTo(39.5);
    expect(placeEndLabels(far, null)).toEqual([]);
  });
});

describe("labelInk", () => {
  it.each(["light", "dark"])(
    "colours the change that leads by its news in %s, the rest muted",
    (mode) => {
      const theme = themeFor(mode);
      expect(labelInk(theme, "with", true)).toEqual({
        color: theme.palette.status.danger.fg,
        weight: 600,
      });
      expect(labelInk(theme, "with", false).color).toBe(
        theme.palette.status.success.fg,
      );
      expect(labelInk(theme, "with", null).color).toBe(
        theme.palette.text.primary,
      );
      expect(labelInk(theme, "without", true)).toEqual({
        color: theme.palette.text.secondary,
        weight: 500,
      });
    },
  );
});

describe("valueScale", () => {
  it("holds every point and band, with ticks that read apart", () => {
    // The A+B cost story: a band from the days before, the line rising past.
    const scale = valueScale([
      { data: [{ y: [0.0478, 0.0492] }, { y: [0.0478, 0.0492] }] },
      { data: [{ y: 0.0481 }, { y: 0.0491 }, { y: 0.0605 }, { y: 0.061 }] },
    ]);
    expect(scale.min).toBeLessThanOrEqual(0.0478);
    expect(scale.max).toBeGreaterThanOrEqual(0.061);
    const step = (scale.max - scale.min) / scale.tickAmount;
    const ticks = Array.from({ length: scale.tickAmount + 1 }, (_, i) =>
      formatValue(scale.min + i * step, "USD", scale.digits),
    );
    expect(new Set(ticks).size).toBe(ticks.length);
    expect(ticks).toEqual(["$0.045", "$0.05", "$0.055", "$0.06", "$0.065"]);
  });

  it("never runs below zero for values that are not, and spans a flat line", () => {
    expect(valueScale([{ data: [{ y: 3 }, { y: 3100 }] }])).toMatchObject({
      min: 0,
      max: 4000,
      tickAmount: 4,
      digits: 0,
    });
    const flat = valueScale([{ data: [{ y: 120 }, { y: 120 }] }]);
    expect(flat.max).toBeGreaterThan(flat.min);
    expect(flat.min).toBeLessThanOrEqual(120);
    expect(flat.max).toBeGreaterThanOrEqual(120);
    expect(valueScale([{ data: [{ y: null }] }])).toEqual({});
  });
});

describe("ForkChart", () => {
  it("gives a cost the axis of every value it draws, not of the days before", () => {
    const points = [0.048, 0.049, 0.06, 0.061].map((value, i) => ({
      t: new Date(at(23 + i)).toISOString(),
      value,
    }));
    renderChart({
      series: { unit: "USD", points },
      change: {
        onset: { t: points[2].t, delta: 0.011 },
        segments: [{ mean: 0.0485 }, { mean: 0.0605 }],
      },
    });
    const { yaxis } = state.apex.at(-1).options;
    expect(yaxis.min).toBeLessThanOrEqual(0.048);
    expect(yaxis.max).toBeGreaterThanOrEqual(0.061);
    const step = (yaxis.max - yaxis.min) / yaxis.tickAmount;
    const ticks = Array.from({ length: yaxis.tickAmount + 1 }, (_, i) =>
      yaxis.labels.formatter(yaxis.min + i * step),
    );
    expect(new Set(ticks).size).toBe(ticks.length);
    expect(ticks).toContain("$0.06");
  });

  it.each(["light", "dark"])(
    "uses the real 0–100 rate range and highlights a move without a cohort in %s",
    (mode) => {
      const points = [0, 0, 100, 100].map((value, i) => ({
        t: new Date(at(23 + i)).toISOString(),
        value,
      }));
      renderChart(
        {
          series: { unit: "%", points },
          change: {
            onset: { t: points[2].t, delta: 100 },
            segments: [{ mean: 0 }, { mean: 100 }],
          },
        },
        { mode },
      );
      const { options, series } = state.apex.at(-1);
      expect(options.yaxis).toMatchObject({ min: 0, max: 100, tickAmount: 4 });
      expect(series[0].data.map((p) => p.y)).toEqual([0, 0, null, null]);
      expect(series[1].data.map((p) => p.y)).toEqual([null, 0, 100, 100]);
      expect(series[1].data.map((p) => p.x)).toEqual(
        points.map((point) => Date.parse(point.t)),
      );
      expect(options.colors[1]).toBe(
        themeFor(mode).palette.status.danger.solid,
      );
      expect(screen.queryByTestId("why-fork-legend")).toBeNull();
      expect(
        screen.getByRole("img", { name: "The number over time" }),
      ).toBeInTheDocument();
    },
  );

  it("draws the return from the final incident point without colouring earlier data as recovery", () => {
    const points = [0, 0, 100, 100, 0, 0].map((value, i) => ({
      t: new Date(at(23 + i)).toISOString(),
      value,
    }));
    renderChart({
      series: { unit: "%", points },
      change: {
        onset: { t: points[2].t, delta: 100 },
        segments: [{ mean: 0 }, { mean: 100 }],
      },
      change_journey: {
        transitions: [{}, { at: points[4].t, kind: "recovery" }],
      },
    });
    const { options, series } = state.apex.at(-1);
    expect(series.map((line) => line.data.map((p) => p.y))).toEqual([
      [0, 0, null, null, null, null],
      [null, 0, 100, 100, null, null],
      [null, null, null, 100, 0, 0],
    ]);
    expect(options.colors[2]).toBe(
      themeFor("light").palette.status.success.solid,
    );
  });
  it("holds a rate's band to 100% when it passes it, so the axis stops there", () => {
    renderChart(withoutAt(99, 3));
    const { options, series } = state.apex.at(-1);
    // A rate's axis never runs past 100% (it ran to 200% before).
    expect(options.yaxis.max).toBe(100);
    const bands = series
      .filter((line) => line.type === "rangeArea")
      .flatMap((line) => line.data.map((point) => point.y));
    expect(bands.length).toBeGreaterThan(0);
    for (const [low, high] of bands) {
      expect(low).toBeGreaterThanOrEqual(0);
      expect(high).toBeLessThanOrEqual(100);
    }
  });

  it("holds a rate's values and bands to 0–100%, and leaves other units", () => {
    const lines = [
      {
        type: "line",
        data: [
          { x: 1, y: 101 },
          { x: 2, y: null },
        ],
      },
      { type: "rangeArea", data: [{ x: 1, y: [-2, 103] }] },
    ];
    expect(heldRateSeries(lines, "%")).toEqual([
      {
        type: "line",
        data: [
          { x: 1, y: 100 },
          { x: 2, y: null },
        ],
      },
      { type: "rangeArea", data: [{ x: 1, y: [0, 100] }] },
    ]);
    expect(heldRateSeries(lines, "ms")).toBe(lines);
  });

  it("supports inspecting a point by touch", () => {
    renderChart(explanation().result);
    measure();
    const chart = screen.getByTestId("why-fork-hover");
    fireEvent.touchStart(chart, { touches: [{ clientX: 0 }] });
    expect(screen.getByTestId("why-fork-readout")).toHaveTextContent("Nov 23");
    fireEvent.touchMove(chart, { touches: [{ clientX: 360 }] });
    expect(screen.getByTestId("why-fork-readout")).toHaveTextContent("Nov 26");
  });

  it("names the levels in a legend until the chart reports its plot", () => {
    renderChart(explanation().result);
    expect(screen.getByTestId("why-fork-legend")).toBeInTheDocument();
    expect(screen.queryByTestId("why-fork-end-label")).toBeNull();
    expect(screen.queryByTestId("why-fork-hover")).toBeNull();
    // Where across, but not where down: still the legend.
    measure({ translateX: 40, gridWidth: 360 });
    expect(screen.getByTestId("why-fork-legend")).toBeInTheDocument();
    expect(screen.queryByTestId("why-fork-end-label")).toBeNull();
  });

  it("goes back to the legend and the stock tooltip when a redraw stops saying where the plot is", () => {
    renderChart(explanation().result);
    const tooltip = () => state.apex.at(-1).options.tooltip;
    // Until the plot is placed, the stock tooltip reads the overall line.
    expect(tooltip().enabled).toBe(true);
    const series = state.apex.at(-1).series.map((s) => s.name);
    expect(tooltip().enabledOnSeries).toEqual([series.indexOf("Overall")]);
    measure();
    expect(screen.getAllByTestId("why-fork-end-label")).toHaveLength(2);
    expect(screen.getByTestId("why-fork-hover")).toBeInTheDocument();
    expect(tooltip().enabled).toBe(false);
    // A redraw with no plot width: nothing is drawn where it used to be.
    act(() => {
      state.apex.at(-1).options.chart.events.updated(null, {
        globals: { ...GLOBALS, gridWidth: 0 },
      });
    });
    expect(screen.queryByTestId("why-fork-end-label")).toBeNull();
    expect(screen.queryByTestId("why-fork-hover")).toBeNull();
    expect(screen.getByTestId("why-fork-legend")).toBeInTheDocument();
    expect(tooltip().enabled).toBe(true);
  });

  it("keeps the readout and Before/After when the axis ends are not reported", () => {
    renderChart(explanation().result);
    // Where the plot sits, but not its axis ends.
    measure({
      translateX: 40,
      gridWidth: 360,
      translateY: 20,
      gridHeight: 160,
    });
    expect(screen.getByTestId("why-fork-hover")).toBeInTheDocument();
    expect(screen.getByTestId("why-fork-before")).toBeInTheDocument();
    expect(screen.getByTestId("why-fork-after")).toBeInTheDocument();
    // The levels stay in the legend.
    expect(screen.getByTestId("why-fork-legend")).toBeInTheDocument();
    expect(screen.queryByTestId("why-fork-end-label")).toBeNull();
    fireEvent.mouseMove(screen.getByTestId("why-fork-hover"), {
      clientX: 360,
    });
    expect(screen.getByTestId("why-fork-readout")).toBeInTheDocument();
  });

  it("names a release's other side by the releases before it", () => {
    // As its paired bars' tooltip does ("Earlier releases"), not "The rest".
    const base = explanation().result;
    const result = {
      ...base,
      events: base.events.map((event) =>
        event.id === PROMPT_EVENT
          ? { ...event, kind: "agent", label: "Agent 1.9" }
          : event,
      ),
    };
    const model = forkChartModel(result, { bucket: "hour" });
    expect(model.forkLines.map((line) => [line.role, line.name])).toEqual([
      ["with", "Agent 1.9"],
      ["without", "Earlier releases"],
    ]);
  });

  it.each(["light", "dark"])(
    "labels each level at the plot's end in %s, the legend gone",
    (mode) => {
      renderChart(explanation().result, { mode });
      measure();
      const theme = themeFor(mode);
      const labels = screen.getAllByTestId("why-fork-end-label");
      const read = (label) => [
        label.dataset.role,
        within(label).getByTestId("why-fork-end-name").textContent,
        within(label).getByTestId("why-fork-end-value").textContent,
      ];
      expect(labels.map(read)).toEqual([
        ["without", "Earlier versions", "91%"],
        ["with", "Prompt v2.4", "55%"],
      ]);
      const [without, withLine] = labels;
      // 91 and 55 on an axis from 50 to 100, 160px tall from 20px down.
      expect(px(without, "top")).toBeCloseTo(20 + (9 / 50) * 160);
      expect(px(withLine, "top")).toBeCloseTo(20 + (45 / 50) * 160);
      expect(px(withLine, "left")).toBe(40 + 360 + 8);
      // A change for the worse: its label in the danger colour, the rest muted.
      expect(within(withLine).getByTestId("why-fork-end-value")).toHaveStyle({
        color: theme.palette.status.danger.fg,
      });
      expect(within(without).getByTestId("why-fork-end-name")).toHaveStyle({
        color: theme.palette.text.secondary,
      });
      expect(screen.queryByTestId("why-fork-legend")).toBeNull();
      expect(screen.queryByTestId("why-fork-drift")).toBeNull();
    },
  );

  it("keeps a long name's value whole, cutting the name instead", async () => {
    const long = "Prompt version checkout-assistant-system-prompt-2026-11-24";
    const base = explanation().result;
    renderChart({
      ...base,
      events: base.events.map((event) =>
        event.id === PROMPT_EVENT ? { ...event, label: long } : event,
      ),
    });
    measure();
    const label = screen
      .getAllByTestId("why-fork-end-label")
      .find((element) => element.dataset.role === "with");
    // The name is cut with an ellipsis on one line, not wrapped.
    const name = within(label).getByTestId("why-fork-end-name");
    expect(name).toHaveStyle({
      overflow: "hidden",
      textOverflow: "ellipsis",
      whiteSpace: "nowrap",
    });
    const value = within(label).getByTestId("why-fork-end-value");
    expect(value.textContent).toBe("55%");
    expect(value).toHaveStyle({ flexShrink: "0" });
    // The whole name is in the tooltip.
    fireEvent.mouseOver(name);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      `${long} 55% ± 1.9 points`,
    );
  });

  it("labels only the levels that reach the plot's end, naming earlier ones in the legend", () => {
    // The series runs to Dec 10, the levels a week past the onset.
    const base = explanation().result;
    const long = {
      ...base,
      series: {
        ...base.series,
        points: [
          ...base.series.points,
          { t: "2026-12-10T00:00:00+00:00", value: 60 },
        ],
      },
    };
    const model = forkChartModel(long);
    for (const line of model.forkLines) {
      expect(line.to).toBe(ONSET + 7 * 24 * 3600 * 1000);
      expect(line.to).toBeLessThan(model.to);
    }
    renderChart(long);
    // No room is kept for labels that would sit past where the levels end.
    expect(state.apex.at(-1).options.grid.padding).toEqual({
      right: PLOT_END_ROOM,
    });
    measure();
    expect(screen.queryByTestId("why-fork-end-label")).toBeNull();
    const legend = screen.getByTestId("why-fork-legend");
    expect(within(legend).getByText("Prompt v2.4")).toBeInTheDocument();
    expect(within(legend).getByText("Earlier versions")).toBeInTheDocument();
  });

  it("makes room right of the plot only when there are levels to label", () => {
    renderChart(explanation().result);
    expect(state.apex.at(-1).options.grid.padding).toEqual({
      right: END_LABEL_ROOM,
    });
    state.apex = [];
    renderChart(noise());
    expect(state.apex.at(-1).options.grid.padding).toEqual({
      right: PLOT_END_ROOM,
    });
  });

  it("gives that room back on a narrow page, where the legend names the levels", () => {
    renderChart(explanation().result);
    // The first draw keeps the room, before the chart says how wide it is.
    expect(state.apex.at(-1).options.grid.padding).toEqual({
      right: END_LABEL_ROOM,
    });
    measure({ ...GLOBALS, gridWidth: 160, svgWidth: 390 });
    expect(screen.queryByTestId("why-fork-end-label")).toBeNull();
    // An update merges into the options drawn, so the room is set, not left out.
    expect(state.apex.at(-1).options.grid.padding).toEqual({
      right: PLOT_END_ROOM,
    });
  });

  it("leaves the day out of a long release name a narrow chart would cut", () => {
    const name = "gpt-3.5-turbo-0301 → 0613";
    const draw = (globals) => {
      state.apex = [];
      const { unmount } = render(
        <ThemeProvider theme={themeFor("light")}>
          <ForkChart
            result={explanation().result}
            bucket="hour"
            releases={[{ id: "m", name, t: ONSET + 3600 * 1000 }]}
          />
        </ThemeProvider>,
      );
      measure(globals);
      const { xaxis } = state.apex.at(-1).options.annotations;
      unmount();
      return xaxis.map((line) => line.label?.text);
    };
    const phone = { ...GLOBALS, translateX: 60, gridWidth: 304, svgWidth: 390 };
    expect(draw(phone)).toContain(name);
    const desk = { ...GLOBALS, translateX: 60, gridWidth: 900, svgWidth: 1130 };
    expect(draw(desk)).toContain(`${name} · Nov 24`);
  });

  it("gives the likely range in the end label's tooltip", async () => {
    renderChart(explanation().result);
    measure();
    const label = screen
      .getAllByTestId("why-fork-end-label")
      .find((element) => element.dataset.role === "with");
    fireEvent.mouseOver(within(label).getByTestId("why-fork-end-name"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Prompt v2.4 55% ± 1.9 points",
    );
  });

  it("puts Before and After either side of the onset", () => {
    renderChart(explanation().result);
    measure();
    const before = screen.getByTestId("why-fork-before");
    const after = screen.getByTestId("why-fork-after");
    expect(before).toHaveTextContent(/^Before$/);
    expect(after).toHaveTextContent(/^After$/);
    expect(px(before, "left")).toBe(44);
    // The onset is 46 of the plot's 72 hours in.
    expect(px(after, "left")).toBeCloseTo(40 + (46 / 72) * 360 + 6);
    expect(px(after, "top")).toBe(2);
  });

  it("ends Before where the earlier day did, and says the days between are not compared", () => {
    // Two stretches of days, the earlier one Nov 23 alone.
    const base = explanation().result;
    const [was, now] = base.change.segments;
    const across = (end) => ({
      ...base,
      change: {
        ...base.change,
        segments: [
          { ...was, end, n: 90 },
          { ...now, n: 80 },
        ],
      },
    });
    const day = across("2026-11-23T23:59:59+00:00");
    renderChart(day);
    measure();
    expect(screen.getByTestId("why-fork-before")).toBeInTheDocument();
    const between = screen.getByTestId("why-fork-between");
    expect(between).toHaveTextContent(/^Not compared$/);
    expect(px(between, "left")).toBeCloseTo(40 + (24 / 72) * 360 + 6);
    const side = (result, t) =>
      readoutAt(forkChartModel(result, { bucket: "hour" }), t, "%").side;
    expect([at(23), at(24), at(25)].map((t) => side(day, t))).toEqual([
      "Before",
      "Not compared",
      "After",
    ]);
    // Two stretches that meet have no days between.
    const week = across("2026-11-24T21:59:59+00:00");
    expect(side(week, at(24))).toBe("Before");
  });

  it("leaves out Before when the onset is too near the plot's left edge", () => {
    // The onset an hour into the 72: 5px into the plot, too little for
    // "Before", while "After" has the rest.
    const base = explanation().result;
    renderChart({
      ...base,
      change: {
        ...base.change,
        onset: { ...base.change.onset, t: "2026-11-23T01:00:00+00:00" },
      },
    });
    measure();
    expect(screen.queryByTestId("why-fork-before")).toBeNull();
    const after = screen.getByTestId("why-fork-after");
    expect(px(after, "left")).toBeCloseTo(40 + (1 / 72) * 360 + 6);
  });

  it("has no Before, After or end labels when nothing moved", () => {
    renderChart(noise());
    measure();
    expect(screen.queryByTestId("why-fork-before")).toBeNull();
    expect(screen.queryByTestId("why-fork-after")).toBeNull();
    expect(screen.queryByTestId("why-fork-end-label")).toBeNull();
  });

  it("names the project's level before beside the group without, outside its range only, and claims no movement under the flag's bar", async () => {
    // The group without at 85 against the project's 92 before: 7 points.
    // Inside a ±8 range that is no difference; outside a ±2 one it is.
    const without = (ci) => forkChartModel(withoutAt(85, ci)).forkLines[1];
    expect(without(8).baseline).toBeNull();
    expect(without(2).baseline).toBe(92);
    // 2 points off, outside a ±1.5 range: named, but too small to flag.
    renderChart(withoutAt(90, 1.5));
    measure();
    const label = screen
      .getAllByTestId("why-fork-end-label")
      .find((element) => element.dataset.role === "without");
    expect(within(label).getByTestId("why-fork-end-value")).toHaveTextContent(
      /^90%$/,
    );
    fireEvent.mouseOver(within(label).getByTestId("why-fork-end-name"));
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "Earlier versions 90% ± 1.5 points · Compared days' average · Project before: 92%",
    );
    expect(tip).not.toHaveTextContent(/→|moved/);
  });

  it("flags the group without when it moved too, naming the open leads", async () => {
    // The group without fell 12 of the 31 points, far past its ±1.4 range:
    // something both groups share moved. The run left the tool open.
    const base = withoutAt(80, 1.4);
    const result = {
      ...base,
      sources: [
        ...base.sources.filter((row) => row.source !== "tool"),
        {
          source: "tool",
          origin: "from tool spans",
          event_id: "tool:refund_lookup:latency",
          state: "not_tested",
          word: "refund_lookup slower, Nov 25, not checked",
        },
      ],
      waterfall: [
        { kind: "anchor", label: "Before", value: 92 },
        { kind: "step", label: "Prompt v2.4", d: -19, event_id: PROMPT_EVENT },
        {
          kind: "rest",
          label: "Not explained",
          d: -12,
          leads: { state: "not_tested", sources: ["tool"] },
        },
        { kind: "anchor", label: "After", value: 61 },
      ],
    };
    expect(forkChartModel(result).forkLines[1].drift.glyph).toBe("↓");
    // A change that landed days before the onset had sessions before it
    // too, so the level before is not the group's own: nothing is flagged.
    const early = {
      ...result,
      events: result.events.map((event) =>
        event.id === PROMPT_EVENT
          ? { ...event, at: "2026-11-22T22:10:00+00:00" }
          : event,
      ),
    };
    expect(forkChartModel(early).forkLines[1].drift).toBeUndefined();
    // Inside its own range, or the other way, it is not flagged.
    expect(
      forkChartModel(withoutAt(80, 13)).forkLines[1].drift,
    ).toBeUndefined();
    expect(forkChartModel(withoutAt(97)).forkLines[1].drift).toBeUndefined();
    renderChart(result);
    measure();
    const label = screen
      .getAllByTestId("why-fork-end-label")
      .find((element) => element.dataset.role === "without");
    expect(within(label).getByTestId("why-fork-end-value")).toHaveTextContent(
      /^80% ↓$/,
    );
    fireEvent.mouseOver(within(label).getByTestId("why-fork-end-name"));
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "Earlier versions also fell, 92% → 80%: something both groups share moved, which is the part not explained. Possible: refund_lookup slower, Nov 25.",
    );
  });

  it("keeps the group without's tooltip short for a duration", async () => {
    // A latency, so every number has its unit; the run also left three
    // lanes open, which the tooltip does not list while the group without
    // held (30 ms of a 300 ms rise is too small to flag).
    const base = explanation().result;
    const result = {
      ...base,
      series: {
        unit: "ms",
        points: base.series.points.map((point, i) => ({
          ...point,
          value: [1200, 1210, 1480, 1500][i],
        })),
      },
      change: {
        ...base.change,
        onset: { ...base.change.onset, direction: "up", delta: 300 },
        segments: [
          { ...base.change.segments[0], mean: 1200 },
          { ...base.change.segments[1], mean: 1500 },
        ],
      },
      comparisons: {
        ...base.comparisons,
        [PROMPT_EVENT]: {
          ...base.comparisons[PROMPT_EVENT],
          with: { value: 1540, n: 1200, items: 1200, ci: 25 },
          without: { value: 1230, n: 310, items: 310, ci: 20 },
        },
      },
      waterfall: [
        { kind: "anchor", label: "Before", value: 1200 },
        { kind: "step", label: "Prompt v2.4", d: 240, event_id: PROMPT_EVENT },
        {
          kind: "rest",
          label: "Not explained",
          d: 60,
          leads: { state: "not_tested", sources: ["kb", "tool", "gateway"] },
        },
        { kind: "anchor", label: "After", value: 1500 },
      ],
    };
    renderChart(result);
    measure();
    const label = screen
      .getAllByTestId("why-fork-end-label")
      .find((element) => element.dataset.role === "without");
    fireEvent.mouseOver(within(label).getByTestId("why-fork-end-name"));
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "Earlier versions 1,230 ± 20 ms · Compared days' average · Project before: 1,200 ms",
    );
    expect(wordsIn(tip)).toBeLessThanOrEqual(12);
  });

  it("lets the keyboard pick each point and says what it reads, with no pointer", () => {
    renderChart(explanation().result);
    measure();
    const slider = screen.getByRole("slider", { name: "Point on the chart" });
    expect(slider).toHaveAttribute("tabindex", "0");
    expect(slider).not.toHaveAttribute("aria-hidden");
    act(() => slider.focus());
    expect(slider).toHaveFocus();
    expect(screen.queryByTestId("why-fork-readout")).toBeNull();
    fireEvent.keyDown(slider, { key: "End" });
    expect(screen.getByTestId("why-fork-readout")).toHaveTextContent(
      "Nov 26, 00:00 UTC · After",
    );
    expect(slider).toHaveAttribute("aria-valuenow", "3");
    expect(slider).toHaveAttribute(
      "aria-valuetext",
      "Nov 26, 00:00 UTC, After, Overall 61%",
    );
    fireEvent.keyDown(slider, { key: "ArrowLeft" });
    expect(slider).toHaveAttribute(
      "aria-valuetext",
      "Nov 25, 00:00 UTC, After, Overall 64%",
    );
    fireEvent.keyDown(slider, { key: "Home" });
    expect(slider).toHaveAttribute(
      "aria-valuetext",
      "Nov 23, 00:00 UTC, Before, Overall 92%",
    );
    // Past the first point it stays there.
    fireEvent.keyDown(slider, { key: "ArrowLeft" });
    expect(slider).toHaveAttribute("aria-valuenow", "0");
    fireEvent.keyDown(slider, { key: "ArrowRight" });
    expect(slider).toHaveAttribute("aria-valuenow", "1");
    fireEvent.keyDown(slider, { key: "Escape" });
    expect(screen.queryByTestId("why-fork-readout")).toBeNull();
  });

  it.each([
    [180, false],
    [260, false],
    [400, true],
  ])(
    "keeps the readout inside a %ipx chart, opening right of the line: %s",
    (svgWidth, opensRight) => {
      // A 140px plot from 40px; the point just past its middle is Nov 25,
      // two thirds in.
      renderChart(explanation().result);
      measure({ ...GLOBALS, gridWidth: 140, svgWidth });
      fireEvent.mouseMove(screen.getByTestId("why-fork-hover"), {
        clientX: 75,
      });
      const readout = screen.getByTestId("why-fork-readout");
      const left = px(readout, "left");
      expect(left).toBeGreaterThanOrEqual(0);
      expect(left + px(readout, "width")).toBeLessThanOrEqual(svgWidth);
      // Right of the line only where the whole card fits there.
      const line = 40 + (2 / 3) * 140;
      expect(left > line).toBe(opensRight);
    },
  );

  it("shows a readout for the point under the pointer, then hides it", () => {
    renderChart(explanation().result);
    measure();
    const hover = screen.getByTestId("why-fork-hover");
    expect(screen.queryByTestId("why-fork-readout")).toBeNull();
    // The plot's right end: the last point.
    fireEvent.mouseMove(hover, { clientX: 360 });
    const readout = screen.getByTestId("why-fork-readout");
    expect(readout).toHaveTextContent("Nov 26, 00:00 UTC · After");
    const rows = within(readout).getAllByTestId("why-fork-readout-row");
    // The levels are averages over the compared days, not this point's.
    expect(rows.map((row) => row.dataset.row)).toEqual(["overall"]);
    expect(rows[0]).toHaveTextContent("Overall61%");
    // The plot's left end: before the change, the overall value only.
    fireEvent.mouseMove(hover, { clientX: 0 });
    expect(screen.getByTestId("why-fork-readout")).toHaveTextContent(
      "Nov 23, 00:00 UTC · Before",
    );
    expect(screen.getAllByTestId("why-fork-readout-row")).toHaveLength(1);
    fireEvent.mouseLeave(hover);
    expect(screen.queryByTestId("why-fork-readout")).toBeNull();
  });

  it("reads the normal range on a quiet chart, with no side tag", () => {
    renderChart(noise());
    measure();
    fireEvent.mouseMove(screen.getByTestId("why-fork-hover"), {
      clientX: 360,
    });
    const readout = screen.getByTestId("why-fork-readout");
    expect(readout).toHaveTextContent("Nov 26, 00:00 UTC");
    expect(readout).not.toHaveTextContent(/Before|After/);
    expect(
      within(readout)
        .getAllByTestId("why-fork-readout-row")
        .map((row) => row.dataset.row),
    ).toEqual(["overall", "normal"]);
  });

  it("names the range on the chart when it holds at one weekday and hour only", () => {
    const { unmount } = renderChart(noise());
    // The last point, Nov 26 00:00 UTC, is a Thursday.
    expect(screen.getByTestId("why-band-legend")).toHaveTextContent(
      /^Thursdays at 00:00 UTC · 4-week range$/,
    );
    unmount();
    const base = noise();
    renderChart({
      ...base,
      change: {
        ...base.change,
        normal_band: { lo: 80, hi: 95, method: "before_change" },
      },
    });
    expect(screen.getByTestId("why-band-legend")).toHaveTextContent(
      /^Normal range$/,
    );
  });

  it("writes span text in the labels as text, and keeps it out of the readout", () => {
    const hostile = "<img src=x onerror=alert(1)>";
    const base = explanation().result;
    const { container } = renderChart({
      ...base,
      events: base.events.map((event) =>
        event.id === PROMPT_EVENT ? { ...event, label: hostile } : event,
      ),
    });
    measure();
    const label = screen
      .getAllByTestId("why-fork-end-label")
      .find((element) => element.dataset.role === "with");
    expect(within(label).getByText(hostile)).toBeInTheDocument();
    fireEvent.mouseMove(screen.getByTestId("why-fork-hover"), {
      clientX: 360,
    });
    expect(
      within(screen.getByTestId("why-fork-readout")).queryByText(hostile),
    ).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    for (const { name } of state.apex.at(-1).series) {
      expect(name).not.toMatch(/[<>]/);
    }
  });

  it("keeps its words short", () => {
    renderChart(withoutAt(85, 2));
    measure();
    for (const label of screen.getAllByTestId("why-fork-end-label")) {
      expect(wordsIn(label)).toBeLessThanOrEqual(5);
    }
    expect(wordsIn(screen.getByTestId("why-fork-before"))).toBe(1);
    expect(wordsIn(screen.getByTestId("why-fork-after"))).toBe(1);
    fireEvent.mouseMove(screen.getByTestId("why-fork-hover"), {
      clientX: 360,
    });
    const readout = screen.getByTestId("why-fork-readout");
    for (const row of within(readout).getAllByTestId("why-fork-readout-row")) {
      expect(wordsIn(row)).toBeLessThanOrEqual(6);
    }
    // The title, then rows of a name and a value.
    expect(wordsIn(readout)).toBeLessThanOrEqual(24);
  });

  it("draws each day flat across it, stepping on the midnight its after days start", () => {
    const HOUR = 3600 * 1000;
    const DAY = 24 * HOUR;
    const model = forkChartModel(explanation().result, { bucket: "day" });
    // One point a day for the readout, at the day's middle.
    expect(model.offset).toBe(DAY / 2);
    expect(model.points.map((p) => p.x)).toEqual(
      [23, 24, 25, 26].map((day) => at(day) + DAY / 2),
    );
    // The line holds each day's value from its start to its end.
    expect(model.path).toEqual(
      [
        [23, 92],
        [24, 91],
        [25, 64],
        [26, 61],
      ].flatMap(([day, y]) => [
        { x: at(day), y },
        { x: at(day) + DAY, y },
      ]),
    );
    expect(model.from).toBe(at(23));
    expect(model.to).toBe(at(26) + DAY);
    // The change found at Nov 24, 22:00, its after side from then: the after
    // days start on Nov 25, as Compare names them. The line falls there,
    // from Nov 24's level to Nov 25's, and the levels start there.
    expect(model.onset).toBe(at(25));
    expect(model.path.slice(3, 5)).toEqual([
      { x: at(25), y: 91 },
      { x: at(25), y: 64 },
    ]);
    expect(model.forkLines.map((line) => [line.from, line.to])).toEqual([
      [at(25), at(26) + DAY],
      [at(25), at(26) + DAY],
    ]);
    // Any time in a day reads that day, named by the day alone: a daily
    // point holds no time of day.
    const early = readoutAt(model, at(25) + 2 * HOUR, "%");
    expect(early.when).toBe("Nov 25");
    expect(early.side).toBe("After");
    const late = readoutAt(model, at(24) + 20 * HOUR, "%");
    expect(late.when).toBe("Nov 24");
    expect(late.side).toBe("Before");
    // Hourly points stay where they are, and so does the onset.
    const hourly = forkChartModel(explanation().result);
    expect(hourly.offset).toBe(0);
    expect(hourly.path).toBe(hourly.points);
    expect(hourly.onset).toBe(ONSET);
  });

  it("draws a release late in a day on the next midnight, with the onset, and names that day", () => {
    const DAY = 24 * 3600 * 1000;
    // Released a minute before midnight; the change was found at that
    // midnight, the first day at the new level.
    const base = explanation().result;
    const result = {
      ...base,
      change: {
        ...base.change,
        onset: { ...base.change.onset, t: "2026-11-25T00:00:00+00:00" },
      },
    };
    const release = { id: "r1", name: "Prompt v2.4", t: at(25) - 60 * 1000 };
    render(
      <ThemeProvider theme={themeFor("light")}>
        <ForkChart result={result} worse bucket="day" releases={[release]} />
      </ThemeProvider>,
    );
    const { options, series } = state.apex.at(-1);
    const lines = options.annotations.xaxis.filter((line) => !line.x2);
    // The onset's line and the release's share the midnight, and the
    // release is named by the day it holds from, as Compare names the
    // first day after.
    expect(lines.map((line) => line.x)).toEqual([at(25), at(25)]);
    expect(lines[1].label.text).toBe("Prompt v2.4 · from Nov 25");
    expect(
      screen.getByRole("img", { name: /Releases: Prompt v2\.4 from Nov 25$/ }),
    ).toBeInTheDocument();
    // The line steps on that midnight: Nov 24's level up to it, Nov 25's
    // from it.
    const overall = series.find((line) => line.name === "Overall");
    expect(overall.data.slice(2, 6)).toEqual([
      { x: at(24), y: 91 },
      { x: at(25), y: 91 },
      { x: at(25), y: 64 },
      { x: at(25) + DAY, y: 64 },
    ]);
    // The stock tooltip names the day a drawn point belongs to.
    const day = (index) =>
      options.tooltip.x.formatter(at(25), { dataPointIndex: index });
    expect(day(3)).toBe("Nov 24, 00:00 UTC");
    expect(day(4)).toBe("Nov 25, 00:00 UTC");
  });

  it("colours a daily line from the first day at the new level, its step included", () => {
    // No comparison: the measured line itself takes the change's colour.
    const result = explanation({ result: { comparisons: {} } }).result;
    render(
      <ThemeProvider theme={themeFor("light")}>
        <ForkChart result={result} worse bucket="day" />
      </ThemeProvider>,
    );
    const [overall, moved] = state.apex.at(-1).series;
    const values = (line) => line.data.map((point) => point.y);
    // Grey to the midnight before Nov 25, then coloured from the fall on.
    expect(overall.name).toBe("Overall");
    expect(values(overall)).toEqual([92, 92, 91, 91, null, null, null, null]);
    expect(moved.name).toBe("After change");
    expect(values(moved)).toEqual([null, null, null, 91, 64, 64, 61, 61]);
  });

  it("draws the change from where the run's after days start, not from the onset's own day", () => {
    const DAY = 24 * 3600 * 1000;
    // Found early on Nov 25; the run put Nov 25 with the days before, and
    // its after side, the days Compare names, starts on Nov 26.
    const base = explanation().result;
    const [beforeSide, afterSide] = base.change.segments;
    const result = {
      ...base,
      change: {
        ...base.change,
        onset: { ...base.change.onset, t: "2026-11-25T06:00:00+00:00" },
        segments: [
          beforeSide,
          { ...afterSide, start: "2026-11-26T00:00:00+00:00" },
        ],
      },
    };
    const model = forkChartModel(result, { bucket: "day" });
    expect(model.onset).toBe(at(26));
    expect(model.forkLines.map((line) => line.from)).toEqual([at(26), at(26)]);
    // With no after side's start, the midnight nearest the onset: Nov 25,
    // the day mostly at the new level.
    const unsaid = forkChartModel(
      {
        ...result,
        change: {
          ...result.change,
          segments: [beforeSide, { mean: afterSide.mean }],
        },
      },
      { bucket: "day" },
    );
    expect(unsaid.onset).toBe(at(25));
    expect(unsaid.to).toBe(at(26) + DAY);
  });

  it("breaks a daily line over a day the run left out, and draws the compared release where the after days start", () => {
    const DAY = 24 * 3600 * 1000;
    // A comparison around a release early on Nov 25: the run leaves that
    // day out, and its after side starts on Nov 26.
    const base = explanation().result;
    const found = "2026-11-25T06:00:00+00:00";
    const result = {
      ...base,
      series: {
        unit: "%",
        points: base.series.points.filter(
          (point) => !point.t.startsWith("2026-11-25"),
        ),
      },
      change: {
        ...base.change,
        onset: { ...base.change.onset, t: found },
        segments: [
          base.change.segments[0],
          { ...base.change.segments[1], start: "2026-11-26T00:00:00+00:00" },
        ],
      },
    };
    const release = { id: "r1", name: "v1.4.2", t: Date.parse(found) };
    render(
      <ThemeProvider theme={themeFor("light")}>
        <ForkChart result={result} worse bucket="day" releases={[release]} />
      </ThemeProvider>,
    );
    const { options, series } = state.apex.at(-1);
    // Nov 25 is a gap, two points with no value, so the line does not fall
    // across it, left of the onset.
    const overall = series.find((line) => line.name === "Overall");
    expect(overall.data).toEqual([
      { x: at(23), y: 92 },
      { x: at(24), y: 92 },
      { x: at(24), y: 91 },
      { x: at(25), y: 91 },
      { x: at(25), y: null },
      { x: at(26), y: null },
      { x: at(26), y: 61 },
      { x: at(26) + DAY, y: 61 },
    ]);
    // The onset and the release share Nov 26's midnight, and the release
    // names it, as Compare's After days do.
    const lines = options.annotations.xaxis.filter((line) => !line.x2);
    expect(lines.map((line) => line.x)).toEqual([at(26), at(26)]);
    expect(lines[1].label.text).toBe("v1.4.2 · from Nov 26");
    // The stock tooltip still names each drawn day by its start.
    const day = (index) =>
      options.tooltip.x.formatter(at(26), { dataPointIndex: index });
    expect(day(6)).toBe("Nov 26, 00:00 UTC");
    expect(day(3)).toBe("Nov 24, 00:00 UTC");
  });

  it("keeps other releases at their own times on a daily chart, and draws none past its last day", () => {
    const HOUR = 3600 * 1000;
    // Days before the onset, early on the last day, and at the last day's
    // end, the next day's midnight.
    const before = { id: "r1", name: "v1.3.0", t: at(23) + 6 * HOUR };
    const lastDay = { id: "r2", name: "v1.5.0", t: at(26) + 6 * HOUR };
    const after = { id: "r3", name: "v1.6.0", t: at(27) };
    render(
      <ThemeProvider theme={themeFor("light")}>
        <ForkChart
          result={explanation().result}
          worse
          bucket="day"
          releases={[before, lastDay, after]}
        />
      </ThemeProvider>,
    );
    const { options } = state.apex.at(-1);
    // The release lines: labelled, and not the rollout's band.
    const shown = options.annotations.xaxis.filter(
      (line) => !line.x2 && line.label?.text,
    );
    expect(shown.map((line) => [line.x, line.label.text])).toEqual([
      [before.t, "v1.3.0 · Nov 23"],
      [lastDay.t, "v1.5.0 · Nov 26"],
    ]);
    expect(
      screen.getByRole("img", {
        name: /Releases: v1\.3\.0 on Nov 23, v1\.5\.0 on Nov 26$/,
      }),
    ).toBeInTheDocument();
  });

  it("puts the dot of a release drawn on the onset under its line", () => {
    const HOUR = 3600 * 1000;
    const base = explanation().result;
    // A release `hours` before the after days start (Nov 25), its own change
    // in the snapshot, not the cause.
    const draw = (hours) => {
      const t = at(25) - hours * HOUR;
      const releaseEvent = {
        id: `agent:release-42:7c1d2e3f:${hours}`,
        kind: "agent",
        at: new Date(t).toISOString(),
        label: "release-42",
        ramp: null,
        origin: "from release markers",
        ref: "7c1d2e3f-0000-4000-8000-000000000042",
        diff: null,
      };
      const view = render(
        <ThemeProvider theme={themeFor("light")}>
          <ForkChart
            result={{ ...base, events: [...base.events, releaseEvent] }}
            worse
            bucket="day"
            releases={[{ id: "m42", name: "release-42", t }]}
          />
        </ThemeProvider>,
      );
      measure();
      const { xaxis } = state.apex.at(-1).options.annotations;
      const line = xaxis.find((one) =>
        one.label?.text?.startsWith("release-42"),
      );
      return { view, t, line };
    };
    const dots = () =>
      screen
        .getAllByTestId("why-change-marker")
        .map((dot) => dot.getAttribute("aria-label"));
    // Three hours before: drawn on Nov 25's midnight with the onset, its dot
    // joins the cause's there; the cause's keeps its own time.
    const near = draw(3);
    expect(near.line.x).toBe(at(25));
    expect(dots()).toEqual([
      expect.stringMatching(/^Prompt v2\.4 \+ release-42, Nov 24, 22:10 UTC/),
    ]);
    near.view.unmount();
    // Fourteen hours before: its line and its dot stay at its own time.
    const far = draw(14);
    expect(far.line.x).toBe(far.t);
    expect(dots()).toEqual([
      expect.stringMatching(/^release-42, Nov 24, 10:00 UTC/),
      expect.stringMatching(/^Prompt v2\.4, Nov 24, 22:10 UTC/),
    ]);
  });

  it("holds a quiet chart's range at zero and ends the last day's label at its dot", () => {
    const base = noise();
    const result = {
      ...base,
      series: { ...base.series, unit: "USD" },
      change: {
        ...base.change,
        normal_band: { lo: -20.34, hi: 22.69, method: "before_change" },
      },
    };
    const model = forkChartModel(result, { bucket: "day" });
    expect(model.band).toMatchObject({ lo: 0, hi: 22.69 });
    const normal = model.series.find((line) => line.role === "normal");
    expect(normal.data[0].y).toEqual([0, 22.69]);
    render(
      <ThemeProvider theme={themeFor("light")}>
        <ForkChart result={result} bucket="day" />
      </ThemeProvider>,
    );
    // The dot is at the plot's right edge, so its label ends there.
    const [dot] = state.apex.at(-1).options.annotations.points;
    expect(dot.label.textAnchor).toBe("end");
  });

  it("puts a quiet daily chart's last-day dot where the line ends", () => {
    const DAY = 24 * 3600 * 1000;
    const model = forkChartModel(noise(), { bucket: "day" });
    expect(model.lastPoint).toEqual({ x: at(26) + DAY, y: 61 });
    render(
      <ThemeProvider theme={themeFor("light")}>
        <ForkChart result={noise()} bucket="day" />
      </ThemeProvider>,
    );
    const [dot] = state.apex.at(-1).options.annotations.points;
    expect(dot.x).toBe(at(26) + DAY);
    expect(dot.label.text).toBe("61%");
    // Its time is the last day's own.
    expect(
      screen.getByRole("img", { name: /Nov 26, 00:00 UTC: 61%$/ }),
    ).toBeInTheDocument();
  });

  // One session reads 0% or 100%: such a day is a ring of its own, and the
  // line and the last day's dot are those of the days with enough.
  it("marks a rate's day of a few sessions instead of drawing it as a level", () => {
    const DAY = 24 * 3600 * 1000;
    const base = noise();
    const levels = [
      ["21", 60, 40],
      ["22", 0, 2],
      ["23", 64, 40],
      ["24", 62, 5],
      ["25", 100, 1],
    ];
    const result = {
      ...base,
      series: {
        unit: "%",
        points: levels.map(([d, value, n]) => ({
          t: `2026-11-${d}T00:00:00+00:00`,
          value,
          n,
        })),
      },
    };
    const metric = { type: "topic_measure", unit: "sessions" };
    const model = forkChartModel(result, { bucket: "day", metric });
    const line = model.path.filter((p, i) => i % 2 === 0);
    expect(line.map((p) => p.y)).toEqual([60, null, 64, 62, null]);
    expect(model.to).toBe(at(26));
    expect(model.lastPoint).toEqual({ x: at(25), y: 62 });
    expect(readoutAt(model, at(25) + DAY / 2, "%").rows.slice(0, 2)).toEqual([
      { key: "overall", label: "Overall", text: "100%" },
      { key: "thin", label: "Too few to read", text: "1 session" },
    ]);
    render(
      <ThemeProvider theme={themeFor("light")}>
        <ForkChart result={result} bucket="day" metric={metric} />
      </ThemeProvider>,
    );
    const { points } = state.apex.at(-1).options.annotations;
    expect(points.map((p) => [p.x, p.y])).toEqual([
      [at(22) + DAY / 2, 0],
      [at(25) + DAY / 2, 100],
      [at(25), 62],
    ]);
    // The axis still holds the rings.
    expect(state.apex.at(-1).options.yaxis).toMatchObject({ min: 0, max: 100 });
    expect(screen.getByTestId("why-thin-legend")).toHaveTextContent(
      "Days of fewer than 5 sessions: too few to read",
    );
    // An hourly rate, and any count or cost, keeps every point.
    expect(forkChartModel(result, { bucket: "hour" }).thinDays).toEqual([]);
    const usd = { ...result, series: { ...result.series, unit: "USD" } };
    expect(forkChartModel(usd, { bucket: "day" }).thinDays).toEqual([]);
  });

  // Three sessions a day, 87% of them before and 13% after: the change is
  // read from all of a side's sessions, so no day of it is called unread.
  it("says that days of a few sessions were read together when the change was", () => {
    const base = explanation().result;
    const days = ["21", "22", "23", "24", "25", "26"];
    const drop = (pooled) => ({
      ...base,
      comparisons: {},
      series: {
        unit: "%",
        points: days.map((d, i) => ({
          t: `2026-11-${d}T00:00:00+00:00`,
          value: i < 3 ? 100 : 0,
          n: 3,
        })),
      },
      change: {
        ...base.change,
        onset: {
          t: "2026-11-24T00:00:00+00:00",
          direction: "down",
          delta: -74,
          p: 1e-6,
        },
        ...(pooled && { pooled }),
      },
    });
    const metric = { type: "topic_measure", unit: "sessions" };
    const legend = (pooled) => {
      const { unmount } = render(
        <ThemeProvider theme={themeFor("light")}>
          <ForkChart result={drop(pooled)} bucket="day" metric={metric} />
        </ThemeProvider>,
      );
      const text = screen.getByTestId("why-thin-legend").textContent;
      unmount();
      return text;
    };
    expect(legend(true)).toBe(
      "Days of fewer than 5 sessions: read together, not one by one",
    );
    // Snapshots from before runs said so keep the words they had.
    expect(legend(false)).toBe(
      "Days of fewer than 5 sessions: too few to read",
    );
    const model = forkChartModel(drop(true), { bucket: "day", metric });
    expect(readoutAt(model, at(25), "%").rows).toContainEqual({
      key: "thin",
      label: "Read with the other days",
      text: "3 sessions",
    });
  });

  it("draws no range that nearly any value sits in, and says why", () => {
    const base = noise();
    const wide = withRangeThatSays({
      result: {
        ...base,
        odds: { bucket: "1 in 10", lo: 3.6, hi: 100, inside: true },
        verdict: {
          kind: "noise",
          headline: "Not a real change",
          sentence: "It is inside its normal range, 3.6% to 100%.",
        },
        change: {
          ...base.change,
          normal_band: { lo: 3.6, hi: 109.7, method: "before_change" },
        },
      },
    }).result;
    expect(forkChartModel(wide, { bucket: "day" }).band).toBeNull();
    render(
      <ThemeProvider theme={themeFor("light")}>
        <ForkChart result={wide} bucket="day" />
      </ThemeProvider>,
    );
    expect(screen.queryByTestId("why-band-legend")).toBeNull();
    expect(screen.getByTestId("why-no-range")).toHaveTextContent(
      "No normal range: it swings too widely from day to day",
    );
    expect(headlineOf(wide).text).toBe("No lasting change");
    expect(oddsTiles(wide)).toEqual([]);
    expect(wide.verdict.sentence).not.toMatch(/3\.6/);
    // A range that says something, and any other unit's, stays.
    const kept = { result: noise() };
    expect(withRangeThatSays(kept)).toBe(kept);
    const cost = {
      result: { ...wide, series: { ...base.series, unit: "USD" } },
    };
    expect(withRangeThatSays(cost)).toBe(cost);
  });

  it("writes the axis's days as the page does", () => {
    renderChart(explanation().result);
    const { xaxis } = state.apex.at(-1).options;
    expect(xaxis.labels.datetimeFormatter).toEqual({
      year: "MMM d",
      month: "MMM d",
      day: "MMM d",
      hour: "HH:mm",
    });
  });

  it("puts a release beside the onset right of its line, and moves After to the far end for it", () => {
    const near = { id: "r1", name: "v1.4.2", t: ONSET - 60 * 1000 };
    const far = { id: "r2", name: "v1.4.1", t: at(23) + 6 * 3600 * 1000 };
    const draw = (releases) =>
      render(
        <ThemeProvider theme={themeFor("light")}>
          <ForkChart
            result={explanation().result}
            worse
            bucket="hour"
            releases={releases}
          />
        </ThemeProvider>,
      );
    const annotations = () => state.apex.at(-1).options.annotations.xaxis;
    const label = (text) =>
      annotations().find((a) => a.label?.text?.startsWith(text)).label;
    const { unmount } = draw([near, far]);
    measure();
    expect(label("v1.4.2")).toMatchObject({ textAnchor: "start", offsetX: 6 });
    expect(label("v1.4.1").textAnchor).toBeUndefined();
    // "After" stays, at the after side's far end, clear of the release.
    const moved = screen.getByTestId("why-fork-after");
    expect(moved).toHaveAttribute("data-place", "end");
    expect(px(moved, "left")).toBeCloseTo(40 + 360 - 4);
    expect(screen.getByTestId("why-fork-before")).toBeInTheDocument();
    unmount();
    // One a little before the onset is labelled left of its line: right of
    // it the onset's own line would run through the name. After stays.
    const DAY_BEFORE = 12 * 3600 * 1000;
    const { unmount: gone } = draw([{ ...near, t: ONSET - DAY_BEFORE }]);
    measure();
    expect(label("v1.4.2")).toMatchObject({ textAnchor: "end", offsetX: -6 });
    expect(label("v1.4.2").style.background).toBe(
      themeFor("light").palette.background.paper,
    );
    expect(screen.getByTestId("why-fork-after")).toHaveAttribute(
      "data-place",
      "onset",
    );
    gone();
    // A release away from the onset leaves After beside the onset.
    draw([far]);
    measure();
    expect(screen.getByTestId("why-fork-after")).toHaveAttribute(
      "data-place",
      "onset",
    );
    // The rollout's label starts right of the band's edge, off the axis.
    const rollout = annotations().find((a) => a.x2);
    expect(rollout.label).toMatchObject({
      textAnchor: "start",
      offsetX: 6,
      offsetY: -4,
    });
  });
});

describe("Each version's days", () => {
  const HOUR = 3600 * 1000;
  const DAY = 24 * HOUR;
  // One group's point on a day of November.
  const day = (d, value, n) => ({
    t: `2026-11-${d}T00:00:00+00:00`,
    value,
    n,
    items: n,
  });
  // Each group's own days after the onset: the change at 60% then 56%, the
  // other versions at 92% then 90%. Their averages stay 55% and 91%.
  const DAYS = {
    with: [day(25, 60, 100), day(26, 56, 110)],
    without: [day(25, 92, 20), day(26, 90, 22)],
  };

  // The fixture with `days` on either side of the lead's comparison, and
  // with `label` as the change's own label when given.
  const withDays = (days = DAYS, label = null) => {
    const base = explanation().result;
    const cmp = base.comparisons[PROMPT_EVENT];
    const side = (group, daily) => (daily ? { ...group, daily } : group);
    return {
      ...base,
      events: base.events.map((event) =>
        label && event.id === PROMPT_EVENT ? { ...event, label } : event,
      ),
      comparisons: {
        ...base.comparisons,
        [PROMPT_EVENT]: {
          ...cmp,
          with: side(cmp.with, days.with),
          without: side(cmp.without, days.without),
        },
      },
    };
  };

  const byRole = (model) =>
    Object.fromEntries(model.series.map((line) => [line.role, line]));
  const ys = (line) => line.data.map((point) => point.y);
  const renderDaily = (result) =>
    render(
      <ThemeProvider theme={themeFor("light")}>
        <ForkChart result={result} worse bucket="day" />
      </ThemeProvider>,
    );

  it("reads a group's days oldest first, each at its UTC day's start, leaving out points it cannot draw", () => {
    expect(
      cohortDays({
        daily: [
          { t: "2026-11-26T00:00:00+00:00", value: 56, n: 110 },
          { t: "not a time", value: 50, n: 90 },
          { t: "2026-11-25T00:00:00+00:00", value: null, n: 80 },
          { t: "2026-11-24T06:00:00+00:00", value: 60, n: 100 },
        ],
      }),
    ).toEqual([
      { x: at(24), y: 60 },
      { x: at(26), y: 56 },
    ]);
    // A side saved before the days were kept has none.
    expect(cohortDays({ value: 55, n: 1200 })).toEqual([]);
    expect(cohortDays(null)).toEqual([]);
  });

  it("draws each version's days on a daily chart, branching off the overall line's last day before the change", () => {
    const model = forkChartModel(withDays(), { bucket: "day" });
    const lines = byRole(model);
    // One grid: each line has a vertex at each of the overall line's.
    expect(model.path).toHaveLength(8);
    for (const role of ["overall", "with", "without"]) {
      expect(lines[role].data.map((point) => point.x)).toEqual(
        model.path.map((point) => point.x),
      );
    }
    // The overall line gives way after the change; both versions start on
    // its last day before it, Nov 24 at 91%.
    expect(ys(lines.overall)).toEqual([92, 92, 91, 91, null, null, null, null]);
    expect(ys(lines.with)).toEqual([null, null, null, 91, 60, 60, 56, 56]);
    expect(ys(lines.without)).toEqual([null, null, null, 91, 92, 92, 90, 90]);
    // Each band follows its line's days at the comparison's half-width.
    const after = [at(25), at(25) + DAY, at(26), at(26) + DAY];
    expect(lines.withRange.data.map((point) => point.x)).toEqual(after);
    expect(lines.withoutRange.data.map((point) => point.x)).toEqual(after);
    const [lo, hi] = lines.withRange.data[0].y;
    expect(lo).toBeCloseTo(58.1);
    expect(hi).toBeCloseTo(61.9);
    const [lastLo, lastHi] = lines.withoutRange.data[3].y;
    expect(lastLo).toBeCloseTo(88.6);
    expect(lastHi).toBeCloseTo(91.4);
    // The labels keep the compared days' averages and sit at the lines'
    // last days.
    expect(
      model.forkLines.map((line) => [
        line.role,
        line.name,
        line.value,
        line.at,
        line.from,
        line.to,
      ]),
    ).toEqual([
      ["with", "Prompt v2.4", 55, 56, at(25), at(26) + DAY],
      ["without", "Earlier versions", 91, 90, at(25), at(26) + DAY],
    ]);
    expect(model.series.map((line) => line.name)).toEqual([
      "This change range",
      "Earlier versions range",
      "Overall",
      "This change",
      "Earlier versions",
    ]);
    expect(
      model.cohorts.map((cohort) => [
        cohort.role,
        cohort.name,
        [...cohort.byDay],
      ]),
    ).toEqual([
      [
        // Named as its end label names it, not "This change".
        "with",
        "Prompt v2.4",
        [
          [at(25), 60],
          [at(26), 56],
        ],
      ],
      [
        "without",
        "Earlier versions",
        [
          [at(25), 92],
          [at(26), 90],
        ],
      ],
    ]);
  });

  it("reads each version's value on the hovered day after the change", () => {
    const model = forkChartModel(withDays(), { bucket: "day" });
    const labels = (t) =>
      readoutAt(model, t, "%").rows.map((row) => [row.label, row.text]);
    expect(labels(at(25) + 2 * HOUR)).toEqual([
      ["Overall", "64%"],
      ["Prompt v2.4", "60%"],
      ["Earlier versions", "92%"],
      // The day's traces with the change: 100 of 120.
      ["Share on the new setting", "83%"],
    ]);
    // 110 of 132 the next day.
    expect(labels(at(26) + 2 * HOUR).at(-1)).toEqual([
      "Share on the new setting",
      "83%",
    ]);
    // Before the change there is the overall line only.
    expect(labels(at(24) + 20 * HOUR)).toEqual([["Overall", "91%"]]);
  });

  it("reads no day's share when a group has no traces counted that day", () => {
    const model = forkChartModel(
      withDays({
        with: [day(25, 60, 100), day(26, 56, 110)],
        without: [day(26, 90, 22)],
      }),
      { bucket: "day" },
    );
    const keys = (t) => readoutAt(model, t, "%").rows.map((row) => row.key);
    expect(keys(at(25) + 2 * HOUR)).not.toContain("share");
    expect(keys(at(26) + 2 * HOUR)).toContain("share");
  });

  it("draws an hourly chart's versions as day-long steps from the change's hour", () => {
    const model = forkChartModel(withDays(), { bucket: "hour" });
    const lines = byRole(model);
    expect(ys(lines.overall)).toEqual([92, 91, null, null]);
    expect(ys(lines.with)).toEqual([null, 91, 60, 56]);
    expect(ys(lines.without)).toEqual([null, 91, 92, 90]);
    expect(
      model.forkLines.map((line) => [line.from, line.to, line.at]),
    ).toEqual([
      [ONSET, at(26), 56],
      [ONSET, at(26), 90],
    ]);
    // The readout says the versions' values are the day's.
    const rows = readoutAt(model, at(26), "%").rows;
    expect(rows.map((row) => [row.label, row.text])).toEqual([
      ["Overall", "61%"],
      ["Prompt v2.4 (day)", "56%"],
      ["Earlier versions (day)", "90%"],
    ]);
    expect(readoutAt(model, at(24), "%").rows.map((row) => row.key)).toEqual([
      "overall",
    ]);
    // Each hour from the change's on takes its UTC day's value: the hours
    // left of the change's own day, then the next day's.
    const hourAt = (h) => Date.parse("2026-11-24T20:00:00+00:00") + h * HOUR;
    const base = withDays({
      with: [day(24, 70, 40), day(25, 58, 120)],
      without: [day(24, 91, 30), day(25, 90, 30)],
    });
    const hourly = byRole(
      forkChartModel(
        {
          ...base,
          series: {
            unit: "%",
            points: [92, 92, 80, 75, 62, 61].map((value, h) => ({
              t: new Date(hourAt(h)).toISOString(),
              value,
              n: 40,
            })),
          },
        },
        { bucket: "hour" },
      ),
    );
    expect(ys(hourly.overall)).toEqual([92, 92, null, null, null, null]);
    expect(ys(hourly.with)).toEqual([null, 92, 70, 70, 58, 58]);
    expect(ys(hourly.without)).toEqual([null, 92, 91, 91, 90, 90]);
  });

  it.each([
    ["no days", {}],
    ["one group's days only", { with: DAYS.with }],
    [
      "days before the change only",
      {
        with: [day(23, 90, 50), day(24, 88, 60)],
        without: [day(23, 92, 40), day(24, 91, 40)],
      },
    ],
    [
      "days past the chart only",
      { with: [day(27, 50, 50)], without: [day(27, 90, 40)] },
    ],
  ])("draws the flat levels as before with %s", (_, days) => {
    for (const [bucket, onset, end] of [
      ["day", at(25), at(26) + DAY],
      ["hour", ONSET, at(26)],
    ]) {
      const model = forkChartModel(withDays(days), { bucket });
      expect(model.cohorts).toBeNull();
      const lines = byRole(model);
      expect(lines.overall.data).toBe(model.path);
      expect(lines.with.data).toEqual([
        { x: onset, y: 55 },
        { x: end, y: 55 },
      ]);
      expect(lines.without.data).toEqual([
        { x: onset, y: 91 },
        { x: end, y: 91 },
      ]);
      expect(lines.withRange.data.map((point) => point.x)).toEqual([
        onset,
        end,
      ]);
      expect(
        model.forkLines.map((line) => [line.from, line.to, line.at]),
      ).toEqual([
        [onset, end, undefined],
        [onset, end, undefined],
      ]);
      // The readout has no version rows for flat levels.
      expect(readoutAt(model, at(26), "%").rows.map((row) => row.key)).toEqual([
        "overall",
      ]);
    }
  });

  it("starts a version with no point on the first day after the change on its own first day", () => {
    const model = forkChartModel(
      withDays({ with: DAYS.with, without: [DAYS.without[1]] }),
      { bucket: "day" },
    );
    const lines = byRole(model);
    expect(ys(lines.with)).toEqual([null, null, null, 91, 60, 60, 56, 56]);
    expect(ys(lines.without)).toEqual([
      null,
      null,
      null,
      null,
      null,
      null,
      90,
      90,
    ]);
    // The overall line gives way on any day either version holds.
    expect(ys(lines.overall)).toEqual([92, 92, 91, 91, null, null, null, null]);
  });

  it("brings the overall line back after the versions' last day", () => {
    const base = withDays();
    const model = forkChartModel(
      {
        ...base,
        series: {
          ...base.series,
          points: [
            ...base.series.points,
            { t: "2026-11-27T00:00:00+00:00", value: 60, n: 120 },
          ],
        },
      },
      { bucket: "day" },
    );
    expect(ys(byRole(model).overall)).toEqual([
      92,
      92,
      91,
      91,
      null,
      null,
      null,
      null,
      60,
      60,
    ]);
    // The versions stop at their last day, short of the plot's end.
    expect(model.forkLines.map((line) => line.to)).toEqual([at(27), at(27)]);
    expect(model.to).toBe(at(28));
  });

  it("labels each version where its line ends with its compared days' average, and reads all three lines", () => {
    renderDaily(withDays());
    const { options, series } = state.apex.at(-1);
    const names = series.map((line) => line.name);
    // The other versions' line is solid, as the overall line it continues.
    expect(options.stroke.dashArray).toEqual(series.map(() => 0));
    const read = ["Overall", "This change", "Earlier versions"];
    expect(options.tooltip.enabledOnSeries).toEqual(
      read.map((name) => names.indexOf(name)),
    );
    measure();
    const labels = screen.getAllByTestId("why-fork-end-label");
    const label = (role) =>
      labels.find((element) => element.dataset.role === role);
    // At the last days, 56 and 90, on an axis from 50 to 100, 160px tall
    // from 20px down; the text is still each group's average.
    expect(px(label("with"), "top")).toBeCloseTo(20 + (44 / 50) * 160);
    expect(px(label("without"), "top")).toBeCloseTo(20 + (10 / 50) * 160);
    expect(
      within(label("with")).getByTestId("why-fork-end-name").textContent,
    ).toBe("Prompt v2.4");
    expect(
      within(label("with")).getByTestId("why-fork-end-value").textContent,
    ).toBe("55%");
    expect(
      within(label("without")).getByTestId("why-fork-end-value").textContent,
    ).toBe("91%");
    expect(screen.queryByTestId("why-fork-legend")).toBeNull();
    // The plot's right end: the last day, each line's own value that day.
    fireEvent.mouseMove(screen.getByTestId("why-fork-hover"), {
      clientX: 360,
    });
    // A daily point reads as its day, and each line by its own name.
    const readout = screen.getByTestId("why-fork-readout");
    expect(readout).toHaveTextContent("Nov 26 · After");
    const rows = within(readout).getAllByTestId("why-fork-readout-row");
    // With the day's share on the new setting, from both groups' traces.
    expect(rows.map((row) => row.dataset.row)).toEqual([
      "overall",
      "with",
      "without",
      "share",
    ]);
    for (const row of rows) {
      expect(wordsIn(row)).toBeLessThanOrEqual(6);
    }
    expect(rows[1]).toHaveTextContent("Prompt v2.456%");
    expect(screen.getByRole("slider")).toHaveAttribute(
      "aria-valuetext",
      "Nov 26, After, Overall 61%, Prompt v2.4 56%, Earlier versions 90%, Share on the new setting 83%",
    );
  });

  it("keeps the flat levels' dash and the overall line's tooltip without days", () => {
    renderDaily(explanation().result);
    const { options, series } = state.apex.at(-1);
    const names = series.map((line) => line.name);
    expect(options.stroke.dashArray[names.indexOf("Earlier versions")]).toBe(4);
    expect(options.stroke.dashArray[names.indexOf("This change")]).toBe(0);
    expect(options.tooltip.enabledOnSeries).toEqual([names.indexOf("Overall")]);
  });

  it("names a version whose days end early in the legend, labelling the other at the plot's end", () => {
    // The other versions have no point on the last day.
    renderDaily(withDays({ with: DAYS.with, without: [DAYS.without[0]] }));
    measure();
    const labels = screen.getAllByTestId("why-fork-end-label");
    expect(labels.map((element) => element.dataset.role)).toEqual(["with"]);
    const legend = screen.getByTestId("why-fork-legend");
    expect(within(legend).getByText("Earlier versions")).toBeInTheDocument();
    expect(within(legend).getByText("91%")).toBeInTheDocument();
    expect(within(legend).queryByText("Prompt v2.4")).toBeNull();
  });

  it("keeps the change's own label out of the series, and writes it as text in the readout", () => {
    const hostile = "<img src=x onerror=alert(1)>";
    const result = withDays(DAYS, hostile);
    const model = forkChartModel(result, { bucket: "day" });
    // The readout names each group as its end label does.
    expect(model.cohorts.map((cohort) => cohort.name)).toEqual([
      hostile,
      "Earlier versions",
    ]);
    const { container } = renderDaily(result);
    measure();
    for (const { name } of state.apex.at(-1).series) {
      expect(name).not.toMatch(/[<>]/);
    }
    // The end label writes it as text.
    const label = screen
      .getAllByTestId("why-fork-end-label")
      .find((element) => element.dataset.role === "with");
    expect(within(label).getByText(hostile)).toBeInTheDocument();
    fireEvent.mouseMove(screen.getByTestId("why-fork-hover"), {
      clientX: 360,
    });
    // As text, never as markup.
    const readout = screen.getByTestId("why-fork-readout");
    expect(within(readout).getByText(hostile)).toBeInTheDocument();
    expect(container.querySelector("img")).toBeNull();
  });
});

// Eval version breaks and the expected note (mark-expected).
describe("markedNoteCrowded", () => {
  const DAY = 24 * 3600 * 1000;
  const from = Date.parse("2026-12-06T00:00:00Z");
  const model = (breakAt, markedAt = from + 10 * DAY) => ({
    from,
    to: from + 13 * DAY,
    markedAt,
    breaks: [{ t: breakAt, label: "Eval v4" }],
  });

  it("drops the note under an eval break's label that reaches into it", () => {
    // Tone: "Eval v4" at Dec 15 10:30 ran into "Marked as expected" drawn
    // left of Dec 16 on a 1,100 px plot.
    const crowded = model(from + 9.4 * DAY);
    expect(markedNoteCrowded(crowded, 1100)).toBe(true);
    // A break days before, or right of the note's line, leaves it be.
    expect(markedNoteCrowded(model(from + 2 * DAY), 1100)).toBe(false);
    expect(markedNoteCrowded(model(from + 11 * DAY), 1100)).toBe(false);
    expect(markedNoteCrowded({ ...crowded, markedAt: null }, 1100)).toBe(false);
    expect(MARKED_NOTE_DROP).toBeGreaterThan(0);
  });
});

describe("Eval breaks and the expected note", () => {
  const METRIC = {
    type: "eval_metric",
    id: "7d9f3c1e-0000-4000-8000-000000000001",
  };
  const FROM = Date.parse("2026-11-23T00:00:00+00:00");
  const TO = Date.parse("2026-11-26T00:00:00+00:00");

  const evalEvent = ({
    id = "eval:a",
    configId = METRIC.id,
    at = "2026-11-24T21:00:00+00:00",
    label = "Tone v4",
    version = 4,
  } = {}) => ({
    id,
    kind: "eval",
    at,
    label,
    ramp: null,
    origin: "from Evals",
    ref: `${configId}:${id}`,
    // A settings change names no version, only empty ids on both sides.
    diff: {
      config_id: configId,
      ...(version === null
        ? { old_version_id: null, new_version_id: null }
        : { version }),
    },
  });

  const withEvents = (...events) => {
    const base = explanation().result;
    return { ...base, events: [...base.events, ...events] };
  };

  const annotations = () => state.apex.at(-1).options.annotations.xaxis;

  function renderWith(props, mode = "light") {
    const theme = createTheme({ palette: palette(mode) });
    render(
      <ThemeProvider theme={theme}>
        <ForkChart {...props} />
      </ThemeProvider>,
    );
    return theme;
  }

  beforeEach(() => {
    state.apex = [];
  });

  describe("Eval version breaks", () => {
    it("labels each change to the measured eval, oldest first", () => {
      // Two new versions and a settings edit that made none, given out of
      // time order.
      const v4At = "2026-11-24T21:00:00+00:00";
      const v5At = "2026-11-25T09:00:00+00:00";
      const editAt = "2026-11-25T12:00:00+00:00";
      const edit = evalEvent({ id: "eval:s", at: editAt, version: null });
      // The settings edit carries no version key at all.
      expect(Object.keys(edit.diff)).not.toContain("version");
      const snapshot = withEvents(
        edit,
        evalEvent({ id: "eval:v4", at: v4At }),
        evalEvent({ id: "eval:v5", at: v5At, version: 5 }),
      );
      const breaks = evalBreaks(snapshot, METRIC, FROM, TO);
      // A version names its number; the settings edit gets its own label.
      expect(breaks).toEqual([
        { t: Date.parse(v4At), label: "Eval v4" },
        { t: Date.parse(v5At), label: "Eval v5" },
        { t: Date.parse(editAt), label: "Eval settings" },
      ]);
    });

    it("draws none for another eval, outside the series, or for a system metric", () => {
      const result = withEvents(
        evalEvent({ configId: "another-config" }),
        evalEvent({ id: "eval:old", at: "2026-11-01T00:00:00+00:00" }),
      );
      expect(evalBreaks(result, METRIC, FROM, TO)).toEqual([]);
      const own = withEvents(evalEvent());
      expect(
        evalBreaks(own, { type: "system_metric", id: "error_rate" }, FROM, TO),
      ).toEqual([]);
      expect(evalBreaks(own, null, FROM, TO)).toEqual([]);
    });

    it("matches the eval config whatever the id's case", () => {
      const result = withEvents(
        evalEvent({ configId: METRIC.id.toUpperCase() }),
      );
      expect(evalBreaks(result, METRIC, FROM, TO)).toHaveLength(1);
    });

    it("draws a dashed, muted break line with its label", () => {
      const theme = renderWith({
        result: withEvents(evalEvent()),
        metric: METRIC,
      });
      const line = annotations().find((a) => a.label?.text === "Eval v4");
      expect(line.x).toBe(Date.parse("2026-11-24T21:00:00+00:00"));
      expect(line.strokeDashArray).toBe(2);
      expect(line.borderColor).toBe(theme.palette.text.tertiary);
      expect(line.label.style.color).toBe(theme.palette.text.tertiary);
      expect(line.label.style.fontSize).toBe("10px");
      expect(countWords(line.label.text)).toBeLessThanOrEqual(2);
    });

    it("keeps the eval's name, which is project text, out of the chart", () => {
      const hostile = "<img src=x onerror=alert(1)>";
      renderWith({
        result: withEvents(evalEvent({ label: hostile, version: "4<b>" })),
        metric: METRIC,
      });
      const texts = annotations()
        .map((a) => a.label?.text)
        .filter(Boolean);
      expect(texts).toContain("Eval settings");
      for (const text of texts) {
        expect(text).not.toContain(hostile);
        expect(text).not.toMatch(/[<>]/);
      }
    });

    it.each(["light", "dark"])("uses muted text in %s mode", (mode) => {
      const props = { result: withEvents(evalEvent()), metric: METRIC };
      const theme = renderWith(props, mode);
      const line = annotations().find((a) => a.label?.text === "Eval v4");
      expect(line.borderColor).toBe(theme.palette.text.tertiary);
    });
  });

  describe("Marked as expected", () => {
    it("adds no note while the change is not marked", () => {
      renderWith({ result: explanation().result, metric: METRIC });
      const notes = annotations().filter((a) => a.label?.text === MARKED_NOTE);
      expect(notes).toEqual([]);
    });

    it("notes it at the onset, to the left of the line already drawn", () => {
      renderWith({
        result: explanation().result,
        metric: METRIC,
        marked: true,
      });
      const onset = Date.parse("2026-11-24T22:00:00+00:00");
      const notes = annotations().filter((a) => a.label?.text === MARKED_NOTE);
      expect(notes).toHaveLength(1);
      expect(notes[0].x).toBe(onset);
      expect(notes[0].borderColor).toBe("transparent");
      expect(notes[0].label.textAnchor).toBe("end");
    });

    it("falls back to the change's own time when nothing moved", () => {
      const base = explanation().result;
      const result = {
        ...base,
        change: { ...base.change, onset: null, is_noise: true },
      };
      const model = forkChartModel(result, { metric: METRIC, marked: true });
      expect(model.onset).toBeNull();
      const event = base.events.find((e) => e.id === PROMPT_EVENT);
      expect(model.markedAt).toBe(Date.parse(event.at));
    });

    it("leaves the note out when the change's time is outside the series", () => {
      const base = explanation().result;
      const result = {
        ...base,
        change: { ...base.change, onset: null, is_noise: true },
        events: base.events.map((e) =>
          e.id === PROMPT_EVENT ? { ...e, at: "2026-11-01T00:00:00+00:00" } : e,
        ),
      };
      const model = forkChartModel(result, { metric: METRIC, marked: true });
      expect(model.markedAt).toBeNull();
      expect(chartLabel(model)).not.toContain(MARKED_NOTE);
    });
  });

  describe("The chart's text alternative", () => {
    it("names the breaks and the note it draws, in fixed words", () => {
      const result = withEvents(evalEvent());
      const model = forkChartModel(result, { metric: METRIC, marked: true });
      expect(chartLabel(model)).toBe(
        "The number over time, with the change that leads · Eval v4 break · " +
          MARKED_NOTE,
      );
      renderWith({ result, metric: METRIC, marked: true });
      const chart = document.querySelector('[role="img"]');
      expect(chart).toHaveAttribute("aria-label", chartLabel(model));
    });

    it("is the plain description with nothing else drawn", () => {
      const model = forkChartModel(explanation().result, { metric: METRIC });
      expect(chartLabel(model)).toBe(
        "The number over time, with the change that leads",
      );
    });
  });
});

describe("A users verdict's what-if", () => {
  // A number over every topic that moved with who asked: no group is
  // compared, and the server keeps what it would be had last week's kinds
  // of requests come in.
  const mixed = (patch = {}) => {
    const base = explanation().result;
    return {
      ...base,
      comparisons: {},
      verdict: { ...base.verdict, kind: "mix" },
      decompose: {
        mix: {
          new_part: -2.5,
          same_part: -1.9,
          delta: -4.4,
          counterfactual: 73.2,
          ...patch,
        },
      },
    };
  };
  const hourly = (result) => forkChartModel(result, { bucket: "hour" });

  it("draws it dashed from the onset to the end, labelled Same requests", () => {
    const model = hourly(mixed());
    expect(model.forkLines).toEqual([]);
    // A 31-point move is written in whole points across its page.
    expect(model.counterfactual).toEqual({
      value: 73.2,
      from: ONSET,
      to: model.to,
      digits: 0,
    });
    expect(chartLabel(model)).toContain("had last week's kinds of requests");
    renderChart(mixed());
    const { series, options } = state.apex.at(-1);
    // The chart is handed each line's name, type and points only.
    const index = series.findIndex((s) => s.name === "Same requests");
    expect(index).toBeGreaterThan(0);
    const drawn = series[index].data.filter((point) => point.y !== null);
    expect(drawn.length).toBeGreaterThan(0);
    expect(drawn.every((p) => p.y === 73.2 && p.x >= ONSET)).toBe(true);
    // On the same time grid as the overall line.
    expect(series[index].data).toHaveLength(series[0].data.length);
    expect(options.stroke.dashArray[index]).toBe(4);
    measure();
    const label = screen
      .getAllByTestId("why-fork-end-label")
      .find((element) => element.dataset.role === "counterfactual");
    expect(within(label).getByTestId("why-fork-end-name")).toHaveTextContent(
      "Same requests",
    );
    expect(within(label).getByTestId("why-fork-end-value")).toHaveTextContent(
      /^73/,
    );
  });

  it("names it in the hover readout on the days after the change", () => {
    const model = hourly(mixed());
    const row = (t) => {
      const rows = readoutAt(model, t, "%").rows;
      return rows.find((item) => item.key === "counterfactual");
    };
    // The design's readout row, on an after day only.
    expect(row(at(26))).toEqual({
      key: "counterfactual",
      label: "If requests matched last week",
      text: "73%",
    });
    expect(row(at(23))).toBeUndefined();
    const plain = readoutAt(hourly(explanation().result), at(26), "%").rows;
    expect(plain.map((item) => item.key)).not.toContain("counterfactual");
  });

  it("draws none on any other verdict, or without a what-if", () => {
    expect(hourly(explanation().result).counterfactual).toBeNull();
    expect(hourly(mixed({ counterfactual: null })).counterfactual).toBeNull();
    const plain = [{ role: "overall", data: [] }];
    expect(withCounterfactual(plain, { counterfactual: null })).toBe(plain);
  });

  it("says what it is in its tooltip", () => {
    const level = counterfactualLevel({ value: 73.2, from: 1, to: 2 }, "%");
    expect(level).toMatchObject({ role: "counterfactual", ci: null, to: 2 });
    expect(level.tip).toMatch(/^73.*% if requests matched last week$/);
  });

  // A rate that moved under 10 points (75.2% → 70.1%), as the demo's mix
  // story did: its waterfall writes tenths, and so does its what-if.
  const small = () => {
    const base = mixed();
    const [first, second] = base.change.segments;
    return {
      ...base,
      change: {
        ...base.change,
        onset: { ...base.change.onset, delta: -5.1 },
        segments: [
          { ...first, mean: 75.2 },
          { ...second, mean: 70.1 },
        ],
      },
    };
  };

  it("writes it at the tenth its waterfall writes a small move with", () => {
    const model = hourly(small());
    expect(model.counterfactual.digits).toBe(1);
    expect(mixLevelDigits(small())).toBe(1);
    expect(mixLevelDigits(mixed())).toBe(0);
    expect(mixLevelDigits({ series: { unit: "ms" } })).toBeNull();
    expect(readoutAt(model, at(26), "%").rows).toContainEqual({
      key: "counterfactual",
      label: "If requests matched last week",
      text: "73.2%",
    });
    const level = counterfactualLevel(model.counterfactual, "%");
    expect(level.tip).toBe("73.2% if requests matched last week");
    renderChart(small());
    measure();
    const label = screen
      .getAllByTestId("why-fork-end-label")
      .find((element) => element.dataset.role === "counterfactual");
    expect(within(label).getByTestId("why-fork-end-value")).toHaveTextContent(
      "73.2%",
    );
    // A whole level stays whole ("73%", not "73.0%").
    const whole = { ...model.counterfactual, value: 73 };
    expect(counterfactualLevel(whole, "%").tip).toMatch(/^73% /);
  });

  it("writes it at its waterfall's decimals when a tenth would read 0", () => {
    // 0.04% → 0.31%, 0.25 of the 0.27 points from a new kind of request.
    const low = (counterfactual) => {
      const base = mixed({
        new_part: 0.25,
        same_part: 0.02,
        delta: 0.27,
        counterfactual,
      });
      const [first, second] = base.change.segments;
      return {
        ...base,
        change: {
          ...base.change,
          onset: { ...base.change.onset, delta: 0.27 },
          segments: [
            { ...first, mean: 0.04 },
            { ...second, mean: 0.31 },
          ],
        },
        waterfall: [
          { kind: "anchor", label: "Before", value: 0.04 },
          { kind: "step", label: "Cancel subscription", d: 0.25 },
          { kind: "rest", label: "Other topics", d: 0.02 },
          { kind: "anchor", label: "After", value: 0.31 },
        ],
      };
    };
    expect(waterfallModel(low(0.06)).digits).toBe(3);
    expect(mixLevelDigits(low(0.06))).toBe(3);
    // With no waterfall kept, the change's own size sets them.
    expect(mixLevelDigits({ ...low(0.06), waterfall: [] })).toBe(3);
    for (const [value, text] of [
      [0.06, "0.06%"],
      [0.04, "0.04%"],
    ]) {
      const model = hourly(low(value));
      expect(readoutAt(model, at(26), "%").rows).toContainEqual({
        key: "counterfactual",
        label: "If requests matched last week",
        text,
      });
      expect(counterfactualLevel(model.counterfactual, "%").tip).toBe(
        `${text} if requests matched last week`,
      );
    }
  });
});

describe("A group comparison's reference line", () => {
  // Spanish sessions, with English ones as the group they are held against
  // over the same days, in the shape the engine keeps (groups.read): the
  // onset is only the window's first point, and no change is compared.
  const ENGLISH = [
    { t: "2026-11-23T00:00:00+00:00", value: 90, n: 300 },
    { t: "2026-11-24T00:00:00+00:00", value: 91, n: 300 },
    { t: "2026-11-25T00:00:00+00:00", value: 89, n: 300 },
    { t: "2026-11-26T00:00:00+00:00", value: 90, n: 300 },
  ];
  const grouped = (
    reference = { label: "English", level: 90, points: ENGLISH },
  ) => {
    const base = explanation().result;
    const first = base.series.points[0].t;
    return {
      ...base,
      comparisons: {},
      series: { ...base.series, reference },
      change: {
        ...base.change,
        onset: { t: first, direction: "down", delta: -13, p: 0.0001 },
        segments: [
          { start: first, end: first, mean: 90, n: 1200, group: "b" },
          { start: first, end: first, mean: 77, n: 494, group: "a" },
        ],
        groups: {
          key: "attr:language",
          p: 0.0001,
          buckets: null,
          a: { value: "Spanish", level: 77, n: 494 },
          b: { value: "English", level: 90, n: 1200 },
        },
      },
    };
  };
  const hourly = (result) => forkChartModel(result, { bucket: "hour" });

  it("draws the other group's own points dashed, named by it", () => {
    const model = hourly(grouped());
    expect(model.reference).toMatchObject({
      value: 90,
      name: "English",
      from: model.from,
      to: model.to,
    });
    expect(model.reference.data.map((point) => point.y)).toEqual([
      90, 91, 89, 90,
    ]);
    expect(chartLabel(model)).toContain("against English, the other group");
    renderChart(grouped());
    const { series, options } = state.apex.at(-1);
    const index = series.findIndex((s) => s.name === "English");
    expect(index).toBeGreaterThan(0);
    expect(series[index].data.map((point) => point.y)).toEqual([
      90, 91, 89, 90,
    ]);
    expect(series[index].data).toHaveLength(model.path.length);
    expect(options.stroke.dashArray[index]).toBe(4);
    measure();
    const label = screen
      .getAllByTestId("why-fork-end-label")
      .find((element) => element.dataset.role === "reference");
    expect(within(label).getByTestId("why-fork-end-name")).toHaveTextContent(
      "English",
    );
    expect(within(label).getByTestId("why-fork-end-value")).toHaveTextContent(
      /^90/,
    );
  });

  it("labels the group asked about at its level, beside the other group's", () => {
    const model = hourly(grouped());
    expect(model.groupLevel).toEqual({
      value: 77,
      name: "Spanish",
      from: model.from,
      to: model.to,
    });
    // With no real gap between them, both lines are still named.
    const flat = grouped();
    flat.change = { ...flat.change, is_noise: true };
    expect(hourly(flat).groupLevel).toMatchObject({ name: "Spanish" });
    renderChart(grouped());
    measure();
    const labels = screen.getAllByTestId("why-fork-end-label");
    expect(labels.map((label) => label.dataset.role).sort()).toEqual([
      "overall",
      "reference",
    ]);
    const own = labels.find((label) => label.dataset.role === "overall");
    expect(within(own).getByTestId("why-fork-end-name")).toHaveTextContent(
      "Spanish",
    );
    expect(within(own).getByTestId("why-fork-end-value")).toHaveTextContent(
      "77%",
    );
    const level = groupLevelOf(model.groupLevel, "%");
    expect(level).toMatchObject({ role: "overall", ci: null, to: model.to });
    expect(level.tip).toBe("Spanish 77% · the group asked about, same days");
    // In the main ink, as the design labels the number's own line.
    const theme = themeFor("light");
    expect(labelInk(theme, "overall", true)).toEqual({
      color: theme.palette.text.primary,
      weight: 600,
    });
  });

  it("never reads Before or After, and names its line by the group asked about", () => {
    const model = hourly(grouped());
    // The window's first point is not a change: no onset, no side.
    expect(model.onset).toBeNull();
    const readout = readoutAt(model, at(25), "%");
    expect(readout.side).toBeNull();
    expect(readout.rows.map((row) => [row.label, row.text])).toEqual([
      ["Spanish", "64%"],
      ["English", "89%"],
    ]);
    renderChart(grouped());
    const { series, options } = state.apex.at(-1);
    expect(series[0].name).toBe("Spanish");
    // No dashed onset line at the plot's left edge, no Before/After words.
    expect(options.annotations.xaxis.filter((line) => !line.x2)).toEqual([]);
    measure();
    expect(screen.queryByText("Before")).toBeNull();
    expect(screen.queryByText("After")).toBeNull();
    const chart = screen.getByTestId("why-fork-hover");
    fireEvent.touchStart(chart, { touches: [{ clientX: 0 }] });
    const shown = screen.getByTestId("why-fork-readout");
    expect(shown).toHaveTextContent("Nov 23");
    expect(shown).not.toHaveTextContent(/Before|After/);
    expect(shown).toHaveTextContent("English");
  });

  it("draws a snapshot that kept only the other group's level flat at it", () => {
    const model = hourly(grouped({ label: "English", level: 90 }));
    expect(model.reference.data.every((point) => point.y === 90)).toBe(true);
    expect(readoutAt(model, at(25), "%").rows).toHaveLength(1);
  });

  it("draws none for any other explanation", () => {
    expect(hourly(explanation().result).reference).toBeNull();
    expect(hourly(grouped({ label: " ", level: 90 })).reference).toBeNull();
    expect(hourly(explanation().result).overallName).toBe("Overall");
    expect(hourly(explanation().result).groupLevel).toBeNull();
    const plain = [{ role: "overall", data: [] }];
    expect(withReference(plain, { reference: null })).toBe(plain);
    const level = referenceLevel(
      { value: 90, name: "English", from: 1, to: 2 },
      "%",
    );
    expect(level).toMatchObject({ role: "reference", ci: null, to: 2 });
    expect(level.tip).toBe("English 90% · the other group, same days");
  });
});
