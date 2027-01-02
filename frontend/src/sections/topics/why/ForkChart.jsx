import React, { useState } from "react";
import PropTypes from "prop-types";
import ReactApexChart from "react-apexcharts";
import { Box, Stack, Tooltip, Typography, useTheme } from "@mui/material";
import { chartAxisColors } from "src/theme/data-colors";
import ChangeMarkers from "./ChangeMarkers";
import {
  onDailyChart,
  releaseAnnotations,
  releaseLabel,
  releasesText,
} from "./releaseMarkers";
import {
  COMPARE_AFTER_MS,
  FEW_ROWS,
  changeOf,
  comparesStretches,
  comparisonFor,
  dailyOnset,
  eventById,
  formatAmount,
  formatValue,
  formatWhen,
  groupNameOf,
  heldRange,
  isThinDay,
  leadEventId,
  mixLevelDigits,
  mixModel,
  rangeText,
  resultGroups,
  rolloutFor,
  rolloutText,
  stateWord,
  stripSources,
  timeOf,
  unitOf,
} from "./whyApi";

// The line without the change moved too when, the same way as the number,
// it moved past its own likely range, at least this share of the change,
// and at least DRIFT_POINTS points for a rate or DRIFT_SHARE of the level
// before for anything else: something both groups share moved. The
// project's level before is that group's own only when every session
// before was without the change: when the change landed in the onset's own
// hour or day, or the one before it. Otherwise nothing is flagged.
const DRIFT_PART = 0.15;
const DRIFT_POINTS = 3;
const DRIFT_SHARE = 0.05;

/**
 * Whether the line without the change also moved, as the design flags it
 * on its end label: `{ glyph, tip }` ("↓", "The rest also fell, 92% → 80%:
 * something both groups share moved, which is the part not explained. Not
 * checked: refund_lookup slower, Nov 25."), or null. The open leads are the
 * waterfall's, with their lanes' words.
 */
function sharedDrift(result, line, landedNear) {
  const change = changeOf(result);
  if (
    !landedNear ||
    !change ||
    !isNumber(line?.value) ||
    line.role !== "without"
  ) {
    return null;
  }
  const moved = line.value - change.before;
  const unit = unitOf(result);
  const big =
    unit === "%"
      ? Math.abs(moved) >= DRIFT_POINTS
      : change.before !== 0 && Math.abs(moved / change.before) >= DRIFT_SHARE;
  if (
    moved * change.delta <= 0 ||
    Math.abs(moved / change.delta) < DRIFT_PART ||
    !big ||
    (isNumber(line.ci) && Math.abs(moved) <= line.ci)
  ) {
    return null;
  }
  const way = moved < 0 ? "fell" : "rose";
  const levels = `${formatValue(change.before, unit)} → ${formatValue(line.value, unit)}`;
  let tip = `${line.name} also ${way}, ${levels}: something both groups share moved, which is the part not explained.`;
  const steps = Array.isArray(result?.waterfall) ? result.waterfall : [];
  const leads = steps.find((step) => step?.kind === "rest")?.leads;
  const open = Array.isArray(leads?.sources) ? leads.sources : [];
  const rows = stripSources(result).filter((row) => open.includes(row.lane));
  const words = rows.map((row) => row.word).filter(Boolean);
  const said = stateWord(
    leads?.state,
    rows.every((row) => row.eventId !== null),
  );
  if (words.length && said) tip += ` ${said}: ${words.join("; ")}.`;
  return { glyph: moved < 0 ? "↓" : "↑", tip };
}

// The hero chart. The metric over the window; from where it started to move,
// the change that leads forks off as two lines over the same days: the
// sessions that had it, in the change's colour, and the sessions that did
// not, muted, each with a faint band for its likely range. A faint band
// under the plot marks the change's rollout, from its first hour to the hour
// it reached its peak share. With nothing that moved, the line sits in its
// normal range instead, named under the chart with the days it was read
// from, and the last day is a dot with its value.
//
// A daily series is drawn as steps: each day flat from its start to its end,
// so the line moves at the midnight between two days, and a day with no
// point (the day a comparison around a release leaves out) is a gap. The
// onset is drawn on the midnight the run's after days start at, the day
// Compare names, and so is the release the change shows from; the step
// into the first after day is at their line. Other releases stay at their
// own times.
//
// The two lines are each group's value on each UTC day the comparison read
// (the snapshot's `daily` on each side). Both branch off the overall line's
// last point before the change, and after it the overall line gives way to
// them on the days they have, coming back after their last day. On a daily
// chart they step at midnight as the overall line does; on an hourly chart
// each of their days is a day-long step from the change's hour. Each band
// follows its line with the comparison's own half-width. A snapshot without
// both groups' days (one saved before they were kept, or a comparison with
// one group only) draws the two groups' averages over the comparison window
// instead (from 3 days before the change to 7 days after the onset), flat
// from the onset to the end of that window, the group without dashed.
//
// On a chart of an eval, each change to that eval (a new version or new
// settings) is a dashed break line, and a change marked as expected says so
// beside the onset.
//
// Series names can reach ApexCharts' tooltip as HTML, so they are fixed
// words, and so are the readout's rows for the two groups; the end labels,
// the legend and the marker row render the change's own label as React
// text. Annotation labels are fixed words too, with at most a version
// number.
//
// Once the chart reports where its plot sits, "Before" and "After" sit either
// side of the onset where there is room, and a readout of the point under the
// pointer, or picked with the arrow keys, takes ApexCharts' tooltip's place.
// Lines that run to the plot's end are labelled there, at their last value,
// once the axis ends are known; the label's number is the group's average
// over the compared days, whichever way the line is drawn (its range and
// the days it averages in the tooltip). Until then, or for a line that ends
// early, a legend under the chart names them.
//
// Under the plot, the changes near the onset get labelled dots (see
// ChangeMarkers), and the project's releases in view are dashed lines.

const isNumber = (value) => typeof value === "number" && Number.isFinite(value);

const HOUR_MS = 60 * 60 * 1000;

const LEAD_NAME = "This change";
// The side without the change, named for its lane as the design names it:
// a prompt version's are the earlier versions, a release's the releases
// before it, as its paired bars' tooltip and the tool proof name them.
const OTHERS = {
  prompt: "Earlier versions",
  model: "Other models",
  agent: "Earlier releases",
};
const NORMAL = "Normal range";
// A same-weekday range is read over this window, however many of those
// weekdays in it had data.
const WEEKDAY_WINDOW = "4-week range";
// eslint-disable-next-line react-refresh/only-export-components
export const MARKED_NOTE = "Marked as expected";

/**
 * The measured eval's own changes inside `[from, to]`, oldest first:
 * `[{ t, label }]` from the snapshot's eval events for the eval config the
 * chart shows ("Eval v4" for a new version, "Eval settings" otherwise).
 * Empty for any other metric. The eval's name is project text, so only the
 * version number reaches the label.
 */
