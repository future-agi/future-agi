import React from "react";
import PropTypes from "prop-types";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false }),
}));

import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import { REPLAY_ACTION, registerWhyAction } from "../whyActions";
import {
  causeRows,
  countWords,
  doseModel,
  fitShare,
  niceTicks,
} from "../whyApi";
import DoseChart from "../DoseChart";
import WhyPage from "../WhyPage";
import {
  DOSE_POINTS,
  DOSE_RAMP,
  PROMPT_EVENT,
  PROMPT_WATERFALL,
  breakdownExplanation,
  doseExplanation,
  explanation,
  rampDay,
} from "./whyFixtures";

const light = createTheme({ palette: palette("light") });
const dark = createTheme({ palette: palette("dark") });
const URL = "/dashboard/insights/p1/reports/why/e1";
const day = (iso) => Date.parse(`${iso}T00:00:00Z`);

// Sums of hourly shares carry float noise, so lists compare to 9 places.
function closeTo(actual, expected) {
  expect(actual).toHaveLength(expected.length);
  actual.forEach((value, i) => expect(value).toBeCloseTo(expected[i], 9));
}

// The model as the page builds it, from the snapshot and the request.
const modelOf = (saved) =>
  doseModel(saved.result, PROMPT_EVENT, undefined, saved.request);
const READ_URL = "/tracer/why/explanations/e1/";

// The page reads the explanation through its own query and contract path,
// and only the HTTP read answers here, with `saved`; any other read answers
// with an empty list. The read waits on the contract regeneration that adds
// its path: until then apiPath() refuses it before this answers.
let get = null;
async function renderPage(saved = doseExplanation()) {
  get = vi.spyOn(axios, "get").mockImplementation(async (url) => ({
    data: { status: true, result: url === READ_URL ? saved : [] },
  }));
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={light}>
        <MemoryRouter initialEntries={[URL]}>
          <Routes>
            <Route
              path="/dashboard/insights/:observeId/reports/why/:explanationId"
              element={<WhyPage />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
  await screen.findByTestId("why-cause-row");
  expect(get).toHaveBeenCalledWith(READ_URL, expect.anything());
}

const renderDose = (model) =>
  render(
    <ThemeProvider theme={light}>
      <DoseChart model={model} eventId={PROMPT_EVENT} />
    </ThemeProvider>,
  );

// Words in an element as the budget counts them, text node by text node.
function wordsIn(element) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  let words = 0;
  while (walker.nextNode()) words += countWords(walker.currentNode.textContent);
  return words;
}

const openCause = () =>
  fireEvent.click(
    screen.getByRole("button", { name: "Prompt v2.4, Nov 24, 22:10 UTC" }),
  );

// The prompt change with another ramp, on the dose fixture.
const withRamp = (ramp, result = {}) => {
  const base = doseExplanation().result;
  return doseExplanation({
    result: {
      events: base.events.map((event) =>
        event.id === PROMPT_EVENT ? { ...event, ramp } : event,
      ),
      ...result,
    },
  });
};

// The dose fixture with another ramp, series, metric or window.
function doseWith({
  ramp = DOSE_RAMP,
  points = DOSE_POINTS,
  unit = "%",
  metric = null,
  window: asked = {},
  result = {},
} = {}) {
  const base = doseExplanation();
  return doseExplanation({
    request: {
      ...base.request,
      ...(metric ? { metric } : {}),
      window: { ...base.request.window, ...asked },
    },
    result: {
      series: { unit, points },
      events: base.result.events.map((event) =>
        event.id === PROMPT_EVENT ? { ...event, ramp } : event,
      ),
      // Other days than the fixture's: no same-days check, so the line is
      // the fit through them.
      comparisons: {},
      ...result,
    },
  });
}

// One point a day, at midnight, from Nov 25: the days DOSE_RAMP covers.
const daily = (values, n = 100) =>
  values.map((value, i) => ({
    t: `2026-11-${25 + i}T00:00:00+00:00`,
    value,
    n,
  }));

const metricOf = (id) => ({ type: "system_metric", id });

beforeEach(() => {
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
});

