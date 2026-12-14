import React, { useState } from "react";
import PropTypes from "prop-types";
import ReactApexChart from "react-apexcharts";
import { Box, Stack, Tooltip, Typography, useTheme } from "@mui/material";
import { chartAxisColors } from "src/theme/data-colors";
import ChangeMarkers from "./ChangeMarkers";
import {
  onDailyChart,
  releaseAnnotations,
  releasesText,
} from "./releaseMarkers";
import {
  COMPARE_AFTER_MS,
  changeOf,
  comparisonFor,
  dailyOnset,
  eventById,
  formatAmount,
  formatValue,
  formatWhen,
  leadEventId,
  rolloutFor,
  rolloutText,
  timeOf,
  unitOf,
} from "./whyApi";

// The hero chart. The metric over the window; from where it started to move,
// the change that leads forks off as two levels on the same days: the
// sessions that had it and the sessions that did not, each with a faint band
// for its likely range. A faint band under the plot marks the change's
// rollout, from its first hour to the hour it reached its peak share. With
// nothing that moved, the line sits in its normal range instead, named
// under the chart with the days it was read from, and the last day is a dot
// with its value.
//
// A daily series is drawn as steps: each day flat from its start to its end,
// so the line moves at the midnight between two days, and a day with no
// point (the day a comparison around a release leaves out) is a gap. The
// onset is drawn on the midnight the run's after days start at, the day
// Compare names, and so is the release the change shows from; the step
// into the first after day is at their line. Other releases stay at their
// own times.
//
// The two levels are the two groups' averages over the comparison window
// (from 3 days before the change to 7 days after the onset): the snapshot
// holds no per-hour split, so they are drawn flat from the onset to the end
// of that window.
//
// On a chart of an eval, each change to that eval (a new version or new
// settings) is a dashed break line, and a change marked as expected says so
// beside the onset.
//
// Series names can reach ApexCharts' tooltip as HTML, so they are fixed
// words; the end labels, the legend and the marker
// row render the change's own label as React text. Annotation labels are
// fixed words too, with at most a version number.
//
// Once the chart reports where its plot sits, "Before" and "After" sit either
// side of the onset where there is room, and a readout of the point under the
// pointer, or picked with the arrow keys, takes ApexCharts' tooltip's place.
// Levels that run to the plot's end are labelled there once the axis ends are
// known (their range and the days they average in the tooltip); until then,
// or when they end early, a legend under the chart names them.
//
// Under the plot, the changes near the onset get labelled dots (see
// ChangeMarkers), and the project's releases in view are dashed lines.

const isNumber = (value) => typeof value === "number" && Number.isFinite(value);

const HOUR_MS = 60 * 60 * 1000;

const LEAD_NAME = "This change";
const OTHERS = { prompt: "Other versions", model: "Other models" };
const NORMAL = "Normal range";
// A same-weekday range is read over this window, however many of those
// weekdays in it had data.
const WEEKDAY_WINDOW = "4-week range";
export const MARKED_NOTE = "Marked as expected";

/**
 * The measured eval's own changes inside `[from, to]`, oldest first:
 * `[{ t, label }]` from the snapshot's eval events for the eval config the
 * chart shows ("Eval v4" for a new version, "Eval settings" otherwise).
 * Empty for any other metric. The eval's name is project text, so only the
 * version number reaches the label.
 */
export function evalBreaks(result, metric, from, to) {
  if (metric?.type !== "eval_metric" || !metric?.id) return [];
  const configId = String(metric.id).toLowerCase();
  const events = Array.isArray(result?.events) ? result.events : [];
  // The snapshot keeps the eval's own changes over the whole chart apart from
  // the changes the run searched for a cause, which start a few days before
  // the onset. An older snapshot has only those.
  const saved = result?.eval_breaks;
  const own =
    Array.isArray(saved?.points) &&
    String(saved?.config_id ?? "").toLowerCase() === configId;
  const steps = own
    ? saved.points.map((point) => ({
        t: timeOf(point?.at),
        version: point?.version,
      }))
    : events
        .filter(
          (event) =>
            event?.kind === "eval" &&
            String(event?.diff?.config_id ?? "").toLowerCase() === configId,
        )
        .map((event) => ({ t: timeOf(event.at), version: event.diff.version }));
  return steps
    .filter((step) => step.t !== null && step.t >= from && step.t <= to)
    .sort((a, b) => a.t - b.t)
    .map((step) => ({
      t: step.t,
      label: Number.isInteger(step.version)
        ? `Eval v${step.version}`
        : "Eval settings",
    }));
}

// A level is one average over the compared days, never a value at a time.
const WINDOW_AVERAGE = "Compared days' average";
// Room right of the plot for the end labels, and their least gap, in px. The
// chart's box reaches 8px past the content on each side, so a label stays
// END_LABEL_GUTTER px short of the box's right edge.
export const END_LABEL_ROOM = 136;
const END_LABEL_GUTTER = 12;
const LABEL_GAP = 18;
// A release line this close to the onset (px) puts its label right of the
// line, clear of the onset's dashed line, and "After" gives way to it.
const RELEASE_ROOM = 80;
// The plot's width assumed until the chart reports it, in px.
const PLOT_WIDTH_GUESS = 720;
// The x-axis writes days as the rest of the page does: "Dec 7".
const AXIS_DATES = {
  year: "MMM d",
  month: "MMM d",
  day: "MMM d",
  hour: "HH:mm",
};

// The change's hourly share, oldest first.
function rampOf(ramp) {
  return (Array.isArray(ramp) ? ramp : [])
    .map((r) => ({ t: timeOf(r?.t), share: r?.share }))
    .filter((r) => r.t !== null && isNumber(r.share))
    .sort((a, b) => a.t - b.t);
}

const DAY_MS = 24 * HOUR_MS;
const WEEK_MS = 7 * DAY_MS;

/**
 * Daily points (`{ x, y }`, `x` the day's middle) as the line draws them:
 * each day its start and its end at its value, so the line is flat across
 * the day and moves at midnight. A whole day with no point between two
 * that have one is drawn as its start and end with no value, a gap, so the
 * line does not slope across a day nothing was read for. Every day is two
 * vertices, its start first.
 */