// eslint-disable-next-line react-refresh/only-export-components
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

// A label's number is its group's average over the compared days, never one
// day's value, even where the line draws each day.
const WINDOW_AVERAGE = "Compared days' average";
// Room right of the plot for the end labels, and their least gap, in px. The
// chart's box reaches 8px past the content on each side, so a label stays
// END_LABEL_GUTTER px short of the box's right edge. The room holds a
// two-word name and its value ("Same requests 73.2%") without cutting it.
// eslint-disable-next-line react-refresh/only-export-components
export const END_LABEL_ROOM = 160;
// The room without them, as the chart library leaves it. It is always set:
// an update that leaves it out keeps the room of the draw before, and a
// narrow page's chart, whose levels go to the legend, stays at half its width.
// eslint-disable-next-line react-refresh/only-export-components
export const PLOT_END_ROOM = 10;
const END_LABEL_GUTTER = 12;
const LABEL_GAP = 18;
// A release line this close to the onset (px) puts its label on the side of
// the line that is clear of the onset's dashed line (releaseSide).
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

// The days between two that are set against each other, in the chart's words.
const NOT_COMPARED = "Not compared";

// Where the earlier of two stretches of days ends, when that is before the
// later one starts: a day against the same day last week leaves the days
// between out of both. Null for any other question. A stretch's own end is
// its last second.
function beforeEndOf(result) {
  if (!comparesStretches(result)) return null;
  const end = timeOf(result.change.segments[0].end);
  const start = timeOf(result.change.onset?.t);
  if (end === null || start === null) return null;
  return start - end > HOUR_MS ? end + 1000 : null;
}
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
 * One group's own days from its side of the comparison (`side.daily`),
 * oldest first: `{ x, y }`, `x` the start of the UTC day the point holds
 * and `y` its value. Points with no time or no finite value are left out;
 * a side with no days (a snapshot saved before they were kept) gives [].
 */
// eslint-disable-next-line react-refresh/only-export-components
export function cohortDays(side) {
  return (Array.isArray(side?.daily) ? side.daily : [])
    .map((point) => {
      const t = timeOf(point?.t);
      return {
        x: t === null ? null : Math.floor(t / DAY_MS) * DAY_MS,
        y: point?.value,
      };
    })
    .filter((point) => point.x !== null && isNumber(point.y))
    .sort((a, b) => a.x - b.x);
}

/**
 * The change's share of each day's traces, from both groups' own days:
 * `with / (with + without)` by the day's start. A day either group lacks
 * is left out, so a day before the change, or one a group had too few
 * traces on, has no share.
 */
function dayShares(comparison) {
  const counts = (side) => {
    const byDay = new Map();
    (Array.isArray(side?.daily) ? side.daily : []).forEach((point) => {
      const t = timeOf(point?.t);
      if (t !== null && isNumber(point?.n)) {
        byDay.set(Math.floor(t / DAY_MS) * DAY_MS, point.n);
      }
    });
    return byDay;
  };
  const got = counts(comparison?.with);
  const other = counts(comparison?.without);
  const shares = new Map();
  got.forEach((n, day) => {
    const rest = other.get(day);
    if (isNumber(rest) && n + rest > 0) shares.set(day, n / (n + rest));
  });
  return shares;
}

/**
 * Both groups' days on the overall line's grid (`path`), or null when
 * either group has no day after the onset on the chart: no days saved, one
 * group's only, or only days before the change or past the line's end.
 *
 * A vertex is after the change when its day starts at the onset or later on
 * a daily chart (`daily`), else when it is at the onset or later. Its day
 * is the one it draws on a daily chart, the end of a day included, else the
 * UTC day that holds it. A group keeps only the days some vertex after the
 * change holds.
 *
 * `{ overall, with, without }`: `overall` is the overall line with no value
 * where either group has the vertex's day after the change. Each group is
 * `{ data, after, byDay, last }`: `data` holds the group's value at each
 * vertex after the change whose day it has, and the overall line's last
 * point before the change when the group has the first after vertex's day,
 * so both lines branch off it; every other vertex has no value. `after` is
 * its vertices with a value after the change, `byDay` its value by the
 * day's start, and `last` its last vertex with a value.
 */
function cohortGrid(path, daily, onset, comparison) {
  const dayOf = (i) =>
    daily ? path[i - (i % 2)].x : Math.floor(path[i].x / DAY_MS) * DAY_MS;
  const isAfter = (i) => (daily ? dayOf(i) : path[i].x) >= onset;
  const shown = new Set();
  path.forEach((point, i) => {
    if (isAfter(i)) shown.add(dayOf(i));
  });
  const daysOf = (side) =>
    new Map(
      cohortDays(side)
        .filter((point) => shown.has(point.x))
        .map((point) => [point.x, point.y]),
    );
  const byDay = {
    with: daysOf(comparison?.with),
    without: daysOf(comparison?.without),
  };
  if (!byDay.with.size || !byDay.without.size) return null;
  const first = path.findIndex((point, i) => isAfter(i));
  const anchor = first > 0 && isNumber(path[first - 1].y) ? first - 1 : -1;
  const group = (days) => {
    const branches = days.has(dayOf(first));
    const data = path.map((point, i) => {
      if (i === anchor && branches) return { x: point.x, y: point.y };
      const day = dayOf(i);
      return {
        x: point.x,
        y: isAfter(i) && days.has(day) ? days.get(day) : null,
      };
    });
    const after = data.filter((point, i) => isAfter(i) && point.y !== null);
    return { data, after, byDay: days, last: after[after.length - 1] };
  };
  return {
    overall: path.map((point, i) =>
      isAfter(i) && (byDay.with.has(dayOf(i)) || byDay.without.has(dayOf(i)))
        ? { ...point, y: null }
        : point,
    ),
    with: group(byDay.with),
    without: group(byDay.without),
  };
}