afterEach(() => {
  get?.mockRestore();
  get = null;
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

describe("doseModel", () => {
  it("puts a dot on each day of the rollout and fits the line through them", () => {
    const model = modelOf(doseExplanation());
    expect(model.points.map((p) => p.t)).toEqual([
      day("2026-11-25"),
      day("2026-11-26"),
      day("2026-11-27"),
    ]);
    closeTo(
      model.points.map((p) => p.x),
      [0.2, 0.5, 0.8],
    );
    closeTo(
      model.points.map((p) => p.y),
      [86.2, 79, 71.8],
    );
    expect(model.a).toBeCloseTo(91, 9);
    expect(model.b).toBeCloseTo(-24, 9);
    expect(model.minX).toBeCloseTo(0.2, 9);
    expect(model.maxX).toBeCloseTo(0.8, 9);
  });

  it("reads each day's mean over its hours and fits the least-squares line, not the last hour or the ends", () => {
    // The middle day runs at 30% in the morning and 50% in the evening, so
    // its mean is 40%; the shares are unevenly apart, the values off a line.
    const middle = rampDay("2026-11-26", 0.3).map((row, hour) =>
      hour < 12 ? row : { ...row, share: 0.5 },
    );
    const ramp = [
      ...rampDay("2026-11-25", 0.2),
      ...middle,
      ...rampDay("2026-11-27", 0.9),
    ];
    const ys = [80, 74, 70];
    const model = modelOf(doseWith({ ramp, points: daily(ys) }));
    const xs = [0.2, 0.4, 0.9];
    closeTo(
      model.points.map((p) => p.x),
      xs,
    );
    // The least-squares line, worked out here on its own.
    const mx = xs.reduce((sum, x) => sum + x, 0) / 3;
    const my = ys.reduce((sum, y) => sum + y, 0) / 3;
    const sxy = xs.reduce((sum, x, i) => sum + (x - mx) * (ys[i] - my), 0);
    const sxx = xs.reduce((sum, x) => sum + (x - mx) ** 2, 0);
    expect(model.b).toBeCloseTo(sxy / sxx, 9);
    expect(model.a).toBeCloseTo(my - (sxy / sxx) * mx, 9);
    // The line through the two end dots slopes otherwise.
    expect(Math.abs(model.b - (70 - 80) / (0.9 - 0.2))).toBeGreaterThan(1);
  });

  it("titles a drop the days follow as the design does, and writes the slope per 10% on the change", () => {
    const model = modelOf(doseExplanation());
    // The days sit on the fitted line, so the drop follows the rollout.
    expect(fitShare(model.points, model.a, model.b)).toBeCloseTo(1, 6);
    expect(model.title).toBe("Drop follows rollout");
    expect(model.sign).toBe(-1);
    expect(model.slopeText).toBe("Each 10% on v2.4 · −2.4 points");
  });

  it("titles a rise, and writes a slope in the metric's own unit", () => {
    const model = modelOf(
      doseWith({ unit: "ms", points: daily([1240, 1600, 1960]) }),
    );
    expect(model.title).toBe("Rise follows rollout");
    expect(model.slopeText).toBe("Each 10% on v2.4 · +120 ms");
  });

  it("keeps a small trend's direction, with the digits that show it", () => {
    const cost = (values) =>
      modelOf(
        doseWith({
          unit: "USD",
          metric: metricOf("cost"),
          points: daily(values),
        }),
      );
    // More than double across the shares seen, $0.0003 per ten points.
    const doubled = cost([0.0016, 0.0025, 0.0034]);
    expect(doubled.sign).toBe(1);
    expect(doubled.title).toBe("Rise follows rollout");
    expect(doubled.slopeText).toBe("Each 10% on v2.4 · +$0.0003");
    const tripled = cost([0.001, 0.0022, 0.0034]);
    expect(tripled.title).toBe("Rise follows rollout");
    expect(tripled.slopeText).toBe("Each 10% on v2.4 · +$0.0004");
  });

  it("calls only a line with no slope flat, float noise and all", () => {
    const flat = modelOf(doseWith({ points: daily([80, 80, 80]) }));
    expect(flat.sign).toBe(0);
    expect(flat.title).toBe("Flat fitted line");
    expect(flat.slopeText).toBe("Each 10% on v2.4 · 0 points");
    // One hour a day at 20%, 50% and 80%, at 0, 30 and 0: no slope, though
    // the sum's two end terms need not cancel to the last bit.
    const hourOn = (date, share) => ({ t: `${date}T09:00:00+00:00`, share });
    const symmetric = modelOf(
      doseWith({
        window: { bucket: "hour" },
        ramp: [
          hourOn("2026-11-25", 0.2),
          hourOn("2026-11-26", 0.5),
          hourOn("2026-11-27", 0.8),
        ],
        points: [0, 30, 0].map((value, i) => ({
          t: `2026-11-${25 + i}T09:00:00+00:00`,
          value,
          n: 10,
        })),
      }),
    );
    expect(symmetric.sign).toBe(0);
    expect(symmetric.title).toBe("Flat fitted line");
    expect(symmetric.b).toBe(0);
  });

  it("names the line's two ends as the design does", () => {
    // 91% with none on v2.4, 91 − 24 = 67% with all on it.
    const model = modelOf(doseExplanation());
    expect(model.ends).toEqual({
      start: "Others 91%",
      end: "All on v2.4 67%",
    });
    // A fit that runs below what a rate can be reads at 0%.
    const steep = modelOf(doseWith({ points: daily([40, 20, 0]) }));
    expect(steep.ends.end).toBe("All on v2.4 0%");
    // A unit written as a word is left to the axis; a flat line has no ends.
    const slower = modelOf(
      doseWith({ unit: "ms", points: daily([1240, 1600, 1960]) }),
    );
    // 1,000 ms with none on it, 1,000 + 1,200 with all on it.
    expect(slower.ends).toEqual({
      start: "Others 1,000",
      end: "All on v2.4 2,200",
    });
    expect(modelOf(doseWith({ points: daily([80, 80, 80]) })).ends).toBeNull();
    renderDose(model);
    expect(screen.getByTestId("why-dose-end-start")).toHaveTextContent(
      /^Others 91%$/,
    );
    expect(screen.getByTestId("why-dose-end-end")).toHaveTextContent(
      /^All on v2\.4 67%$/,
    );
  });

  it("draws the line between the same-days check's levels, so its ends say what the check says", () => {
    // The days fit 91% → 67%, but the check on the same days reads 58%
    // without the change and 33% with it, as Agent 1.9's page does: the
    // line, its ends and its slope follow the check, as the design draws
    // them, not the fit (which would read "Others 91%" beside "without 58%").
    const base = doseExplanation().result.comparisons[PROMPT_EVENT];
    const model = modelOf(
      doseExplanation({
        result: {
          comparisons: {
            [PROMPT_EVENT]: {
              ...base,
              with: { ...base.with, value: 33 },
              without: { ...base.without, value: 58 },
            },
          },
        },
      }),
    );
    expect(model.fromCheck).toBe(true);
    expect(model.a).toBeCloseTo(58, 9);
    expect(model.b).toBeCloseTo(-25, 9);
    expect(model.ends).toEqual({
      start: "Others 58%",
      end: "All on v2.4 33%",
    });
    expect(model.slopeText).toBe("Each 10% on v2.4 · −2.5 points");
    // These days sit far off that line, so it is named as a line, not as
    // the rollout being followed, and not as a fit.
    expect(model.title).toBe("Line falls");
    renderDose(model);
    expect(screen.getByTestId("why-dose-end-start")).toHaveTextContent(
      /^Others 58%$/,
    );
    // Days that sit on the check's line follow the rollout.
    const onLine = modelOf(doseExplanation());
    expect(onLine.fromCheck).toBe(true);
    expect(onLine.title).toBe("Drop follows rollout");
    // Without a check the line is the days' own fit.
    expect(modelOf(doseWith()).fromCheck).toBe(false);
  });

  it("brackets the waterfall's part not explained, from Before", () => {
    const model = modelOf(doseExplanation());
    // The waterfall's whole points for a 31-point drop: −1 not explained.
    expect(model.bracket.from).toBe(92);
    expect(model.bracket.to).toBeCloseTo(91, 9);
    expect(model.bracket.text).toBe("−1");
  });

  it("draws no bracket when the waterfall explains it all", () => {
    const saved = doseExplanation({
      result: {
        waterfall: [
          PROMPT_WATERFALL[0],
          { ...PROMPT_WATERFALL[1], d: -31 },
          { kind: "rest", label: "Not explained", d: 0, leads: null },
          PROMPT_WATERFALL[3],
        ],
      },
    });
    expect(modelOf(saved).bracket).toBeNull();
  });

  it("is hidden with fewer than three days of rollout", () => {
    // The base ramp runs over two days.
    expect(modelOf(breakdownExplanation())).toBeNull();
    const twoDays = [
      ...rampDay("2026-11-25", 0.2),
      ...rampDay("2026-11-26", 0.5),
    ];
    expect(modelOf(withRamp(twoDays))).toBeNull();
  });

  it("is hidden with no ramp", () => {
    expect(modelOf(withRamp(null))).toBeNull();
    expect(modelOf(withRamp([]))).toBeNull();
  });

  it("is hidden when the series has fewer than three of the rollout's days", () => {
    const saved = doseWith({ points: explanation().result.series.points });
    expect(modelOf(saved)).toBeNull();
  });

  it("is hidden when every day ran at the same share", () => {
    const flat = [
      ...rampDay("2026-11-25", 0.5),
      ...rampDay("2026-11-26", 0.5),
      ...rampDay("2026-11-27", 0.5),
    ];
    expect(modelOf(withRamp(flat))).toBeNull();
  });

  it("is hidden for a change switched on at once", () => {
    // Two hours of the first day, then every hour: only two shares.
    const instant = [
      ...rampDay("2026-11-24", 1).slice(22),
      ...rampDay("2026-11-25", 1),
      ...rampDay("2026-11-26", 1),
    ];
    expect(modelOf(withRamp(instant))).toBeNull();
    // Days near full rollout are one share, not two.
    const nearFull = [
      ...rampDay("2026-11-24", 1).slice(22),
      ...rampDay("2026-11-25", 0.97),
      ...rampDay("2026-11-26", 0.98),
    ];
    expect(modelOf(withRamp(nearFull))).toBeNull();
  });

  it("is hidden for a change switched on at once and later off", () => {
    // On at noon, on all the next day, off from 06:00 the day after: days at
    // 50%, 100% and 25%, but no hour ever ran part of the traffic.
    const onOff = [
      ...rampDay("2026-11-25", 1).slice(12),
      ...rampDay("2026-11-26", 1),
      ...rampDay("2026-11-27", 0).map((row, hour) =>
        hour < 6 ? { ...row, share: 1 } : row,
      ),
    ];
    expect(modelOf(withRamp(onOff))).toBeNull();
    // The same three days run part of the way are a rollout.
    const gradual = [
      ...rampDay("2026-11-25", 0.5),
      ...rampDay("2026-11-26", 1),
      ...rampDay("2026-11-27", 0.25),
    ];
    expect(modelOf(withRamp(gradual))).not.toBeNull();
  });

  it("does not count the days after a rollback", () => {
    const rolledBack = [
      ...rampDay("2026-11-25", 0.2),
      ...rampDay("2026-11-26", 0.5),
      ...rampDay("2026-11-27", 0),
    ];
    expect(modelOf(withRamp(rolledBack))).toBeNull();
  });

  it("draws no bracket for a change that is not the cause", () => {
    const model = modelOf(
      doseExplanation({ result: { cause_event_id: null } }),
    );
    expect(model.title).toBe("Drop follows rollout");
    expect(model.bracket).toBeNull();
  });

  it("gives the cause row its dose chart, and none to a change without one", () => {
    const saved = doseExplanation();
    const [row] = causeRows(saved.result, undefined, saved.request);
    expect(row.dose).toMatchObject({ title: "Drop follows rollout" });
    const other = breakdownExplanation();
    const [plain] = causeRows(other.result, undefined, other.request);
    expect(plain.dose).toBeNull();
  });
});

describe("daily shares and values", () => {
  it("reads only the hours with traffic on a day with gaps, not 24 made up", () => {
    // Traffic from 09:00 to 17:00 only: the ramp has a row for those hours.
    const busy = (date, share) => rampDay(date, share).slice(9, 18);
    const ramp = [
      ...busy("2026-11-25", 0.2),
      ...busy("2026-11-26", 0.5),
      ...busy("2026-11-27", 0.8),
    ];
    const model = modelOf(withRamp(ramp));
    expect(model.points.map((p) => p.t)).toEqual([
      day("2026-11-25"),
      day("2026-11-26"),
      day("2026-11-27"),
    ]);
    // The first day's nine hours before the change's first hour count as
    // without it; the quiet evening hours count as nothing.
    closeTo(
      model.points.map((p) => p.x),
      [0.1, 0.5, 0.8],
    );
  });

  it("reads a window that starts at noon from its own hours, and leaves out a day it holds only part of", () => {
    const noon = { start: "2026-11-25T12:00:00+00:00" };
    const ramp = [
      ...rampDay("2026-11-25", 0.6).slice(12),
      ...rampDay("2026-11-26", 0.3),
      ...rampDay("2026-11-27", 0.9),
      ...rampDay("2026-11-28", 0.45),
    ];
    // Hourly points from midnight: the morning is outside the window.
    const hourly = ["25", "26", "27"].flatMap((date, i) =>
      Array.from({ length: 24 }, (_, hour) => ({
        t: `2026-11-${date}T${String(hour).padStart(2, "0")}:00:00+00:00`,
        value: 80 - 5 * i,
        n: 10,
      })),
    );
    const byHour = modelOf(
      doseWith({
        ramp,
        points: hourly,
        window: { ...noon, bucket: "hour" },
      }),
    );
    expect(byHour.points[0].t).toBe(day("2026-11-25"));
    // The afternoon at 60%, not 30% over a day half outside the window.
    closeTo(
      byHour.points.map((p) => p.x),
      [0.6, 0.3, 0.9],
    );
    // A daily point holds the morning too: that day is left out.
    const byDay = modelOf(
      doseWith({ ramp, points: daily([80, 75, 70, 65]), window: noon }),
    );
    expect(byDay.points.map((p) => p.t)).toEqual([
      day("2026-11-26"),
      day("2026-11-27"),
      day("2026-11-28"),
    ]);
  });

  it("does not average hourly percentiles into a day, but reads a daily one", () => {
    const latency = metricOf("latency_p95");
    // Two hours a day, 100 calls at 10 ms and 100 at 1,000 ms: the day's p95
    // is 1,000 ms, and the hours' mean, 505 ms, is no percentile.
    const hourly = ["25", "26", "27"].flatMap((date) => [
      { t: `2026-11-${date}T09:00:00+00:00`, value: 10, n: 100 },
      { t: `2026-11-${date}T10:00:00+00:00`, value: 1000, n: 100 },
    ]);
    const byHour = doseWith({
      unit: "ms",
      metric: latency,
      points: hourly,
      window: { bucket: "hour" },
    });
    expect(modelOf(byHour)).toBeNull();
    const byDay = doseWith({
      unit: "ms",
      metric: latency,
      points: daily([1000, 1100, 1200]),
    });
    closeTo(
      modelOf(byDay).points.map((p) => p.y),
      [1000, 1100, 1200],
    );
  });

  it("reads a span count per hour on hourly buckets, as the waterfall does, and the day's total on daily ones", () => {
    const spans = metricOf("span_count");
    // 10 spans in one hour and 90 in the next is 50 an hour, never the 82 a
    // mean weighted by the counts themselves would give.
    const hourly = [
      ["25", 10, 90],
      ["26", 40, 120],
      ["27", 60, 160],
    ].flatMap(([date, first, second]) => [
      { t: `2026-11-${date}T09:00:00+00:00`, value: first, n: first },
      { t: `2026-11-${date}T10:00:00+00:00`, value: second, n: second },
    ]);
    const byHour = modelOf(
      doseWith({
        unit: "spans",
        metric: spans,
        points: hourly,
        window: { bucket: "hour" },
      }),
    );
    closeTo(
      byHour.points.map((p) => p.y),
      [50, 80, 110],
    );
    const byDay = modelOf(
      doseWith({
        unit: "spans",
        metric: spans,
        points: daily([2400, 3000, 3600]),
      }),
    );
    closeTo(
      byDay.points.map((p) => p.y),
      [2400, 3000, 3600],
    );
  });

  it("keeps a zero-dollar hour before the change in its day", () => {
    const cost = metricOf("cost");
    // Midnight before the change spent nothing; at 01:00 it ran at 60%.
    const ramp = [
      { t: "2026-11-25T01:00:00+00:00", share: 0.6 },
      { t: "2026-11-26T01:00:00+00:00", share: 0.5 },
      { t: "2026-11-27T01:00:00+00:00", share: 0.8 },
    ];
    const points = [
      { t: "2026-11-25T00:00:00+00:00", value: 0, n: 0 },
      { t: "2026-11-25T01:00:00+00:00", value: 2, n: 10 },
      // Nothing ran: no row in the ramp, so no share to read.
      { t: "2026-11-26T00:00:00+00:00", value: 0, n: 0 },
      { t: "2026-11-26T01:00:00+00:00", value: 1.5, n: 10 },
      { t: "2026-11-27T01:00:00+00:00", value: 2.4, n: 10 },
    ];
    const model = modelOf(
      doseWith({
        ramp,
        points,
        unit: "USD",
        metric: cost,
        window: { bucket: "hour" },
      }),
    );
    closeTo(
      model.points.map((p) => p.x),
      [0.3, 0.5, 0.8],
    );
    closeTo(
      model.points.map((p) => p.y),
      [1, 1.5, 2.4],
    );
  });

  it("picks three round ticks that cover the range", () => {
    expect(niceTicks(65, 94)).toEqual([60, 80, 100]);
    expect(niceTicks(55.6, 93.3)).toEqual([50, 75, 100]);
    expect(niceTicks(1.2, 1.9)).toEqual([1, 1.5, 2]);
  });
});

describe("The dose chart on the page", () => {
  const dose = () => screen.getByTestId("why-dose");

  it("shows in the opened cause row, with its title, slope and dots", async () => {
    await renderPage();
    expect(screen.queryByTestId("why-dose")).toBeNull();
    openCause();
    const body = screen.getByTestId("why-cause-body");
    expect(body).toContainElement(dose());
    expect(
      within(dose()).getByRole("heading", {
        level: 4,
        name: "Drop follows rollout",
      }),
    ).toBeInTheDocument();
    expect(within(dose()).getByTestId("why-dose-answer")).toHaveTextContent(
      /^Each 10% on v2\.4 · −2\.4 points$/,
    );
    // The x axis is each day's mean hourly rollout, said in the chart's
    // label and ⓘ; the line's ends are named on the chart instead.
    expect(within(dose()).queryByTestId("why-dose-x-caption")).toBeNull();
    expect(within(dose()).getByTestId("why-dose-end-end")).toHaveTextContent(
      /^All on v2\.4 67%$/,
    );
    expect(within(dose()).getAllByTestId("why-dose-dot")).toHaveLength(3);
    // Screen readers hear the days seen, and which ends are projections.
    expect(
      within(dose()).getByRole("img", {
        name:
          "Drop follows rollout: Each 10% on v2.4 · −2.4 points, mean hourly rollout · " +
          "3 days observed, 20% to 80% rollout; 0% to 20% and 80% to 100% " +
          "extrapolated · Not explained −1",
      }),
    ).toBeInTheDocument();
  });

  it("has three ticks on each axis", async () => {
    await renderPage();
    openCause();
    const ticks = (id) =>
      within(dose())
        .getAllByTestId(id)
        .map((tick) => tick.textContent);
    expect(ticks("why-dose-y-tick")).toEqual(["60%", "80%", "100%"]);
    expect(ticks("why-dose-x-tick")).toEqual(["0%", "50%", "100%"]);
  });

  it("writes ticks on a narrow range with the decimals that tell them apart", () => {
    // A constant 80% at three shares, with no bracket: ticks 0.1 apart.
    const model = modelOf(
      doseWith({
        points: daily([80, 80, 80]),
        result: { cause_event_id: null },
      }),
    );
    expect(model.bracket).toBeNull();
    renderDose(model);
    expect(
      screen.getAllByTestId("why-dose-y-tick").map((tick) => tick.textContent),
    ).toEqual(["79.9%", "80%", "80.1%"]);
  });

  it("labels the bracket with the waterfall's part not explained", async () => {
    await renderPage();
    openCause();
    // The number alone on the chart, as the design draws it; its name in
    // its tooltip.
    const label = within(dose()).getByTestId("why-dose-bracket-label");
    expect(label).toHaveTextContent(/^−1$/);
    fireEvent.mouseOver(label);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Not explained −1",
    );
    const bars = within(screen.getByTestId("why-waterfall"))
      .getAllByTestId("why-waterfall-value")
      .map((value) => value.textContent);
    expect(bars).toContain("−1");
    // On the 60–100 axis, from 91 up to Before at 92: 77.5% to 80% of the
    // 180px plot, 4.5px, with a pixel at the least, never the whole plot.
    const style = getComputedStyle(
      within(dose()).getByTestId("why-dose-bracket"),
    );
    expect(parseFloat(style.bottom)).toBeCloseTo(77.5, 6);
    expect(parseFloat(style.height)).toBeCloseTo(2.5, 6);
    expect((parseFloat(style.height) / 100) * 180).toBeCloseTo(4.5, 6);
    expect(style.minHeight).toBe("1px");
  });

  it("draws the line solid over the shares seen and dashed out to 0% and 100%", async () => {
    await renderPage();
    openCause();
    const solid = within(dose()).getByTestId("why-dose-fit");
    expect(Number(solid.getAttribute("x1"))).toBeCloseTo(20, 9);
    expect(Number(solid.getAttribute("x2"))).toBeCloseTo(80, 9);
    const out = within(dose()).getAllByTestId("why-dose-fit-out");
    expect(out).toHaveLength(2);
    out.forEach((line) =>
      expect(line).toHaveAttribute("stroke-dasharray", "4 4"),
    );
    // Out to 0% from the first share seen, and from the last out to 100%,
    // each meeting the solid line where it ends.
    const [left, right] = out;
    const at = (line, name) => Number(line.getAttribute(name));
    expect(at(left, "x1")).toBeCloseTo(0, 9);
    expect(at(left, "x2")).toBeCloseTo(20, 9);
    expect(at(right, "x1")).toBeCloseTo(80, 9);
    expect(at(right, "x2")).toBeCloseTo(100, 9);
    expect(at(left, "y2")).toBeCloseTo(at(solid, "y1"), 9);
    expect(at(right, "y1")).toBeCloseTo(at(solid, "y2"), 9);
  });

  it("keeps a fit that runs past 100% in view, and shades what a percentage cannot be", () => {
    // 100%, 100% and 10% at 20%, 50% and 80%: the fit, 145 − 150 × share,
    // is past 100% even at the 20% the first day ran at.
    const model = modelOf(
      doseWith({
        points: daily([100, 100, 10]),
        result: { cause_event_id: null },
      }),
    );
    expect(model.a).toBeCloseTo(145, 6);
    expect(model.b).toBeCloseTo(-150, 6);
    renderDose(model);
    const solid = screen.getByTestId("why-dose-fit");
    const lines = [solid, ...screen.getAllByTestId("why-dose-fit-out")];
    for (const line of lines) {
      for (const end of ["y1", "y2"]) {
        const y = Number(line.getAttribute(end));
        expect(y).toBeGreaterThanOrEqual(0);
        expect(y).toBeLessThanOrEqual(100);
      }
    }
    const bands = screen.getAllByTestId("why-dose-outside");
    expect(bands.map((band) => band.getAttribute("data-side"))).toEqual([
      "below",
      "above",
    ]);
    // The solid line starts inside the band above 100%.
    const above = bands[1];
    const top = Number(above.getAttribute("y"));
    const bottom = top + Number(above.getAttribute("height"));
    const start = Number(solid.getAttribute("y1"));
    expect(start).toBeGreaterThan(top);
    expect(start).toBeLessThan(bottom);
  });

  it("says the line is the fit, not that the days follow it", async () => {
    // 10%, 90% and 11%: the fit rises a little, but the days do not follow.
    const model = modelOf(doseWith({ points: daily([10, 90, 11]) }));
    expect(model.sign).toBe(1);
    // The days sit far from the line, so it is named as a fit only.
    expect(fitShare(model.points, model.a, model.b)).toBeLessThan(0.1);
    expect(model.title).toBe("Fitted line rises");
    renderDose(model);
    fireEvent.mouseOver(
      screen.getByRole("button", { name: "How to read this chart" }),
    );
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "The line is the straight fit through the dots: it rises as rollout grows.",
    );
    expect(tip).not.toHaveTextContent(/follow|sit higher/i);
  });

  it("colours a line that slopes the way of a change for the worse as a failure", async () => {
    await renderPage();
    openCause();
    expect(within(dose()).getByTestId("why-dose-fit")).toHaveAttribute(
      "stroke",
      light.palette.status.danger.solid,
    );
  });

  it("colours a line that slopes against a change for the worse as a success", async () => {
    const points = [
      ...DOSE_POINTS.slice(0, 2),
      { t: "2026-11-25T00:00:00+00:00", value: 71.8, n: 130 },
      { t: "2026-11-26T00:00:00+00:00", value: 79, n: 126 },
      { t: "2026-11-27T00:00:00+00:00", value: 86.2, n: 124 },
    ];
    // Without a same-days check the line is the fit through these days.
    await renderPage(
      doseExplanation({
        result: { series: { unit: "%", points }, comparisons: {} },
      }),
    );
    openCause();
    expect(within(dose()).getByRole("heading", { level: 4 })).toHaveTextContent(
      "Rise follows rollout",
    );
    expect(within(dose()).getByTestId("why-dose-fit")).toHaveAttribute(
      "stroke",
      light.palette.status.success.solid,
    );
  });

  it("opens a cause row that has only a dose chart to show", async () => {
    const { events } = doseExplanation().result;
    await renderPage(
      doseExplanation({
        result: {
          events: events.map((event) => ({ ...event, diff: null })),
        },
      }),
    );
    openCause();
    const body = screen.getByTestId("why-cause-body");
    expect(within(body).queryByTestId("why-prompt-diff")).toBeNull();
    expect(within(body).getByTestId("why-dose")).toBeInTheDocument();
  });

  it("is not shown with fewer than three days of rollout", async () => {
    await renderPage(breakdownExplanation());
    openCause();
    expect(screen.getByTestId("why-prompt-diff")).toBeInTheDocument();
    expect(screen.queryByTestId("why-dose")).toBeNull();
  });

  it("is not shown for a cause with no ramp", async () => {
    await renderPage(withRamp(null));
    openCause();
    expect(screen.queryByTestId("why-dose")).toBeNull();
  });
});