function dayPath(points, offset) {
  const path = [];
  points.forEach((p) => {
    const start = p.x - offset;
    const previous = path[path.length - 1];
    if (previous) {
      for (let day = previous.x; day + DAY_MS <= start; day += DAY_MS) {
        path.push({ x: day, y: null }, { x: day + DAY_MS, y: null });
      }
    }
    path.push({ x: start, y: p.y }, { x: start + DAY_MS, y: p.y });
  });
  return path;
}

/**
 * What the chart draws, from the snapshot, or null with no points:
 * `{ series, points, path, forkLines, onset, rollout, ramp, band, from, to }`,
 * where `from` and `to` are where the line starts and ends, `points` the
 * observations' `{ x, y }` (one a bucket, which the readout steps through),
 * `path` the overall line as drawn and `ramp` the change's hourly share. Every
 * series is `{ name, type: "line" | "rangeArea", role, data }`; `role` names
 * what it is (overall, with, without, withRange, withoutRange, normal). Each
 * fork line is `{ role, name, value, ci, from, to }`, its group's average
 * over the compared days, drawn flat from `from` to `to`; the side without
 * also has `baseline`, the project's level before the onset when that group
 * sits outside its likely range of it, else null. `band` is `{ lo, hi, at }`:
 * `at` is the last point's time for a range read at that point's weekday and
 * hour only, null for one that holds at every point.
 * The model also has `breaks` and `markedAt`: `breaks` are evalBreaks for
 * the request's `metric`; with `marked`, `markedAt` is where the note goes:
 * the onset, or else the change's time, and null when that is outside the
 * series. `ramp` is read only for an hourly `bucket`. With the normal range
 * drawn, `bandLabel` names its window and `lastPoint` ({ x, y }) is the last
 * observation where the line ends, shown as a labelled dot; otherwise they
 * are "" and null.
 * A daily point holds its whole UTC day: its `x` is the day's middle
 * (`offset`, half a day; 0 for any other bucket), and `path` draws the day
 * flat from its start to its end (dayPath), so the line steps at the
 * midnight between two days and runs from the first day's start to the last
 * day's end, where the last day's dot sits. The onset is drawn on the
 * midnight the after days start at (dailyOnset), the day Compare names, so
 * the step into the first after day is on its line. For any other bucket
 * `path` is `points`, and `from` and `to` are the first and last points.
 */
export function forkChartModel(
  result,
  { bucket = null, metric = null, marked = false } = {},
) {
  const daily = bucket === "day";
  const offset = daily ? DAY_MS / 2 : 0;
  const points = (
    Array.isArray(result?.series?.points) ? result.series.points : []
  )
    .map((p) => {
      const t = timeOf(p?.t);
      return { x: t === null ? null : t + offset, y: p?.value };
    })
    .filter((p) => p.x !== null && isNumber(p.y))
    .sort((a, b) => a.x - b.x);
  if (!points.length) return null;
  const last = points[points.length - 1].x;
  // Each day flat from its start to its end: the line moves at midnight.
  const path = daily ? dayPath(points, offset) : points;
  const from = path[0].x;
  const end = path[path.length - 1].x;
  // Ranges are drawn first, under the lines (ApexCharts' range combos also
  // expect them first).
  const ranges = [];
  const lines = [
    { name: "Overall", type: "line", role: "overall", data: path },
  ];
  const forkLines = [];
  const change = changeOf(result);
  const found = change ? timeOf(result.change.onset.t) : null;
  // A daily chart shows the change from the midnight its after days start
  // at, as the run split the days and Compare names them.
  const onset = daily && found !== null ? dailyOnset(result) : found;
  const leadId = leadEventId(result);
  const event = eventById(result, leadId);
  const cmp = comparisonFor(result, leadId);
  // The levels end where the comparison ended, not at the series' end.
  const compareEnd =
    onset === null ? null : Math.min(end, onset + COMPARE_AFTER_MS);
  if (onset !== null && cmp && end > onset) {
    const span = (value) => [
      { x: onset, y: value },
      { x: compareEnd, y: value },
    ];
    const rangeOf = (value, ci) => [
      { x: onset, y: [value - ci, value + ci] },
      { x: compareEnd, y: [value - ci, value + ci] },
    ];
    // The labels' name; the chart's series take the fixed LEAD_NAME.
    const name = event?.label || LEAD_NAME;
    const other = OTHERS[event?.kind] ?? "The rest";
    lines.push({
      name: LEAD_NAME,
      type: "line",
      role: "with",
      data: span(cmp.withValue),
    });
    lines.push({
      name: other,
      type: "line",
      role: "without",
      data: span(cmp.withoutValue),
    });
    if (cmp.withCi !== null) {
      ranges.push({
        name: `${LEAD_NAME} range`,
        type: "rangeArea",
        role: "withRange",
        data: rangeOf(cmp.withValue, cmp.withCi),
      });
    }
    if (cmp.withoutCi !== null) {
      ranges.push({
        name: `${other} range`,
        type: "rangeArea",
        role: "withoutRange",
        data: rangeOf(cmp.withoutValue, cmp.withoutCi),
      });
    }
    const level = { from: onset, to: compareEnd };
    forkLines.push(
      {
        role: "with",
        name,
        value: cmp.withValue,
        ci: cmp.withCi,
        ...level,
      },
      {
        role: "without",
        name: other,
        value: cmp.withoutValue,
        ci: cmp.withoutCi,
        ...level,
        // The snapshot has no earlier level of this group, so this is no
        // movement: the project's level before, beside the group's.
        baseline:
          isNumber(cmp.withoutCi) &&
          Math.abs(cmp.withoutValue - change.before) > cmp.withoutCi
            ? change.before
            : null,
      },
    );
  }
  let band = null;
  let bandLabel = "";
  let lastPoint = null;
  const normal = result?.change?.normal_band;
  if (!change && isNumber(normal?.lo) && isNumber(normal?.hi)) {
    // The same-weekday range is read for the last point's weekday and hour.
    const weekly = normal.method === "same_weekday_4w";
    band = { lo: normal.lo, hi: normal.hi, at: weekly ? last : null };
    bandLabel = weekly ? weekdayRange(last, bucket) : NORMAL;
    // The dot sits where the line ends: a daily line runs to its last
    // day's end.
    lastPoint = { x: end, y: points[points.length - 1].y };
    ranges.push({
      name: normal.method === "same_weekday_4w" ? "Final bucket range" : NORMAL,
      type: "rangeArea",
      role: "normal",
      data: path.map((p) => ({ x: p.x, y: [normal.lo, normal.hi] })),
    });
  }
  // The rollout: from the change's first hour to where it peaked, over the
  // same compared days as the levels. Its band is drawn only up to where
  // the line ends; one that starts after it is not drawn.
  const ramp = forkLines.length ? rolloutFor(result, leadId, end) : null;
  const rollout =
    ramp && ramp.from < end ? { ...ramp, to: Math.min(ramp.to, end) } : null;
  const breaks = evalBreaks(result, metric, from, end);
  // A note outside the series is left out, as breaks are.
  const at = marked ? onset ?? timeOf(event?.at) : null;
  const markedAt = at !== null && at >= from && at <= end ? at : null;
  return {
    series: [...ranges, ...lines],
    points,
    path,
    forkLines,
    onset,
    rollout,
    // A daily point holds a whole day; the ramp's shares are hours.
    ramp: forkLines.length && bucket === "hour" ? rampOf(event?.ramp) : [],
    band,
    from,
    to: end,
    breaks,
    markedAt,
    bandLabel,
    lastPoint,
    offset,
  };
}