/**
 * What the chart draws, from the snapshot, or null with no points:
 * `{ series, points, path, forkLines, cohorts, onset, rollout, ramp, band,
 * from, to }`, where `from` and `to` are where the line starts and ends,
 * `points` the observations' `{ x, y }` (one a bucket, which the readout
 * steps through), `path` the overall line's vertices and `ramp` the
 * change's hourly share. Every series is `{ name, type: "line" |
 * "rangeArea", role, data }`; `role` names what it is (overall, with,
 * without, withRange, withoutRange, normal).
 * When the lead's comparison has both groups' days after the onset on the
 * chart (cohortGrid), each group's line is its value on each of those days
 * on the overall line's grid, branching off the overall line's last point
 * before the change, and the overall line has no value on the days they
 * hold; each range is `{ x, y: [lo, hi] }` at the group's vertices after
 * the change, its value ± the comparison's half-width. `cohorts` is then
 * `[{ role, name, byDay }]`, each group's fixed series word and its value by
 * the day's start, which the readout reads. Otherwise `cohorts` is null and
 * each group is drawn flat at its average from the onset to where the
 * comparison ended, as are its ranges. Each fork line is `{ role, name,
 * value, ci, from, to }`: `value` is its group's average over the compared
 * days, and the line runs from `from` to `to`; a line drawn day by day also
 * has `at`, its value at `to`, where its end label goes. The side without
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
// eslint-disable-next-line react-refresh/only-export-components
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
      const thin = daily && isThinDay(p, unitOf(result));
      return {
        x: t === null ? null : t + offset,
        y: p?.value,
        ...(thin && { thin, n: p.n }),
      };
    })
    .filter((p) => p.x !== null && isNumber(p.y))
    .sort((a, b) => a.x - b.x);
  if (!points.length) return null;
  // A rate's day of a few sessions is a mark of its own, not a step of the
  // line: one session would swing it to 0% or 100%.
  const thinDays = points.filter((p) => p.thin);
  const settled = points.filter((p) => !p.thin);
  const last = (settled[settled.length - 1] ?? points[points.length - 1]).x;
  // Each day flat from its start to its end: the line moves at midnight.
  const path = daily
    ? dayPath(
        points.map((p) => (p.thin ? { ...p, y: null } : p)),
        offset,
      )
    : points;
  const from = path[0].x;
  const end = path[path.length - 1].x;
  // Ranges are drawn first, under the lines (ApexCharts' range combos also
  // expect them first).
  const ranges = [];
  // A group comparison's line is the group asked about ("Spanish"), read
  // over the same days as the other: its onset is only where the window's
  // points start, so the chart has none, and nothing reads Before or After.
  const sameDays = resultGroups(result);
  const overallName = groupName(sameDays?.a) || "Overall";
  const lines = [
    { name: overallName, type: "line", role: "overall", data: path },
  ];
  const forkLines = [];
  const change = changeOf(result);
  const found = change && !sameDays ? timeOf(result.change.onset.t) : null;
  // A daily chart shows the change from the midnight its after days start
  // at, as the run split the days and Compare names them.
  const onset = daily && found !== null ? dailyOnset(result) : found;
  const leadId = leadEventId(result);
  const event = eventById(result, leadId);
  const cmp = comparisonFor(result, leadId);
  // The levels end where the comparison ended, not at the series' end.
  const compareEnd =
    onset === null ? null : Math.min(end, onset + COMPARE_AFTER_MS);
  // Each group's own days, when the snapshot has both groups' after the
  // onset on the chart; else the flat levels below.
  const grid =
    onset !== null && cmp && end > onset
      ? cohortGrid(path, daily, onset, result?.comparisons?.[leadId])
      : null;
  let cohorts = null;
  if (grid) {
    // The labels' name; the chart's series and the readout take the fixed
    // words.
    const name = groupNameOf(event) || LEAD_NAME;
    const other = OTHERS[event?.kind] ?? "The rest";
    // The overall line gives way to the groups on the days they hold.
    lines[0] = { ...lines[0], data: grid.overall };
    const groups = [
      {
        word: LEAD_NAME,
        line: { role: "with", name, value: cmp.withValue, ci: cmp.withCi },
      },
      {
        word: other,
        line: {
          role: "without",
          name: other,
          value: cmp.withoutValue,
          ci: cmp.withoutCi,
          // The snapshot has no earlier level of this group, so this is no
          // movement: the project's level before, beside the group's.
          baseline:
            isNumber(cmp.withoutCi) &&
            Math.abs(cmp.withoutValue - change.before) > cmp.withoutCi
              ? change.before
              : null,
        },
      },
    ];
    cohorts = groups.map(({ word, line }) => {
      const drawn = grid[line.role];
      lines.push({
        name: word,
        type: "line",
        role: line.role,
        data: drawn.data,
      });
      if (line.ci !== null) {
        // The band follows the day's value with the comparison's own
        // half-width.
        ranges.push({
          name: `${word} range`,
          type: "rangeArea",
          role: `${line.role}Range`,
          data: drawn.after.map((point) => ({
            x: point.x,
            y: [point.y - line.ci, point.y + line.ci],
          })),
        });
      }
      forkLines.push({
        ...line,
        from: onset,
        to: drawn.last.x,
        at: drawn.last.y,
      });
      // The readout names each group as its end label does ("Prompt v2.4").
      return { role: line.role, name: line.name, byDay: drawn.byDay };
    });
  } else if (onset !== null && cmp && end > onset) {
    const span = (value) => [
      { x: onset, y: value },
      { x: compareEnd, y: value },
    ];
    const rangeOf = (value, ci) => [
      { x: onset, y: [value - ci, value + ci] },
      { x: compareEnd, y: [value - ci, value + ci] },
    ];
    // The labels' name; the chart's series take the fixed LEAD_NAME.
    const name = groupNameOf(event) || LEAD_NAME;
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
  // The line without the change that moved too carries the flag, when the
  // change landed no earlier than the bucket before the onset's.
  const step = daily ? DAY_MS : HOUR_MS;
  const landed = timeOf(event?.at);
  const landedNear =
    found !== null &&
    landed !== null &&
    landed >= Math.floor(found / step) * step - step;
  forkLines.forEach((line, index) => {
    const drift = sharedDrift(result, line, landedNear);
    if (drift) forkLines[index] = { ...line, drift };
  });
  let band = null;
  let bandLabel = "";
  let lastPoint = null;
  const saved = result?.change?.normal_band;
  if (!change && isNumber(saved?.lo) && isNumber(saved?.hi)) {
    // Held to what the unit can read: a count never below zero.
    const normal = {
      ...saved,
      ...heldRange(
        saved.lo,
        saved.hi,
        unitOf(result),
        points.map((p) => p.y),
      ),
    };
    // The same-weekday range is read for the last point's weekday and hour.
    const weekly = normal.method === "same_weekday_4w";
    band = { lo: normal.lo, hi: normal.hi, at: weekly ? last : null };
    bandLabel = weekly ? weekdayRange(last, bucket) : NORMAL;
    // The dot sits where the line ends: a daily line runs to its last
    // day's end.
    const at = settled[settled.length - 1];
    lastPoint = at ? { x: at.x + offset, y: at.y } : null;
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
  // A users verdict's what-if, dashed across the days after the change:
  // the number had last week's kinds of requests come in.
  const whatIf = mixModel(result)?.counterfactual ?? null;
  // It is written at the decimals its waterfall writes the rate with.
  const counterfactual =
    isNumber(whatIf) && onset !== null && onset < end && !forkLines.length
      ? { value: whatIf, from: onset, to: end, digits: mixLevelDigits(result) }
      : null;
  // A group comparison with no change to fork on labels the group asked
  // about at its level over the same days ("Spanish 76%"), beside the other
  // group's ("English 76%"), so both lines are named at the plot's end.
  const groupLevel =
    sameDays && !forkLines.length && isNumber(sameDays.a?.level)
      ? { value: sameDays.a.level, name: overallName, from, to: end }
      : null;
  return {
    series: [...ranges, ...lines],
    points,
    path,
    forkLines,
    cohorts,
    onset,
    beforeEnd: beforeEndOf(result),
    counterfactual,
    overallName,
    groupLevel,
    reference: referenceOf(result, path, offset),
    rollout,
    // A daily point holds a whole day; the ramp's shares are hours.
    ramp: forkLines.length && bucket === "hour" ? rampOf(event?.ramp) : [],
    // A day's share is read from both groups' traces that day instead.
    dayShares:
      forkLines.length && daily
        ? dayShares(result?.comparisons?.[leadId])
        : new Map(),
    band,
    from,
    to: end,
    breaks,
    markedAt,
    bandLabel,
    // Why there is no range to set a number that held against.
    noRange: !change && result?.change?.wide === true,
    lastPoint,
    offset,
    thinDays,
    // The change was read from every day's rows together, as no day of it
    // holds enough to be read by itself.
    pooled: Boolean(change) && result?.change?.pooled === true,
    rowsWord: metric?.type === "topic_measure" ? metric.unit || "sessions" : "",
  };
}

// "1 session", "3 traces", or "2 readings" for a number that names none.
function rowsText(n, word) {
  const many = word || "readings";
  return `${n} ${n === 1 ? many.replace(/s$/, "") : many}`;
}

/**
 * The chart's text alternative: what it shows, then the eval breaks and
 * the note it draws, in fixed words.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function chartLabel(model) {
  return [
    model?.forkLines?.length
      ? "The number over time, with the change that leads"
      : "The number over time",
    ...(model?.counterfactual
      ? ["with what it would be had last week's kinds of requests come in"]
      : []),
    ...(model?.reference
      ? [`against ${model.reference.name}, the other group`]
      : []),
    ...(model?.breaks ?? []).map((step) => `${step.label} break`),
    ...(isNumber(model?.markedAt) ? [MARKED_NOTE] : []),
  ].join(" · ");
}

/** The tooltip's time, "Nov 24, 22:00 UTC", or "" for one that is not. */
// eslint-disable-next-line react-refresh/only-export-components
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
 * own start. `side` is "Before" or "After" the onset, or "Not compared" for
 * the days between two that are set against each other (null
 * with no onset, as on a group comparison), and each row is `{ key, label,
 * text }`: the overall value at that point, named by the group asked about
 * on a group comparison ("Spanish"); the other group's own value in that
 * bucket (`model.reference`), where it has one; after the change, where the
 * chart draws the groups' own
 * days (`model.cohorts`), each group's value on the UTC day that holds the
 * point, keyed by its role and named by its fixed series word, with "(day)"
 * added when the chart's points are not days; the normal range where it
 * holds at that point; a users verdict's what-if after the change ("If
 * requests matched last week"); and the change's share measured in that
 * hour. The
 * groups' averages over the compared days are not values at a time, so
 * they are never rows here, and a chart of flat levels has no group rows.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function readoutAt(model, t, unit) {
  const points = Array.isArray(model?.points) ? model.points : [];
  if (!points.length || !isNumber(t)) return null;
  const point = points[nearestIndex(points, t)];
  const rows = [
    {
      key: "overall",
      label: model.overallName || "Overall",
      text: formatValue(point.y, unit),
    },
  ];
  if (point.thin) {
    rows.push({
      key: "thin",
      label: model.pooled ? "Read with the other days" : "Too few to read",
      text: rowsText(point.n, model.rowsWord),
    });
  }
  const offset = model.offset ?? 0;
  // A group comparison's other group, its own value in the same bucket.
  const other = model.reference?.byTime?.get(point.x - offset);
  if (isNumber(other)) {
    rows.push({
      key: "reference",
      label: model.reference.name,
      text: formatValue(other, unit),
    });
  }
  const cohorts = Array.isArray(model.cohorts) ? model.cohorts : [];
  if (cohorts.length && isNumber(model.onset)) {
    // A daily point is its own day; any other point reads the UTC day that
    // holds it.
    const day = offset
      ? point.x - offset
      : Math.floor(point.x / DAY_MS) * DAY_MS;
    const after = offset ? day >= model.onset : point.x >= model.onset;
    cohorts.forEach((cohort) => {
      if (!after || !cohort.byDay.has(day)) return;
      rows.push({
        key: cohort.role,
        label: offset ? cohort.name : `${cohort.name} (day)`,
        text: formatValue(cohort.byDay.get(day), unit),
      });
    });
  }
  // A same-weekday range holds only at the last point's weekday and hour.
  const at = model.band?.at;
  const held =
    !isNumber(at) || (point.x <= at && (at - point.x) % WEEK_MS === 0);
  if (model.band && held) {
    const text = rangeText(model.band.lo, model.band.hi, unit);
    rows.push({ key: "normal", label: "Normal range", text });
  }
  // A users verdict's what-if, on the days after the change it is drawn on,
  // as the design's readout names it.
  const whatIf = model.counterfactual;
  if (whatIf && point.x >= whatIf.from && point.x <= whatIf.to) {
    rows.push({
      key: "counterfactual",
      label: "If requests matched last week",
      text: formatValue(whatIf.value, unit, whatIf.digits ?? null),
    });
  }
  // An hourly chart reads the ramp's hour; a daily one the day's traces.
  let share = shareAt(model.ramp ?? [], point.x);
  if (share === null && offset && model.dayShares instanceof Map) {
    share = model.dayShares.get(point.x - offset) ?? null;
  }
  if (share !== null) {
    rows.push({
      key: "share",
      label: "Share on the new setting",
      text: `${Math.round(share * 100)}%`,
    });
  }
  let side = null;
  if (isNumber(model.onset)) {
    side = point.x < model.onset ? "Before" : "After";
    const left = isNumber(model.beforeEnd) && point.x < model.onset;
    if (left && point.x - offset >= model.beforeEnd) side = NOT_COMPARED;
  }
  // A daily point is a whole day: its day alone, with no time of day.
  const when = offset
    ? tooltipWhen(point.x - offset).split(",")[0]
    : tooltipWhen(point.x);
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
  if (role === "without" || role === "withoutRange" || role === "reference") {
    return theme.palette.text.secondary;
  }
  if (role === "recovery") return theme.palette.status.success.solid;
  if (
    role === "normal" ||
    role === "counterfactual" ||
    role === RULER_ROLES.NEW
  ) {
    return theme.palette.text.tertiary;
  }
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

// eslint-disable-next-line react-refresh/only-export-components
export const COUNTERFACTUAL_NAME = "Same requests";

/**
 * The what-if as a labelled level: "Same requests 73.2%", its tooltip
 * "73.2% if requests matched last week", at its own `digits` when it has
 * them (mixLevelDigits).
 */
// eslint-disable-next-line react-refresh/only-export-components
export function counterfactualLevel(what, unit) {
  const digits = what.digits ?? null;
  const value = formatValue(what.value, unit, digits);
  return {
    role: "counterfactual",
    name: COUNTERFACTUAL_NAME,
    value: what.value,
    digits,
    ci: null,
    from: what.from,
    to: what.to,
    tip: `${value} if requests matched last week`,
  };
}

/**
 * `series` with the users verdict's what-if (model.counterfactual) as one
 * more line: flat at its value from the onset to the line's end, on the
 * same time grid as the others (Apex aligns line series by index), empty
 * before. `series` unchanged without one.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function withCounterfactual(series, model) {
  const what = model?.counterfactual;
  if (!what) return series;
  return [
    ...series,
    {
      name: COUNTERFACTUAL_NAME,
      role: "counterfactual",
      type: "line",
      data: model.path.map((point) =>
        point.x >= what.from
          ? { x: point.x, y: what.value }
          : { ...point, y: null },
      ),
    },
  ];
}

// A group's name as the result keeps it ("Spanish"), or "" with none.
function groupName(group) {
  const value = group?.value;
  if (value === null || value === undefined) return "";
  return String(value).trim();
}

/**
 * A group comparison's other group as a reference line, named by the group
 * ("English"), as the design draws the group the line is held against:
 * `{ value, name, from, to, data, byTime }`. `data` is its own points on
 * the chart's time grid (`path`, a daily one holding each day's start and
 * end), null where it has none, and `byTime` its value by bucket start;
 * a snapshot that kept only its level draws it flat at that level. `from`
 * and `to` are the grid's ends. Null for any other explanation.
 */
function referenceOf(result, path, offset) {
  const saved = result?.series?.reference;
  const name = typeof saved?.label === "string" ? saved.label.trim() : "";
  if (!name || !isNumber(saved?.level) || !path.length) return null;
  const byTime = new Map();
  (Array.isArray(saved.points) ? saved.points : []).forEach((point) => {
    const t = timeOf(point?.t);
    if (t !== null && isNumber(point?.value)) byTime.set(t, point.value);
  });
  // A daily grid holds each day's start, then its end.
  const bucketAt = (point, i) =>
    offset && i % 2 === 1 ? point.x - DAY_MS : point.x;
  const data = byTime.size
    ? path.map((point, i) => ({
        x: point.x,
        y: byTime.get(bucketAt(point, i)) ?? null,
      }))
    : path.map((point) => ({ x: point.x, y: saved.level }));
  return {
    value: saved.level,
    name,
    from: path[0].x,
    to: path[path.length - 1].x,
    data,
    byTime,
  };
}

/**
 * The reference line's level label, "English 90%", its tooltip saying it
 * is the other group over the same days.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function referenceLevel(reference, unit) {
  const value = formatValue(reference.value, unit);
  return {
    role: "reference",
    name: reference.name,
    value: reference.value,
    ci: null,
    from: reference.from,
    to: reference.to,
    tip: `${reference.name} ${value} · the other group, same days`,
  };
}

/**
 * The group asked about as a level label, "Spanish 76%" (model.groupLevel),
 * its tooltip saying it is that group over the same days as the other.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function groupLevelOf(group, unit) {
  const value = formatValue(group.value, unit);
  return {
    role: "overall",
    name: group.name,
    value: group.value,
    ci: null,
    from: group.from,
    to: group.to,
    tip: `${group.name} ${value} · the group asked about, same days`,
  };
}

/**
 * `series` with a group comparison's reference line (model.reference) as
 * one more line, the other group's own points on the same time grid as the
 * others; `series` unchanged without one.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function withReference(series, model) {
  const reference = model?.reference;
  if (!reference) return series;
  return [
    ...series,
    {
      name: reference.name,
      role: "reference",
      type: "line",
      data: reference.data,
    },
  ];
}

// A re-score's two rulers: the same sessions scored by the version before
// and the version after the eval's change.
// eslint-disable-next-line react-refresh/only-export-components
export const RULER_ROLES = Object.freeze({
  OLD: "rulerOld",
  NEW: "rulerNew",
  // The new version's ruler while the original scores are shown.
  NEW_ORIGINAL: "rulerNewOriginal",
});

const utcDay = (t) => Math.floor(t / DAY_MS) * DAY_MS;

/**
 * `series` with a re-score's two rulers (rescoreModel's `rulers`, one
 * `{ t, old, new }` per UTC day) as two more lines on the same time grid
 * (Apex aligns line series by index): each drawn point takes the score its
 * UTC day's sessions got from that version, and none on a day no session
 * was re-scored. `series` unchanged without two days of rulers.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function withRulers(series, model, rescored) {
  const days = Array.isArray(rescored?.rulers) ? rescored.rulers : [];
  const path = model?.path ?? [];
  if (days.length < 2 || !path.length) return series;
  const byDay = new Map();
  days.forEach((day) => {
    const t = timeOf(day.t);
    if (t !== null) byDay.set(utcDay(t), day);
  });
  // A daily chart draws each day as its start and its end.
  const line = (key) =>
    path.map((point, i) => {
      const start = model.offset ? path[i - (i % 2)].x : point.x;
      const day = byDay.get(utcDay(start));
      return { x: point.x, y: day ? day[key] : null };
    });
  return [
    ...series,
    {
      name: rescored.old,
      role: RULER_ROLES.OLD,
      type: "line",
      data: line("old"),
    },
    // The new version's ruler is the number re-scored, so it is drawn solid
    // and named so, as the design redraws it; with the original scores shown
    // (the menu's re-score toggled off) it is a faint dashed ruler again.
    rescored.original
      ? {
          name: rescored.new,
          role: RULER_ROLES.NEW_ORIGINAL,
          type: "line",
          data: line("new"),
        }
      : {
          name: `${rescored.new} (re-scored)`,
          role: RULER_ROLES.NEW,
          type: "line",
          data: line("new"),
        },
  ];
}

const isRuler = (role) => Object.values(RULER_ROLES).includes(role);
// Lines drawn thinner than the change's own, and lines always dashed: the
// old version's ruler, and the new one's while the original scores show,
// never the re-scored one.
const thinLine = (role) =>
  role === "overall" ||
  role === "counterfactual" ||
  role === "reference" ||
  isRuler(role);
const dashedLine = (role) =>
  role === "counterfactual" ||
  role === "reference" ||
  role === RULER_ROLES.OLD ||
  role === RULER_ROLES.NEW_ORIGINAL;

// The lines that draw what the chart reported, before and after the change.
const REPORTED_ROLES = ["overall", "movement"];

// A series' stroke: none for a range, thinner for the context lines.
function lineWidth(s) {
  if (s.type === "rangeArea") return 0;
  return thinLine(s.role) ? 1.5 : 2;
}

/**
 * The time the stock tooltip names for the drawn vertex at `index`: on a
 * daily chart the start of the day it belongs to (each day is drawn as its
 * start and its end, and its end sits on the next day's midnight), else
 * `value` itself.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function drawnTime(model, value, index) {
  if (!model?.offset) return value;
  const start =
    Number.isInteger(index) && index >= 0
      ? model.path?.[index - (index % 2)]
      : null;
  return start ? start.x : value;
}

// A rate is never below 0% or above 100%: a band (value ± its range) that
// reaches past either is drawn to it, so the axis never runs to 200%.
const RATE_FLOOR = 0;
const RATE_CEILING = 100;
const heldRate = (y) =>
  y == null ? y : Math.min(RATE_CEILING, Math.max(RATE_FLOOR, y));

/** `series` with every value and band of a rate held to 0–100%. */
// eslint-disable-next-line react-refresh/only-export-components
export function heldRateSeries(series, unit) {
  if (unit !== "%" || !Array.isArray(series)) return series;
  return series.map((line) => ({
    ...line,
    data: (line.data ?? []).map((point) =>
      point?.y == null
        ? point
        : {
            ...point,
            y: Array.isArray(point.y)
              ? point.y.map(heldRate)
              : heldRate(point.y),
          },
    ),
  }));
}

// Apex can otherwise give a 0 → 100% series a 200% axis. Use whole
// percentage ticks around all observations AND confidence bands, held to
// 0–100%. Never force every rate to start at 0.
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
  if (!Number.isFinite(lo) || !Number.isFinite(hi)) return {};
  lo = Math.max(RATE_FLOOR, lo);
  hi = Math.min(RATE_CEILING, hi);
  const step = [1, 2, 5, 10, 20, 25].find((size) => size * 4 >= hi - lo);
  const min = Math.max(0, Math.floor((lo - step / 2) / step) * step);
  const max = Math.min(100, Math.ceil((hi + step / 2) / step) * step);
  return { min, max, tickAmount: (max - min) / step };
}