describe("The replay action", () => {
  function FakeReplay({ eventId }) {
    return (
      <button type="button" data-event={eventId}>
        Run replay
      </button>
    );
  }
  FakeReplay.propTypes = { eventId: PropTypes.string };

  // Removed after each test, so a failed one leaves no action behind.
  let unregister = () => {};
  afterEach(() => {
    act(() => unregister());
    unregister = () => {};
  });

  it("shows no replay button while none is registered", async () => {
    await renderPage();
    openCause();
    expect(
      within(screen.getByTestId("why-dose")).queryByRole("button", {
        name: "Run replay",
      }),
    ).toBeNull();
  });

  it("shows the registered replay on the title row, for this change", async () => {
    await renderPage();
    openCause();
    act(() => {
      // The same component twice: the older owner's cleanup, run first,
      // leaves the newer registration in place.
      const older = registerWhyAction(REPLAY_ACTION, FakeReplay);
      unregister = registerWhyAction(REPLAY_ACTION, FakeReplay);
      older();
    });
    const heading = within(screen.getByTestId("why-dose")).getByRole(
      "heading",
      { level: 4 },
    );
    const button = within(heading.parentElement).getByRole("button", {
      name: "Run replay",
    });
    expect(button).toHaveAttribute("data-event", PROMPT_EVENT);
    act(() => unregister());
    expect(screen.queryByRole("button", { name: "Run replay" })).toBeNull();
  });
});