/**
 * The chart's text alternative: what it shows, then the eval breaks and
 * the note it draws, in fixed words.
 */
export function chartLabel(model) {
  return [
    model?.forkLines?.length
      ? "The number over time, with the change that leads"
      : "The number over time",
    ...(model?.breaks ?? []).map((step) => `${step.label} break`),
    ...(isNumber(model?.markedAt) ? [MARKED_NOTE] : []),
  ].join(" · ");
}

/** The tooltip's time, "Nov 24, 22:00 UTC", or "" for one that is not. */
export function tooltipWhen(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : formatWhen(date.toISOString());
}

const WEEKDAYS = [
  "Sundays",
  "Mondays",
  "Tuesdays",
  "Wednesdays",
  "Thursdays",
  "Fridays",
  "Saturdays",
];

/**
 * The legend of a same-weekday normal range, shaded across the whole chart:
 * the last point's weekday it was read for, and its hour unless the points
 * are days, then the window it was read over, never a count of days.
 * "Mondays at 09:00 UTC · 4-week range".
 */
function weekdayRange(at, bucket = null) {
  const date = new Date(at);
  const hour = `${String(date.getUTCHours()).padStart(2, "0")}:00 UTC`;
  const day = WEEKDAYS[date.getUTCDay()];
  const reference = bucket === "day" ? day : `${day} at ${hour}`;
  return `${reference} · ${WEEKDAY_WINDOW}`;
}

// The index of the point nearest `t`.
function nearestIndex(points, t) {
  let lo = 0;
  let hi = points.length - 1;
  while (lo < hi) {
    const mid = Math.floor((lo + hi) / 2);
    if (points[mid].x < t) lo = mid + 1;
    else hi = mid;
  }
  return lo > 0 && t - points[lo - 1].x <= points[lo].x - t ? lo - 1 : lo;
}

// The change's share measured in the UTC hour that holds `t`, 0 included,
// or null when that hour has no row: a row is one hour's measurement, not a
// setting that lasts until the next one.
function shareAt(ramp, t) {
  const hour = Math.floor(t / HOUR_MS) * HOUR_MS;
  const row = ramp.find((r) => r.t >= hour && r.t < hour + HOUR_MS);
  return row ? row.share : null;
}

/**
 * The hover readout for the point nearest `t`, or null with none:
 * `{ t, when, side, rows }`. A daily point is drawn at its day's middle, so
 * the point nearest `t` is the day that holds it, and `when` is the day's
 * own start. `side` is "Before" or "After" the onset (null
 * with no onset), and each row is `{ key, label, text }`: the overall value
 * at that point, the normal range where it holds at that point, and the
 * change's share measured in that hour. The levels are averages over the
 * compared days, not values at a time, so they are not rows here.
 */
export function readoutAt(model, t, unit) {
  const points = Array.isArray(model?.points) ? model.points : [];
  if (!points.length || !isNumber(t)) return null;
  const point = points[nearestIndex(points, t)];
  const rows = [
    { key: "overall", label: "Overall", text: formatValue(point.y, unit) },
  ];
  // A same-weekday range holds only at the last point's weekday and hour.
  const at = model.band?.at;
  const held =
    !isNumber(at) || (point.x <= at && (at - point.x) % WEEK_MS === 0);
  if (model.band && held) {
    const lo = formatValue(model.band.lo, unit);
    const hi = formatValue(model.band.hi, unit);
    rows.push({ key: "normal", label: "Normal range", text: `${lo}–${hi}` });
  }
  const share = shareAt(model.ramp ?? [], point.x);
  if (share !== null) {
    rows.push({
      key: "share",
      label: "Share on the new setting",
      text: `${Math.round(share * 100)}%`,
    });
  }
  const side =
    model.onset === null || model.onset === undefined
      ? null
      : point.x < model.onset
        ? "Before"
        : "After";
  const when = tooltipWhen(point.x - (model.offset ?? 0));
  return { t: point.x, when, side, rows };
}

// One colour per role: the change that leads is the only coloured line.
function roleColor(theme, role, worse) {
  const hot =
    worse === false
      ? theme.palette.status.success.solid
      : worse === true
        ? theme.palette.status.danger.solid
        : theme.palette.text.primary;
  if (role === "with" || role === "withRange" || role === "movement")
    return hot;
  if (role === "without" || role === "withoutRange") {
    return theme.palette.text.secondary;
  }
  if (role === "recovery") return theme.palette.status.success.solid;
  if (role === "normal") return theme.palette.text.tertiary;
  return theme.palette.text.disabled;
}

