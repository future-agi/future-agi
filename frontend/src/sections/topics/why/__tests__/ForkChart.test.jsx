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
  chartLabel,
  evalBreaks,
  forkChartModel,
  labelInk,
  placeEndLabels,
  plotScale,
  readoutAt,
} from "../ForkChart";
import { countWords } from "../whyApi";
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

describe("ForkChart", () => {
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
  it("keeps the entire confidence interval in range when it passes 100%", () => {
    renderChart(withoutAt(99, 3));
    const { options } = state.apex.at(-1);
    expect(options.yaxis.max).toBeUndefined();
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
        ["without", "Other versions", "91%"],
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
    expect(state.apex.at(-1).options.grid.padding).toBeUndefined();
    measure();
    expect(screen.queryByTestId("why-fork-end-label")).toBeNull();
    const legend = screen.getByTestId("why-fork-legend");
    expect(within(legend).getByText("Prompt v2.4")).toBeInTheDocument();
    expect(within(legend).getByText("Other versions")).toBeInTheDocument();
  });

  it("makes room right of the plot only when there are levels to label", () => {
    renderChart(explanation().result);
    expect(state.apex.at(-1).options.grid.padding).toEqual({
      right: END_LABEL_ROOM,
    });
    state.apex = [];
    renderChart(noise());
    expect(state.apex.at(-1).options.grid.padding).toBeUndefined();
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

  it("names the project's level before beside the group without, outside its range only, and claims no movement", async () => {
    // The group without at 85 against the project's 92 before: 7 points.
    // Inside a ±8 range that is no difference; outside a ±2 one it is.
    const without = (ci) => forkChartModel(withoutAt(85, ci)).forkLines[1];
    expect(without(8).baseline).toBeNull();
    expect(without(2).baseline).toBe(92);
    renderChart(withoutAt(85, 2));
    measure();
    expect(screen.queryByTestId("why-fork-drift")).toBeNull();
    const label = screen
      .getAllByTestId("why-fork-end-label")
      .find((element) => element.dataset.role === "without");
    fireEvent.mouseOver(within(label).getByTestId("why-fork-end-name"));
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "Other versions 85% ± 2 points · Compared days' average · Project before: 92%",
    );
    expect(tip).not.toHaveTextContent(/→|moved/);
  });

  it("keeps the group without's tooltip short for a duration", async () => {
    // A latency, so every number has its unit; the run also left three
    // lanes open, which the tooltip does not list.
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
          without: { value: 1260, n: 310, items: 310, ci: 20 },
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
      "Other versions 1,260 ± 20 ms · Compared days' average · Project before: 1,200 ms",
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
    // Any time in a day reads that day, named by its start.
    const early = readoutAt(model, at(25) + 2 * HOUR, "%");
    expect(early.when).toBe("Nov 25, 00:00 UTC");
    expect(early.side).toBe("After");
    const late = readoutAt(model, at(24) + 20 * HOUR, "%");
    expect(late.when).toBe("Nov 24, 00:00 UTC");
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

  it("puts a release beside the onset right of its line, and drops After for it", () => {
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
    expect(screen.queryByTestId("why-fork-after")).toBeNull();
    expect(screen.getByTestId("why-fork-before")).toBeInTheDocument();
    unmount();
    // A release away from the onset leaves After in place.
    draw([far]);
    measure();
    expect(screen.getByTestId("why-fork-after")).toBeInTheDocument();
    // The rollout's label starts right of the band's edge, off the axis.
    const rollout = annotations().find((a) => a.x2);
    expect(rollout.label).toMatchObject({
      textAnchor: "start",
      offsetX: 6,
      offsetY: -4,
    });
  });
});

// Eval version breaks and the expected note (mark-expected).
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
      expect(line.label.style.fontSize).toBe("11px");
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