describe("Word caps", () => {
  it("keeps the card within 22 words, its title within 6 and its answer within 10", async () => {
    await renderPage();
    openCause();
    const card = screen.getByTestId("why-dose");
    expect(wordsIn(card)).toBeLessThanOrEqual(22);
    const title = within(card).getByRole("heading", { level: 4 });
    expect(wordsIn(title)).toBeGreaterThan(0);
    expect(wordsIn(title)).toBeLessThanOrEqual(6);
    const answer = within(card).getByTestId("why-dose-answer");
    expect(wordsIn(answer)).toBeLessThanOrEqual(10);
  });

  it("keeps a flat latency chart with its bracket within 22 words", () => {
    const flat = modelOf(
      doseWith({
        unit: "ms",
        points: daily([1240, 1240, 1240]),
        result: {
          waterfall: [
            { kind: "anchor", label: "Before", value: 1200 },
            { ...PROMPT_WATERFALL[1], d: 40 },
            { kind: "rest", label: "Not explained", d: 5, leads: null },
            { kind: "anchor", label: "After", value: 1245 },
          ],
        },
      }),
    );
    expect(flat.title).toBe("Flat fitted line");
    expect(flat.bracket.text).toBe("+5 ms");
    renderDose(flat);
    expect(wordsIn(screen.getByTestId("why-dose"))).toBeLessThanOrEqual(22);
    // The unit is written once down the axis, not on every tick.
    const ticks = screen
      .getAllByTestId("why-dose-y-tick")
      .map((tick) => tick.textContent);
    expect(ticks.filter((text) => text.includes("ms"))).toHaveLength(1);
  });

  it("keeps the cause row at rest as it was", async () => {
    await renderPage();
    const row = screen.getByTestId("why-cause-row");
    expect(wordsIn(row)).toBeLessThanOrEqual(12);
  });
});