// With no control cohort the answer is a measured shift, not a causal fork.
// Colour the actual observations from the change onward and retain the
// previous point as the shared endpoint of the two strokes. On a daily
// chart the colour starts at a day's start, so each day keeps one colour
// and the step at that midnight is the change's.
function observedSeries(model, recoveredAt) {
  const { path: drawn, onset, forkLines, series } = model;
  if (forkLines.length || onset === null || onset > model.to) return series;
  // A daily path holds each day's start, then its end.
  const firstFrom = (t) =>
    drawn.findIndex((p, i) => p.x >= t && (!model.offset || i % 2 === 0));
  const index = firstFrom(onset);
  if (index < 1) return series;
  const recovery = recoveredAt == null ? -1 : firstFrom(recoveredAt);
  const back = recovery > index;
  // Apex aligns line series by index. Shorter, offset arrays can make
  // the final path close down to the axis. Both strokes must share the
  // same time grid, with explicit gaps outside each observed interval.
  return [
    {
      ...series[0],
      data: drawn.map((point, i) =>
        i < index ? point : { ...point, y: null },
      ),
    },
    {
      name: "After change",
      role: "movement",
      type: "line",
      data: drawn.map((point, i) =>
        i >= index - 1 && (!back || i < recovery)
          ? point
          : { ...point, y: null },
      ),
    },
    ...(back
      ? [
          {
            name: "Recovery",
            role: "recovery",
            type: "line",
            data: drawn.map((point, i) =>
              i >= recovery - 1 ? point : { ...point, y: null },
            ),
          },
        ]
      : []),
  ];
}

/**
 * The time the stock tooltip names for the drawn vertex at `index`: on a
 * daily chart the start of the day it belongs to (each day is drawn as its
 * start and its end, and its end sits on the next day's midnight), else
 * `value` itself.
 */
export function drawnTime(model, value, index) {
  if (!model?.offset) return value;
  const start =
    Number.isInteger(index) && index >= 0
      ? model.path?.[index - (index % 2)]
      : null;
  return start ? start.x : value;
}

// Apex can otherwise give a 0 → 100% series a 200% axis. Use whole
// percentage ticks around all observations AND confidence bands. Never
// truncate data outside the usual range or force every rate to start at 0.
function percentScale(series) {
  let lo = Infinity;
  let hi = -Infinity;
  for (const line of series) {
    for (const { y } of line.data) {
      if (y == null) continue;
      const [low, high] = Array.isArray(y) ? y : [y, y];
      lo = Math.min(lo, low);
      hi = Math.max(hi, high);
    }
  }
  if (lo < 0 || hi > 100) return {};
  const step = [1, 2, 5, 10, 20, 25].find((size) => size * 4 >= hi - lo);
  const min = Math.max(0, Math.floor((lo - step / 2) / step) * step);
  const max = Math.min(100, Math.ceil((hi + step / 2) / step) * step);
  return { min, max, tickAmount: (max - min) / step };
}

/**
 * Where the plot sits in the chart's box, `{ left, width, bottom, outer }`
 * in px, from the chart's own layout; null when it does not say where
 * across. `bottom` (the plot's lower edge from the box's top) is null when
 * it does not say that, and `outer` (the whole box's width) undefined.
 */
export function plotBox(config) {
  const globals = config?.globals;
  const left = globals?.translateX;
  const width = globals?.gridWidth;
  if (!isNumber(left) || !isNumber(width) || width <= 0) return null;
  const top = globals.translateY;
  const height = globals.gridHeight;
  return {
    left,
    width,
    // The readout stays inside the whole box, labels' room included.
    outer:
      isNumber(globals.svgWidth) && globals.svgWidth > 0
        ? globals.svgWidth
        : undefined,
    bottom:
      isNumber(top) && isNumber(height) && height > 0 ? top + height : null,
  };
}

/**
 * Where the plot sits down the chart's box, `{ top, height }` in px, from
 * the chart's own layout; null when it does not say.
 */
export function plotRows(config) {
  const top = config?.globals?.translateY;
  const height = config?.globals?.gridHeight;
  if (!isNumber(top) || !isNumber(height) || height <= 0) return null;
  return { top, height };
}

/**
 * Where the plot sits down the chart's box and the values at its top and
 * bottom, `{ top, height, min, max }`, from the chart's own layout; null when
 * it does not say all of them.
 */
export function plotScale(config) {
  const globals = config?.globals;
  const top = globals?.translateY;
  const height = globals?.gridHeight;
  const min = isNumber(globals?.minYArr?.[0])
    ? globals.minYArr[0]
    : globals?.minY;
  const max = isNumber(globals?.maxYArr?.[0])
    ? globals.maxYArr[0]
    : globals?.maxY;
  if (![top, height, min, max].every(isNumber)) return null;
  if (height <= 0 || max <= min) return null;
  return { top, height, min, max };
}

// Also compares plotRows' `{ top, height }`, whose min and max are both unset.
const sameScale = (a, b) =>
  a === b ||
  (a !== null &&
    b !== null &&
    a.top === b.top &&
    a.height === b.height &&
    a.min === b.min &&
    a.max === b.max);

/**
 * The fork lines with `y`, the px down the chart's box of their level's
 * middle, pushed apart so no two labels are closer than `gap`.
 */
export function placeEndLabels(lines, scale, gap = LABEL_GAP) {
  if (!scale) return [];
  const span = scale.max - scale.min;
  const placed = lines
    .filter((line) => isNumber(line.value))
    .map((line) => ({
      ...line,
      y: scale.top + ((scale.max - line.value) / span) * scale.height,
    }))
    .sort((a, b) => a.y - b.y);
  for (let pass = 0; pass < 6; pass += 1) {
    let moved = false;
    for (let i = 1; i < placed.length; i += 1) {
      const dy = placed[i].y - placed[i - 1].y;
      if (dy < gap - 0.01) {
        const push = (gap - dy) / 2;
        placed[i - 1].y -= push;
        placed[i].y += push;
        moved = true;
      }
    }
    if (!moved) break;
  }
  return placed;
}

// One label's colour and weight: the change that leads in its line's
// colour, the side without in the muted one.
export function labelInk(theme, role, worse) {
  if (role !== "with") {
    return { color: theme.palette.text.secondary, weight: 500 };
  }
  const color =
    worse === false
      ? theme.palette.status.success.fg
      : worse === true
        ? theme.palette.status.danger.fg
        : theme.palette.text.primary;
  return { color, weight: 600 };
}