// The fewest decimals that write `n` whole: 0 for 25, 4 for 0.0025.
const decimalsOf = (n) => {
  for (let d = 0; d < 12; d += 1) {
    const scaled = n * 10 ** d;
    if (Math.abs(Math.round(scaled) - scaled) < 1e-6) return d;
  }
  return 12;
};

/**
 * Any other unit's axis (a cost, a latency, a count): `{ min, max,
 * tickAmount, digits }`, ticks a step of 1, 2, 2.5 or 5 at the size the
 * values span apart, around every point and band of every line, never below
 * zero for values that are not; `digits` the decimals the step needs, so no
 * two ticks read alike. Left to itself, the chart scaled a mix of ranged
 * areas and lines from the days before only: a cost that rose from $0.049
 * to $0.061 ran off an axis that stopped at $0.049, its ticks all "$0.049"
 * or "$0.048". Empty with no value.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function valueScale(series) {
  let lo = Infinity;
  let hi = -Infinity;
  for (const line of series ?? []) {
    for (const { y } of line?.data ?? []) {
      if (y == null) continue;
      const [low, high] = Array.isArray(y) ? y : [y, y];
      if (isNumber(low)) lo = Math.min(lo, low);
      if (isNumber(high)) hi = Math.max(hi, high);
    }
  }
  if (!Number.isFinite(lo) || !Number.isFinite(hi)) return {};
  // A flat line still gets an axis around it.
  const span = hi > lo ? hi - lo : Math.abs(hi) || 1;
  const raw = span / 4;
  const size = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * size).find((s) => s >= raw);
  const digits = decimalsOf(step);
  const round = (n) => Number(n.toFixed(digits));
  let min = Math.floor(lo / step) * step;
  if (lo >= 0) min = Math.max(0, min);
  let max = Math.ceil(hi / step) * step;
  if (max <= min) max = min + step;
  min = round(min);
  max = round(max);
  return {
    min,
    max,
    tickAmount: Math.max(1, Math.round((max - min) / step)),
    digits,
  };
}

/**
 * Where the plot sits in the chart's box, `{ left, width, bottom, outer }`
 * in px, from the chart's own layout; null when it does not say where
 * across. `bottom` (the plot's lower edge from the box's top) is null when
 * it does not say that, and `outer` (the whole box's width) undefined.
 */