describe.each([
  ["light", light],
  ["dark", dark],
])("In %s mode", (_mode, theme) => {
  const model = modelOf(doseExplanation());
  const renderChart = (worse) =>
    render(
      <ThemeProvider theme={theme}>
        <DoseChart model={model} worse={worse} eventId={PROMPT_EVENT} />
      </ThemeProvider>,
    );

  it("draws the line in the failure colour for a change for the worse", () => {
    renderChart(true);
    const lines = [
      screen.getByTestId("why-dose-fit"),
      ...screen.getAllByTestId("why-dose-fit-out"),
    ];
    lines.forEach((line) =>
      expect(line).toHaveAttribute("stroke", theme.palette.status.danger.solid),
    );
  });

  it("draws the line in the success colour for a change for the better", () => {
    renderChart(false);
    const line = screen.getByTestId("why-dose-fit");
    expect(line).toHaveAttribute("stroke", theme.palette.status.success.solid);
    // The failure colour is the same in both modes; this one tells them apart.
    const other = theme === light ? dark : light;
    expect(line).not.toHaveAttribute(
      "stroke",
      other.palette.status.success.solid,
    );
  });

  it("keeps the dots, ticks and bracket neutral", () => {
    renderChart(true);
    screen.getAllByTestId("why-dose-dot").forEach((dot) =>
      expect(dot).toHaveStyle({
        backgroundColor: theme.palette.text.tertiary,
      }),
    );
    screen
      .getAllByTestId("why-dose-y-tick")
      .forEach((tick) =>
        expect(tick).toHaveStyle({ color: theme.palette.text.tertiary }),
      );
    expect(screen.getByTestId("why-dose-bracket-label")).toHaveStyle({
      color: theme.palette.text.secondary,
    });
  });
});