/**
 * A level's tooltip: its name, value and likely range, that it is the
 * average over the compared days, and for the side without, the project's
 * level before the onset when the group sits away from it ("Prompt v2.4 55%
 * ± 1.9 points · Compared days' average"). A unit written as a word is
 * written once: "1,260 ± 20 ms".
 */
function levelTip(line, unit) {
  const ranged = line.ci !== null;
  const value = formatValue(line.value, ranged && unit === "ms" ? "" : unit);
  const range = ranged ? ` ± ${formatAmount(line.ci, unit)}` : "";
  return [
    `${line.name} ${value}${range}`,
    WINDOW_AVERAGE,
    isNumber(line.baseline)
      ? `Project before: ${formatValue(line.baseline, unit)}`
      : null,
  ]
    .filter(Boolean)
    .join(" · ");
}

// The level labels in the room right of the plot. A long name is cut, never
// the value.
function EndLabels({ lines, plot, unit, worse }) {
  const theme = useTheme();
  return lines.map((line) => {
    const ink = labelInk(theme, line.role, worse);
    const value = formatValue(line.value, unit);
    const type = {
      color: ink.color,
      fontWeight: ink.weight,
      fontVariantNumeric: "tabular-nums",
    };
    return (
      <Stack
        key={line.role}
        direction="row"
        alignItems="center"
        gap={0.5}
        data-testid="why-fork-end-label"
        data-role={line.role}
        sx={{
          position: "absolute",
          left: plot.left + plot.width + 8,
          top: line.y,
          transform: "translateY(-50%)",
          maxWidth: END_LABEL_ROOM - 8 - END_LABEL_GUTTER,
        }}
      >
        <Tooltip title={levelTip(line, unit)} describeChild arrow>
          <Stack direction="row" gap={0.5} tabIndex={0} sx={{ minWidth: 0 }}>
            <Typography
              variant="s1"
              noWrap
              data-testid="why-fork-end-name"
              sx={{ ...type, minWidth: 0 }}
            >
              {line.name}
            </Typography>
            <Typography
              variant="s1"
              data-testid="why-fork-end-value"
              sx={{ ...type, flexShrink: 0, whiteSpace: "nowrap" }}
            >
              {value}
            </Typography>
          </Stack>
        </Tooltip>
      </Stack>
    );
  });
}

EndLabels.propTypes = {
  lines: PropTypes.array.isRequired,
  plot: PropTypes.object.isRequired,
  unit: PropTypes.string,
  worse: PropTypes.bool,
};

// The room "Before" and "After" each need on their side of the onset, their
// gaps from the plot's edge and the onset line included, in px.
const SIDE_ROOM = { before: 48, after: 40 };

/**
 * Whether a release line at `t` sits within RELEASE_ROOM px of the onset on
 * a plot `width` px wide (a guess until the chart reports it).
 */
function nearOnset(model, t, width = null) {
  const span = model?.to - model?.from;
  if (!isNumber(model?.onset) || !isNumber(t) || !(span > 0)) return false;
  const px = isNumber(width) && width > 0 ? width : PLOT_WIDTH_GUESS;
  return (Math.abs(t - model.onset) / span) * px < RELEASE_ROOM;
}

// "Before" and "After", above the plot either side of the onset. A label is
// left out when its side is too narrow for it, so the two never overlap, and
// "After" gives way to a release labelled beside the onset.
function SideLabels({ model, plot, scale, releases = NO_RELEASES }) {
  const frac = (model.onset - model.from) / (model.to - model.from);
  const x = plot.left + frac * plot.width;
  const sx = {
    position: "absolute",
    top: Math.max(0, scale.top - 18),
    color: "text.tertiary",
    pointerEvents: "none",
  };
  const fits = {
    before: x - plot.left >= SIDE_ROOM.before,
    after:
      plot.left + plot.width - x >= SIDE_ROOM.after &&
      !releases.some((release) => nearOnset(model, release.t, plot.width)),
  };
  return (
    <>
      {fits.before && (
        <Typography
          variant="s3"
          data-testid="why-fork-before"
          sx={{ ...sx, left: plot.left + 4 }}
        >
          Before
        </Typography>
      )}
      {fits.after && (
        <Typography
          variant="s3"
          data-testid="why-fork-after"
          sx={{ ...sx, left: x + 6 }}
        >
          After
        </Typography>
      )}
    </>
  );
}

SideLabels.propTypes = {
  model: PropTypes.object.isRequired,
  plot: PropTypes.object.isRequired,
  scale: PropTypes.object.isRequired,
  /** The release lines drawn, `{ t }` each. */
  releases: PropTypes.array,
};

// The readout card's width and its gap from the line, in px.
const READOUT_WIDTH = 184;
const READOUT_GAP = 12;

/**
 * Where the readout card goes for the line at `x`: `{ left, width }` in px.
 * It opens right of the line when it fits there inside the chart's box
 * (`plot.outer`, else the plot's own right edge), else left of it, and it is
 * kept inside the box either way.
 */
function readoutPlace(x, plot) {
  const room = plot.outer ?? plot.left + plot.width;
  const width = Math.min(READOUT_WIDTH, room);
  const right = x + READOUT_GAP;
  const left = right + width <= room ? right : x - READOUT_GAP - width;
  return { left: Math.min(Math.max(0, left), room - width), width };
}

// What a slider step says: the point's time and side, then each row.
const pointText = (readout) =>
  readout
    ? [
        readout.side ? `${readout.when}, ${readout.side}` : readout.when,
        ...readout.rows.map((row) => `${row.label} ${row.text}`),
      ].join(", ")
    : "No point picked: use the arrow keys";