// eslint-disable-next-line react-refresh/only-export-components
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
// eslint-disable-next-line react-refresh/only-export-components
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
// eslint-disable-next-line react-refresh/only-export-components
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
 * The fork lines with `y`, the px down the chart's box of where each line
 * ends: its last day's value (`at`) for a line drawn day by day, else its
 * level. Labels are pushed apart so no two are closer than `gap`.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function placeEndLabels(lines, scale, gap = LABEL_GAP) {
  if (!scale) return [];
  const span = scale.max - scale.min;
  const placed = lines
    .filter((line) => isNumber(line.value))
    .map((line) => {
      const end = isNumber(line.at) ? line.at : line.value;
      return {
        ...line,
        y: scale.top + ((scale.max - end) / span) * scale.height,
      };
    })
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
// colour, the side without in the muted one, and the group asked about in
// the main ink, as the design labels the number's own line.
// eslint-disable-next-line react-refresh/only-export-components
export function labelInk(theme, role, worse) {
  if (role === "overall") {
    return { color: theme.palette.text.primary, weight: 600 };
  }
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
  // The what-if says what it is instead.
  if (line.tip) return line.tip;
  const ranged = line.ci !== null;
  const value = formatValue(line.value, ranged && unit === "ms" ? "" : unit);
  const range = ranged ? ` ± ${formatAmount(line.ci, unit)}` : "";
  const level = [
    `${line.name} ${value}${range}`,
    WINDOW_AVERAGE,
    isNumber(line.baseline)
      ? `Project before: ${formatValue(line.baseline, unit)}`
      : null,
  ]
    .filter(Boolean)
    .join(" · ");
  // A line without the change that moved too says so, and names the leads.
  return line.drift ? `${level}. ${line.drift.tip}` : level;
}

// The level labels in the room right of the plot. A long name is cut, never
// the value. A line without the change that moved too ends with ↓ or ↑.
function EndLabels({ lines, plot, unit, worse }) {
  const theme = useTheme();
  return lines.map((line) => {
    const ink = labelInk(theme, line.role, worse);
    const level = formatValue(line.value, unit, line.digits ?? null);
    const value = line.drift ? `${level} ${line.drift.glyph}` : level;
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

// The room "Before" and "After" each need on their side of the onset, and
// "Not compared" between the two, their gaps from the plot's edge and the
// onset line included, in px.
const SIDE_ROOM = { before: 48, between: 88, after: 40 };

// About how wide a character of a release's label is, and the space between
// it and the line it is beside, in px.
const RELEASE_CHAR = 5.5;
const RELEASE_GAP = 6;

/**
 * Which side of its line a release within RELEASE_ROOM px of the onset is
 * labelled on, on a plot `width` px wide (a guess until the chart reports
 * it): "left" for one before the onset, whose line would else run through
 * the label, "right" for one on or after it, or with no room on its left.
 * Null for a release away from the onset, labelled over its line.
 */
function releaseSide(model, release, width = null) {
  const span = model?.to - model?.from;
  if (!isNumber(model?.onset) || !isNumber(release?.t) || !(span > 0)) {
    return null;
  }
  const px = isNumber(width) && width > 0 ? width : PLOT_WIDTH_GUESS;
  const before = ((model.onset - release.t) / span) * px;
  if (Math.abs(before) >= RELEASE_ROOM) return null;
  const room = ((release.t - model.from) / span) * px - SIDE_ROOM.before;
  const label = RELEASE_GAP + releaseLabel(release).length * RELEASE_CHAR;
  return before > RELEASE_GAP && label <= room ? "left" : "right";
}

/**
 * Whether a release's label fits in the chart's box: right of its line when
 * it is labelled `beside` it there, else half of it on either side. True
 * until the chart reports its box.
 */
function releaseLabelFits(model, drawn, plot, beside) {
  const span = model.to - model.from;
  if (!isNumber(plot?.outer) || !(span > 0)) return true;
  const x = plot.left + ((drawn.x - model.from) / span) * plot.width;
  const width = drawn.label.text.length * RELEASE_CHAR;
  return beside
    ? x + RELEASE_GAP + width <= plot.outer
    : width / 2 <= Math.min(x, plot.outer - x);
}

// The room the "Marked as expected" note (drawn left of its line) and an
// eval break's label (drawn right of its line, "Eval v4") need side by side,
// in px at the chart's 11px type.
const MARKED_NOTE_ROOM = 170;
// How far a crowded note drops: one line of 11px type.
// eslint-disable-next-line react-refresh/only-export-components
export const MARKED_NOTE_DROP = 14;

/**
 * Whether the "Marked as expected" note would run into an eval break's
 * label: a break just left of the note's line, its label reaching right
 * into the note, on a plot `width` px wide. The note then drops a line.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function markedNoteCrowded(model, width = null) {
  const span = model?.to - model?.from;
  if (!isNumber(model?.markedAt) || !(span > 0)) return false;
  const px = isNumber(width) && width > 0 ? width : PLOT_WIDTH_GUESS;
  return (model.breaks ?? []).some((step) => {
    const gap = model.markedAt - step.t;
    return gap >= 0 && (gap / span) * px < MARKED_NOTE_ROOM;
  });
}

// "Before" and "After", above the plot either side of the onset. A label is
// left out when its side is too narrow for it, so the two never overlap, and
// "After" gives way to a release labelled beside the onset. Days left out of
// both sides, between the two, say so.
function SideLabels({ model, plot, scale, releases = NO_RELEASES }) {
  const drawnAt = (t) =>
    plot.left + ((t - model.from) / (model.to - model.from)) * plot.width;
  const x = drawnAt(model.onset);
  const beforeX = isNumber(model.beforeEnd) ? drawnAt(model.beforeEnd) : x;
  const sx = {
    position: "absolute",
    top: Math.max(0, scale.top - 18),
    color: "text.tertiary",
    pointerEvents: "none",
  };
  // A release labelled right of its line beside the onset takes the space
  // there, so "After" moves to the after side's far end instead of going.
  const crowded = releases.some(
    (release) => releaseSide(model, release, plot.width) === "right",
  );
  const fits = {
    before: beforeX - plot.left >= SIDE_ROOM.before,
    between: x - beforeX >= SIDE_ROOM.between,
    after: plot.left + plot.width - x >= SIDE_ROOM.after * (crowded ? 3 : 1),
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
      {fits.between && (
        <Typography
          variant="s3"
          data-testid="why-fork-between"
          sx={{ ...sx, left: beforeX + 6 }}
        >
          {NOT_COMPARED}
        </Typography>
      )}
      {fits.after && (
        <Typography
          variant="s3"
          data-testid="why-fork-after"
          data-place={crowded ? "end" : "onset"}
          sx={
            crowded
              ? {
                  ...sx,
                  left: plot.left + plot.width - 4,
                  transform: "translateX(-100%)",
                }
              : { ...sx, left: x + 6 }
          }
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
const READOUT_WIDTH = 232;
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
                {/* A long label ("Share on the new setting") wraps rather
                    than being cut off. */}
                <Typography
                  variant="s3"
                  sx={{
                    color: "text.secondary",
                    minWidth: 0,
                    overflowWrap: "anywhere",
                  }}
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
      fontSize: "10px",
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
  recent = null,
  onOpenRow,
  rulers = null,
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
  const unit = unitOf(result);
  const series = heldRateSeries(
    withRulers(
      withReference(
        withCounterfactual(
          observedSeries(
            model,
            recovered?.kind === "recovery" ? timeOf(recovered.at) : null,
          ),
          model,
        ),
        model,
      ),
      model,
      rulers,
    ),
    unit,
  );
  // Whether the chart draws a re-score's two rulers.
  const ruled = series.some((s) => isRuler(s.role));
  const axis = chartAxisColors(theme);
  const ranges = series.some((s) => s.type === "rangeArea");
  // The lines the stock tooltip reads: the measured ones, each group's days
  // included where they are drawn.
  const measured = ["overall", "movement", "recovery"];
  const hovered = model.cohorts ? [...measured, "with", "without"] : measured;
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
  // The levels: the groups', a users verdict's what-if ("Same requests
  // 73.2%"), and a group comparison's two groups ("Spanish 77%", "English
  // 90%").
  const levels = [
    ...model.forkLines,
    ...(model.counterfactual
      ? [counterfactualLevel(model.counterfactual, unit)]
      : []),
    ...(model.groupLevel ? [groupLevelOf(model.groupLevel, unit)] : []),
    ...(model.reference ? [referenceLevel(model.reference, unit)] : []),
  ];
  // Only levels that run to the plot's right end are labelled there; levels
  // that end earlier stay in the legend.
  const reaching =
    plot?.outer < theme.breakpoints.values.sm
      ? []
      : levels.filter((line) => line.to >= model.to);
  const endLabels = placed ? placeEndLabels(reaching, placed) : [];
  // The legend names every line not labelled at the plot's end: all of them
  // until the labels can be placed, and any that ends early, as one group's
  // days can end before the other's.
  const unlabelled = levels.filter(
    (line) => !endLabels.some((label) => label.role === line.role),
  );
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
  // Any unit but a rate gets its axis from every value drawn (valueScale).
  const { digits: axisDigits = null, ...axisRest } =
    unit === "%" ? {} : valueScale(series);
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
    // Under a re-score's two rulers, what the chart reported is the one
    // bold line, in the text colour its legend names, before and after.
    colors: series.map((s) =>
      ruled && REPORTED_ROLES.includes(s.role)
        ? theme.palette.text.primary
        : roleColor(theme, s.role, worse),
    ),
    stroke: {
      curve: "straight",
      width: series.map((s) =>
        ruled && REPORTED_ROLES.includes(s.role) ? 2.5 : lineWidth(s),
      ),
      // The group without is dashed only as a flat level; drawn day by day
      // it is solid, as the overall line it continues. The what-if and a
      // re-score's two rulers are always dashed.
      dashArray: series.map((s) =>
        (s.role === "without" && !model.cohorts) || dashedLine(s.role) ? 4 : 0,
      ),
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
      padding: { right: reaching.length ? END_LABEL_ROOM : PLOT_END_ROOM },
    },
    xaxis: {
      type: "datetime",
      labels: {
        datetimeUTC: true,
        datetimeFormatter: AXIS_DATES,
        style: { fontSize: "10px", colors: theme.palette.text.tertiary },
      },
      axisBorder: { show: false },
      axisTicks: { show: false },
      tooltip: { enabled: false },
    },
    yaxis: {
      tickAmount: 4,
      ...(unit === "%"
        ? percentScale([...series, { data: model.thinDays }])
        : axisRest),
      labels: {
        formatter: (value) =>
          formatValue(value, unit, unit === "%" ? null : axisDigits),
        style: { fontSize: "10px", colors: theme.palette.text.tertiary },
      },
    },
    // The readout (DayReadout) takes the stock tooltip's place once the
    // plot's place is known; until then, or if a layout stops saying it,
    // the stock tooltip stays.
    tooltip: {
      enabled: !down,
      // The overall line, and each group's line where it is drawn day by
      // day; flat levels are averages over the compared days, not values
      // at the hovered time.
      enabledOnSeries: series.flatMap((s, index) =>
        hovered.includes(s.role) ? [index] : [],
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
                    fontSize: "10px",
                  },
                },
              },
            ]
          : []),
        ...releaseAnnotations(shownReleases, theme).map((drawn, index) => {
          // A release beside the onset is labelled on the side of its line
          // that is clear of the onset's dashed line: left before it, else
          // right, where "After" would sit.
          const release = shownReleases[index];
          const side = releaseSide(model, release, plot?.width);
          const label = {
            ...drawn.label,
            // On a narrow chart a long name goes without its day, which its
            // dot and All changes give, rather than being cut off.
            text:
              side === "left" ||
              releaseLabelFits(model, drawn, plot, side === "right")
                ? drawn.label.text
                : release.name,
            ...(side === "right" && {
              textAnchor: "start",
              offsetX: RELEASE_GAP,
            }),
            ...(side === "left" && {
              textAnchor: "end",
              offsetX: -RELEASE_GAP,
            }),
          };
          const line = { ...drawn, label };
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
                // Beside an eval break's label it drops a line, so the
                // two never print over each other.
                label: {
                  ...lineLabel(theme, MARKED_NOTE, "end", -4),
                  ...(markedNoteCrowded(model, plot?.width)
                    ? { offsetY: MARKED_NOTE_DROP }
                    : {}),
                },
              },
            ]
          : []),
      ],
      // A day of too few rows as an empty ring where it read, and the last
      // day, as a dot with its value.
      points: [
        ...model.thinDays.map((day) => ({
          x: day.x,
          y: day.y,
          marker: {
            size: 3,
            fillColor: theme.palette.background.paper,
            strokeColor: theme.palette.text.disabled,
            strokeWidth: 1.5,
          },
        })),
        ...(model.lastPoint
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
                  // The dot is at the plot's right edge: the label ends at
                  // it, so it is never cut off.
                  textAnchor: "end",
                  offsetY: -4,
                  style: {
                    color: theme.palette.text.primary,
                    background: "transparent",
                    fontSize: "10px",
                  },
                },
              },
            ]
          : []),
      ],
    },
  };
  // The chart's text says what it shows; while the normal range is drawn it
  // says that range's name, then the last day's time and value.
  let described = chartLabel(model);
  if (model.lastPoint) {
    // The dot is at the line's end; its time is the last point's own, a
    // day by its start.
    const endDay = tooltipWhen(model.lastPoint.x - 2 * model.offset);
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
          recent={recent}
          onOpenRow={onOpenRow}
        />
      </Box>
      {/* The legend names the lines with no end label. */}
      {unlabelled.length > 0 && (
        <Stack
          direction="row"
          flexWrap="wrap"
          sx={{ columnGap: 2, rowGap: 0.5, pl: 5 }}
          data-testid="why-fork-legend"
        >
          {unlabelled.map((line) => (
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
                  {formatValue(line.value, unit, line.digits ?? null)}
                  {line.drift ? ` ${line.drift.glyph}` : ""}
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
      {model.noRange && (
        <Typography
          variant="s1"
          component="p"
          data-testid="why-no-range"
          sx={{ m: 0, pl: 5, color: "text.secondary" }}
        >
          {`No normal range: it swings too widely from ${daily ? "day to day" : "hour to hour"}`}
        </Typography>
      )}
      {model.thinDays.length > 0 && (
        <Stack
          direction="row"
          alignItems="center"
          gap={0.75}
          sx={{ pl: 5 }}
          data-testid="why-thin-legend"
        >
          <Box
            aria-hidden
            sx={{
              width: 7,
              height: 7,
              mx: 0.25,
              flexShrink: 0,
              borderRadius: "50%",
              border: "1.5px solid",
              borderColor: "text.disabled",
            }}
          />
          <Typography variant="s1" sx={{ color: "text.secondary" }}>
            {`Days of fewer than ${rowsText(FEW_ROWS, model.rowsWord)}: ${
              model.pooled ? "read together, not one by one" : "too few to read"
            }`}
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
  /** The project's changes of the last two weeks, for "All changes (N)". */
  recent: PropTypes.object,
  /** (eventId) opens a change's row on the page. */
  onOpenRow: PropTypes.func,
  /**
   * rescoreModel(explanation) once the eval that changed was re-scored: its
   * day-by-day rulers are drawn faint and dashed under the reported line.
   */
  rulers: PropTypes.object,
};