// The hover readout over the plot. It keeps its own state, so moving the
// pointer does not draw the chart again.
function DayReadout({ model, plot, scale, unit, onInspect }) {
  const [at, setAt] = useState(null);
  const span = model.to - model.from;
  const xOf = (t) =>
    plot.left + (span > 0 ? ((t - model.from) / span) * plot.width : 0);
  // The pointer's time, snapped to the nearest point.
  const pointAt = (event) => {
    const rect = event.currentTarget.getBoundingClientRect();
    const clientX = event.touches?.[0]?.clientX ?? event.clientX;
    if (!isNumber(clientX)) return;
    const frac = (clientX - rect.left) / plot.width;
    const t = model.from + Math.min(1, Math.max(0, frac)) * span;
    return model.points[nearestIndex(model.points, t)].x;
  };
  const move = (event) => {
    const near = pointAt(event);
    if (!isNumber(near)) return;
    setAt((previous) => (previous === near ? previous : near));
  };
  const readout = at === null ? null : readoutAt(model, at, unit);
  const x = readout ? xOf(readout.t) : 0;
  // Right of the line where the card fits, else left, inside the chart.
  const place = readoutPlace(x, plot);
  // The same readout from the keyboard: the arrow keys step through the
  // points, Home and End go to the ends, and Escape closes it.
  const last = model.points.length - 1;
  const index = at === null ? -1 : nearestIndex(model.points, at);
  const keyDown = (event) => {
    const steps = {
      ArrowRight: index < 0 ? 0 : Math.min(index + 1, last),
      ArrowLeft: index < 0 ? last : Math.max(index - 1, 0),
      Home: 0,
      End: last,
    };
    if (onInspect && event.key === "Enter" && readout) {
      event.preventDefault();
      onInspect(readout.t);
      return;
    }
    if (event.key === "Escape") {
      setAt(null);
      return;
    }
    if (!Object.hasOwn(steps, event.key)) return;
    event.preventDefault();
    setAt(model.points[steps[event.key]].x);
  };
  const title = readout?.side
    ? `${readout.when} · ${readout.side}`
    : readout?.when;
  return (
    <>
      <Box
        role="slider"
        tabIndex={0}
        aria-label="Point on the chart"
        aria-orientation="horizontal"
        aria-valuemin={0}
        aria-valuemax={last}
        aria-valuenow={Math.max(index, 0)}
        aria-valuetext={pointText(readout)}
        data-testid="why-fork-hover"
        aria-description={
          onInspect
            ? "Select a point or press Enter to inspect the matching release below."
            : undefined
        }
        onClick={onInspect ? (event) => onInspect(pointAt(event)) : undefined}
        onKeyDown={keyDown}
        onBlur={() => setAt(null)}
        onMouseMove={move}
        onTouchStart={move}
        onTouchMove={move}
        onMouseLeave={() => setAt(null)}
        sx={{
          position: "absolute",
          left: plot.left,
          top: scale.top,
          width: plot.width,
          height: scale.height,
          touchAction: "pan-y",
          cursor: onInspect ? "pointer" : "crosshair",
        }}
      />
      {readout && (
        <>
          <Box
            aria-hidden
            sx={{
              position: "absolute",
              left: x,
              top: scale.top,
              height: scale.height,
              borderLeft: "1px solid",
              borderColor: "divider",
              pointerEvents: "none",
            }}
          />
          <Box
            data-testid="why-fork-readout"
            sx={{
              position: "absolute",
              top: scale.top,
              left: place.left,
              width: place.width,
              boxSizing: "border-box",
              px: 1.25,
              py: 1,
              bgcolor: "background.paper",
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              pointerEvents: "none",
              zIndex: 1,
            }}
          >
            <Typography
              variant="s3"
              component="div"
              sx={{ color: "text.secondary", mb: 0.5 }}
            >
              {title}
            </Typography>
            {readout.rows.map((row) => (
              <Stack
                key={row.key}
                direction="row"
                justifyContent="space-between"
                gap={2}
                data-testid="why-fork-readout-row"
                data-row={row.key}
              >
                <Typography
                  variant="s3"
                  noWrap
                  sx={{ color: "text.secondary", minWidth: 0 }}
                >
                  {row.label}
                </Typography>
                <Typography
                  variant="s3"
                  sx={{ fontWeight: 600, fontVariantNumeric: "tabular-nums" }}
                >
                  {row.text}
                </Typography>
              </Stack>
            ))}
          </Box>
        </>
      )}
    </>
  );
}

DayReadout.propTypes = {
  onInspect: PropTypes.func,
  model: PropTypes.object.isRequired,
  plot: PropTypes.object.isRequired,
  scale: PropTypes.object.isRequired,
  unit: PropTypes.string,
};

const NO_RELEASES = [];

// A small muted label on a vertical annotation line.
function lineLabel(theme, text, textAnchor, offsetX) {
  return {
    text,
    position: "top",
    orientation: "horizontal",
    textAnchor,
    offsetX,
    borderWidth: 0,
    style: {
      color: theme.palette.text.tertiary,
      background: "transparent",
      fontSize: "11px",
    },
  };
}

export default function ForkChart({
  result,
  bucket = null,
  worse = null,
  metric = null,
  marked = false,
  height = 252,
  transition = 0,
  onTransition,
  releases = NO_RELEASES,
}) {
  const theme = useTheme();
  // The marker row lines up with the plot once the chart has drawn.
  const [plot, setPlot] = useState(null);
  // Before/After and the readout also need where it sits down the box; the
  // end labels need its axis ends as well.
  const [rows, setRows] = useState(null);
  const [scale, setScale] = useState(null);
  const model = forkChartModel(result, { bucket, metric, marked });
  if (!model) return null;
  const recovered = result?.change_journey?.transitions?.[1];
  const recoveryAt = timeOf(recovered?.at);
  const canInspect =
    onTransition &&
    isNumber(recoveryAt) &&
    recoveryAt <= model.to &&
    recoveryAt > model.from;
  const inspect = canInspect
    ? (at) => {
        if (isNumber(at)) onTransition(at >= recoveryAt ? 1 : 0);
      }
    : undefined;
  const series = observedSeries(
    model,
    recovered?.kind === "recovery" ? timeOf(recovered.at) : null,
  );
  const unit = unitOf(result);
  const axis = chartAxisColors(theme);
  const ranges = series.some((s) => s.type === "rangeArea");
  // A layout that no longer says where the plot is clears the last one, so
  // nothing is drawn where the plot used to be.
  const measure = (chartContext, config) => {
    const box = plotBox(config);
    setPlot((previous) =>
      box !== null &&
      previous?.left === box.left &&
      previous?.width === box.width &&
      previous?.bottom === box.bottom &&
      previous?.outer === box.outer
        ? previous
        : box,
    );
    const where = plotRows(config);
    setRows((previous) => (sameScale(previous, where) ? previous : where));
    const next = plotScale(config);
    setScale((previous) => (sameScale(previous, next) ? previous : next));
  };
  const down = plot && rows ? rows : null;
  const placed = plot && scale ? scale : null;
  // Only levels that run to the plot's right end are labelled there; levels
  // that end earlier stay in the legend.
  const reaching =
    plot?.outer < theme.breakpoints.values.sm
      ? []
      : model.forkLines.filter((line) => line.to >= model.to);
  const endLabels = placed ? placeEndLabels(reaching, placed) : [];
  const sides =
    down &&
    model.onset !== null &&
    model.onset > model.from &&
    model.onset < model.to;
  const listed = Array.isArray(releases) ? releases : [];
  const daily = bucket === "day";
  const foundOnset = timeOf(result?.change?.onset?.t);
  // A daily chart draws the release the change shows from on the onset's
  // midnight, when that is inside the days it plots; every other release
  // stays at its own time.
  const dayOnset =
    daily &&
    model.onset !== null &&
    model.onset >= model.from &&
    model.onset < model.to
      ? model.onset
      : null;
  const drawnReleases = daily
    ? onDailyChart(listed, dayOnset, foundOnset)
    : listed;
  // A daily line ends at its last day's end, the next day's midnight: a
  // release from then on is after the days it plots.
  const shownReleases = drawnReleases.filter(
    (release) =>
      release.t >= model.from &&
      (daily ? release.t < model.to : release.t <= model.to),
  );
  // The marker row puts the cause's dot on the onset the chart draws, and
  // the dot of a release drawn there on its line too. The cause's dot moves
  // by itself and keeps its own time.
  const movedFrom = new Set(
    listed
      .filter((release, index) => drawnReleases[index]?.moved)
      .map((release) => release.t),
  );
  const savedEvents = Array.isArray(result?.events) ? result.events : [];
  const movesDot = (event) =>
    event?.kind === "agent" &&
    event.id !== result?.cause_event_id &&
    movedFrom.has(timeOf(event.at));
  const onsetMoved =
    model.onset !== null && foundOnset !== null && model.onset !== foundOnset;
  const dotsMoved = dayOnset !== null && savedEvents.some(movesDot);
  const markerResult =
    onsetMoved || dotsMoved
      ? {
          ...result,
          ...(onsetMoved && {
            change: {
              ...result.change,
              onset: {
                ...result.change.onset,
                t: new Date(model.onset).toISOString(),
              },
            },
          }),
          ...(dotsMoved && {
            events: savedEvents.map((event) =>
              movesDot(event)
                ? { ...event, at: new Date(dayOnset).toISOString() }
                : event,
            ),
          }),
        }
      : result;
  const options = {
    chart: {
      type: ranges ? "rangeArea" : "line",
      fontFamily: theme.typography.fontFamily,
      foreColor: axis.foreColor,
      animations: { enabled: false },
      toolbar: { show: false },
      zoom: { enabled: false },
      background: "transparent",
      events: { mounted: measure, updated: measure },
    },
    theme: { mode: theme.palette.mode },
    colors: series.map((s) => roleColor(theme, s.role, worse)),
    stroke: {
      curve: "straight",
      width: series.map((s) =>
        s.type === "rangeArea" ? 0 : s.role === "overall" ? 1.5 : 2,
      ),
      dashArray: series.map((s) => (s.role === "without" ? 4 : 0)),
    },
    // The ranges are the line's colour at 8%; the normal range a little more.
    fill: {
      opacity: series.map((s) =>
        s.role === "normal" ? 0.14 : s.type === "rangeArea" ? 0.08 : 1,
      ),
    },
    markers: { size: 0 },
    dataLabels: { enabled: false },
    legend: { show: false },
    grid: {
      borderColor: axis.gridColor,
      strokeDashArray: 3,
      // Room right of the plot for the levels' end labels.
      ...(reaching.length ? { padding: { right: END_LABEL_ROOM } } : {}),
    },
    xaxis: {
      type: "datetime",
      labels: {
        datetimeUTC: true,
        datetimeFormatter: AXIS_DATES,
        style: { fontSize: "11px", colors: theme.palette.text.tertiary },
      },
      axisBorder: { show: false },
      axisTicks: { show: false },
      tooltip: { enabled: false },
    },
    yaxis: {
      tickAmount: 4,
      ...(unit === "%" ? percentScale(series) : {}),
      labels: {
        formatter: (value) => formatValue(value, unit),
        style: { fontSize: "11px", colors: theme.palette.text.tertiary },
      },
    },
    // The readout (DayReadout) takes the stock tooltip's place once the
    // plot's place is known; until then, or if a layout stops saying it,
    // the stock tooltip stays.
    tooltip: {
      enabled: !down,
      // The overall line only: the levels are averages over the compared
      // days, not values at the hovered time.
      enabledOnSeries: series.flatMap((s, index) =>
        ["overall", "movement", "recovery"].includes(s.role) ? [index] : [],
      ),
      intersect: false,
      // A daily point is drawn across its day; the tooltip names the day.
      x: {
        formatter: (value, context) =>
          tooltipWhen(drawnTime(model, value, context?.dataPointIndex)),
      },
      y: { formatter: (value) => formatValue(value, unit) },
    },
    annotations: {
      xaxis: [
        ...(model.onset !== null
          ? [
              {
                x: model.onset,
                borderColor: theme.palette.text.secondary,
                strokeDashArray: 3,
              },
            ]
          : []),
        ...(model.rollout
          ? [
              {
                x: model.rollout.from,
                x2: model.rollout.to,
                fillColor: theme.palette.text.disabled,
                opacity: 0.08,
                borderColor: "transparent",
                // Right of the band's start and lifted off the axis, so
                // neither the onset's line nor a day's tick runs through it.
                label: {
                  text: rolloutText(model.rollout.share),
                  position: "bottom",
                  orientation: "horizontal",
                  textAnchor: "start",
                  offsetX: 6,
                  offsetY: -4,
                  borderWidth: 0,
                  style: {
                    color: theme.palette.text.tertiary,
                    background: "transparent",
                    fontSize: "11px",
                  },
                },
              },
            ]
          : []),
        ...releaseAnnotations(shownReleases, theme).map((drawn) => {
          // A release beside the onset is labelled right of its line, where
          // "After" would sit, clear of the onset's dashed line.
          const line = nearOnset(model, drawn.x, plot?.width)
            ? {
                ...drawn,
                label: { ...drawn.label, textAnchor: "start", offsetX: 6 },
              }
            : drawn;
          if (!canInspect) return line;
          const active = (line.x >= recoveryAt ? 1 : 0) === transition;
          const color = active
            ? theme.palette.text.primary
            : theme.palette.text.secondary;
          return {
            ...line,
            borderColor: color,
            label: {
              ...line.label,
              offsetY: -4,
              style: {
                ...line.label.style,
                color,
                background: theme.palette.background.paper,
                fontWeight: active ? 600 : 400,
              },
            },
          };
        }),
        // The eval's own changes: labels to the right of their lines.
        ...model.breaks.map((step) => ({
          x: step.t,
          borderColor: theme.palette.text.tertiary,
          strokeDashArray: 2,
          label: lineLabel(theme, step.label, "start", 4),
        })),
        // The note sits to the left of the onset, clear of those labels;
        // the onset's own line is already drawn.
        ...(model.markedAt !== null
          ? [
              {
                x: model.markedAt,
                borderColor:
                  model.markedAt === model.onset
                    ? "transparent"
                    : theme.palette.text.secondary,
                strokeDashArray: 3,
                label: lineLabel(theme, MARKED_NOTE, "end", -4),
              },
            ]
          : []),
      ],
      // The last day, as a dot with its value.
      points: model.lastPoint
        ? [
            {
              x: model.lastPoint.x,
              y: model.lastPoint.y,
              marker: {
                size: 5,
                fillColor: theme.palette.text.primary,
                strokeColor: theme.palette.background.paper,
                strokeWidth: 2,
              },
              label: {
                text: formatValue(model.lastPoint.y, unit),
                borderWidth: 0,
                offsetY: -4,
                style: {
                  color: theme.palette.text.primary,
                  background: "transparent",
                  fontSize: "11px",
                },
              },
            },
          ]
        : [],
    },
  };
  // The chart's text says what it shows; while the normal range is drawn it
  // says that range's name, then the last day's time and value.
  let described = chartLabel(model);
  if (model.lastPoint) {
    // The dot is at the line's end; its time is the last point's own, a
    // day by its start.
    const lastAt = model.points[model.points.length - 1].x - model.offset;
    const endDay = tooltipWhen(lastAt);
    const endText = `${endDay}: ${formatValue(model.lastPoint.y, unit)}`;
    described = `${model.bandLabel}. ${endText}`;
  }
  return (
    <Box>
      {/* The chart and the marker row share one box, so the main marker's
          dashed line can run up to the plot. */}
      <Box sx={{ position: "relative", mx: -1 }}>
        <Box
          role="img"
          aria-label={[described, releasesText(shownReleases)]
            .filter(Boolean)
            .join(". ")}
          sx={{ minWidth: 0 }}
        >
          <ReactApexChart
            type={options.chart.type}
            height={height}
            options={options}
            series={series.map(({ name, type, data }) => ({
              name,
              type,
              data,
            }))}
          />
        </Box>
        {sides && !canInspect && (
          <SideLabels
            model={model}
            plot={plot}
            scale={down}
            releases={shownReleases}
          />
        )}
        {down && (
          <DayReadout
            onInspect={inspect}
            model={model}
            plot={plot}
            scale={down}
            unit={unit}
          />
        )}
        {placed && (
          <EndLabels lines={endLabels} plot={plot} unit={unit} worse={worse} />
        )}
        <ChangeMarkers
          result={markerResult}
          from={model.from}
          to={model.to}
          plot={plot}
        />
      </Box>
      {/* Until the end labels can be placed, the legend names the levels. */}
      {model.forkLines.length > 0 && !endLabels.length && (
        <Stack
          direction="row"
          flexWrap="wrap"
          sx={{ columnGap: 2, rowGap: 0.5, pl: 5 }}
          data-testid="why-fork-legend"
        >
          {model.forkLines.map((line) => (
            <Stack
              key={line.role}
              direction="row"
              alignItems="center"
              gap={0.75}
            >
              <Box
                aria-hidden
                sx={{
                  width: 12,
                  height: 2,
                  bgcolor: roleColor(theme, line.role, worse),
                }}
              />
              <Typography variant="s1" sx={{ color: "text.secondary" }}>
                {line.name}
              </Typography>
              <Tooltip title={levelTip(line, unit)} describeChild arrow>
                <Typography
                  variant="s1"
                  tabIndex={0}
                  data-testid="why-fork-legend-value"
                  sx={{
                    fontWeight: 600,
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {formatValue(line.value, unit)}
                </Typography>
              </Tooltip>
            </Stack>
          ))}
        </Stack>
      )}
      {model.bandLabel && (
        <Stack
          direction="row"
          alignItems="center"
          gap={0.75}
          sx={{ pl: 5 }}
          data-testid="why-band-legend"
        >
          <Box
            aria-hidden
            sx={{
              width: 12,
              height: 8,
              bgcolor: roleColor(theme, "normal", worse),
              opacity: 0.3,
            }}
          />
          <Typography variant="s1" sx={{ color: "text.secondary" }}>
            {model.bandLabel}
          </Typography>
        </Stack>
      )}
    </Box>
  );
}

ForkChart.propTypes = {
  transition: PropTypes.number,
  onTransition: PropTypes.func,
  /** The explanation's snapshot (`result`). */
  result: PropTypes.object,
  /** The series' bucket from the request ("hour" or "day"). */
  bucket: PropTypes.string,
  /** true for a change for the worse, false for the better, null if neither. */
  worse: PropTypes.bool,
  /** The request's metric; an eval's own changes draw as breaks. */
  metric: PropTypes.object,
  /** Whether the change is marked as expected. */
  marked: PropTypes.bool,
  height: PropTypes.number,
  /** The project's releases, from useReleaseMarkers. */
  releases: PropTypes.arrayOf(
    PropTypes.shape({ name: PropTypes.string, t: PropTypes.number }),
  ),
};
