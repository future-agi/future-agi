// The numbers behind the page's drawings. Pure.
import {
  addDays,
  differenceInCalendarDays,
  format,
  startOfDay,
  startOfWeek,
  sub,
} from "date-fns";
import { toDate } from "../timeWindowPresets";
import { number, percent, valueName } from "./scoreText";

/** Heights in percent of the tallest; something is never drawn as nothing. */
export function barHeights(counts) {
  const top = Math.max(...counts, 0);
  return counts.map((count) =>
    top && count ? Math.max((count / top) * 100, 6) : 0,
  );
}

/** Whether a bar holds the answer the headline names. */
export const isHeadlineBar = (row, bar) =>
  row.kind === "categorical" &&
  bar.value != null &&
  bar.value === row.headline.category;

const starName = (star) => `${star} ${star === 1 ? "star" : "stars"}`;

const rangeName = ({ lower, upper }, type, scale) =>
  lower === upper
    ? number(lower, type, scale)
    : `${number(lower, type, scale)}–${number(upper, type, scale)}`;

/** Each bar of a row's small drawing by name, with its share of the answers. */
export function spreadNames({ spread, label, scale, n }) {
  return spread.map((bar) => ({
    name:
      bar.value != null
        ? valueName(label.type, bar.value)
        : bar.lower == null
          ? "All others"
          : label.type === "star"
            ? starName(bar.lower)
            : rangeName(bar, label.type, scale),
    share: bar.count ? percent(bar.count / n) : "0%",
  }));
}

/**
 * The bars of one score: { key, name, count, share, before, items,
 * isHeadline, bar }. Named answers (stars, thumbs, categories) and ranges of
 * numbers alike; `before` is the share in the period before, where there is.
 */
export function scoreBars({ distribution, scale, details }) {
  const { label, kind, n } = distribution;
  const before = (index) => details.before_shares?.[index];
  if (kind === "categorical")
    return distribution.categories.map((entry, index) => ({
      key: entry.value,
      name: valueName(label.type, entry.value),
      count: entry.count,
      share: n ? entry.count / n : 0,
      before: before(index),
      items: distribution.category_items?.[index],
      isHeadline: entry.value === details.headline.category,
      bar: { value: entry.value },
    }));
  const { buckets } = distribution;
  const bars = buckets.map((bucket, index) => ({
    key: String(bucket.lower),
    name:
      label.type === "star"
        ? starName(bucket.lower)
        : rangeName(bucket, label.type, scale),
    count: bucket.count,
    share: n ? bucket.count / n : 0,
    before: before(index),
    items: distribution.bucket_items?.[index],
    isHeadline: false,
    bar: {
      lower: bucket.lower,
      upper: bucket.upper,
      isLast: index === buckets.length - 1,
    },
  }));
  // Five stars first, as ratings are read.
  return label.type === "star" ? bars.reverse() : bars;
}

const dayKey = (date) => format(date, "yyyy-MM-dd");

/** With fewer days than this there is nothing to draw through them. */
export const MIN_TREND_SLOTS = 3;

/** How many days of a week lie inside the range and have begun; null for a
 * whole one. */
function daysOfCutWeek(monday, start, end) {
  const from = Math.max(monday, start);
  const to = Math.min(addDays(monday, 7), end);
  const days = Math.max(1, differenceInCalendarDays(to - 1, from) + 1);
  return days < 7 ? days : null;
}

/** Every day (or week) of the range, those without answers too, so a gap
 * looks like one. The server's days are the reader's own. `days` is set on a
 * week the range holds only in part: it is lower for that alone. */
export function trendSlots(trend, { step, window, now = Date.now() }) {
  const weekly = step === "week";
  const byDate = new Map(trend.map((point) => [point.date, point]));
  const start = new Date(window.start);
  const last = new Date(Math.min(new Date(window.end) - 1, now));
  let day = weekly
    ? startOfWeek(start, { weekStartsOn: 1 })
    : startOfDay(start);
  const slots = [];
  // A range is at most 370 days, and by the week from 93 days on.
  while (day <= last && slots.length < 400) {
    const date = dayKey(day);
    const next = addDays(day, weekly ? 7 : 1);
    const cut = weekly && daysOfCutWeek(day, start, new Date(+last + 1));
    slots.push({
      ...(byDate.get(date) ?? {
        date,
        empty: true,
        n: 0,
        mean: null,
        ratios: [],
        start: new Date(Math.max(day, weekly ? start : day)).toISOString(),
        end: next.toISOString(),
      }),
      ...(cut && { days: cut }),
    });
    byDate.delete(date);
    day = next;
  }
  return byDate.size
    ? [...slots, ...byDate.values()].sort((a, b) => (a.date < b.date ? -1 : 1))
    : slots;
}

// A day of fewer answers than this moves by chance alone: with 30, a share of
// one half still does by 9 points either way.
const STEADY_ANSWERS = 30;
const SMOOTHED_OVER_DAYS = 7;
const SMOOTHED_FROM_DAYS = 14;

const median = (numbers) => {
  const sorted = [...numbers].sort((a, b) => a - b);
  return sorted.length ? sorted[Math.floor(sorted.length / 2)] : 0;
};

/**
 * The line through the days: { values, over }. Where a usual day holds too few
 * answers to be steady, each value is that of the `over` days up to and with
 * it together, weighed by their answers, so the last one is what the last week
 * says. Null before there are that many days, and where none of them has an
 * answer. Weeks, busy days and short ranges are drawn as they are (`over` 1).
 */
export function calmLine(points, step) {
  const answered = points.filter((point) => point.n);
  if (
    step !== "day" ||
    points.length < SMOOTHED_FROM_DAYS ||
    median(answered.map((point) => point.n)) >= STEADY_ANSWERS
  )
    return { values: points.map((point) => point.value), over: 1 };
  const values = points.map((_, index) => {
    if (index + 1 < SMOOTHED_OVER_DAYS) return null;
    const upTo = points
      .slice(index + 1 - SMOOTHED_OVER_DAYS, index + 1)
      .filter((point) => point.n && point.value != null);
    const n = upTo.reduce((sum, point) => sum + point.n, 0);
    return n
      ? upTo.reduce((sum, point) => sum + point.value * point.n, 0) / n
      : null;
  });
  return { values, over: SMOOTHED_OVER_DAYS };
}

/** What the trend draws: the headline of each day, on a fixed scale where
 * there is one, so a flat line looks flat. */
export function trendModel({
  trend,
  trend_step: step,
  distribution,
  scale,
  details,
}) {
  const { label, kind } = distribution;
  const { category } = details.headline;
  const values = trend.map((point) => {
    if (point.empty) return null;
    if (kind === "categorical")
      return point.ratios.find((entry) => entry.value === category)?.ratio ?? 0;
    return kind === "numeric" ? point.mean : point.n;
  });
  const known = values.filter((value) => value != null);
  let min = 0;
  let max = 1;
  if (kind === "text") max = Math.max(...known, 1);
  if (kind === "numeric") {
    min = scale?.min ?? Math.min(...known);
    max = scale?.max ?? Math.max(...known);
    // Answers outside the configured range are drawn, not cut off.
    min = Math.min(min, ...known);
    max = Math.max(max, ...known);
    if (min === max) {
      min -= 1;
      max += 1;
    }
  }
  const before = details.before?.value;
  const heightOf = (value) =>
    value == null ? null : (value - min) / (max - min);
  const points = trend.map((point, index) => ({
    ...point,
    value: values[index],
    height: heightOf(values[index]),
  }));
  const line = calmLine(points, kind === "text" ? null : step);
  const last = line.values[line.values.length - 1];
  return {
    min,
    max,
    points,
    line: {
      over: line.over,
      heights: line.values.map(heightOf),
      // What the line says at its right end, to write beside it.
      end:
        line.over > 1 && last != null
          ? { value: last, height: heightOf(last) }
          : null,
    },
    before:
      kind !== "text" && before != null && before >= min && before <= max
        ? { value: before, height: (before - min) / (max - min) }
        : null,
    label,
  };
}

/** Days with fewer answers than this are drawn hollow: one more answer would
 * move them far. */
export const FEW_ANSWERS = 5;

// The ranges that go some days back from today, which they hold too. The lists
// start them at this hour of the first day; here they start with that day, so
// every day drawn is whole and the numbers stay the same until somebody scores.
const BACK = {
  "7D": { days: 7 },
  "30D": { days: 30 },
  "3M": { months: 3 },
  "6M": { months: 6 },
  "12M": { months: 12 },
};

/** The picker's local "yyyy-MM-dd HH:mm:ss" window as ISO instants; null for
 * one that cannot be read, or ends before it starts. */
export function toApiWindow(dateFilter, dateOption) {
  const start = toDate(dateFilter?.[0]);
  const end = toDate(dateFilter?.[1]);
  if (!start || !end || start >= end) return null;
  // Counted from today: the picker's own start is rounded down to an hour of
  // the clock in Greenwich, which soon after midnight is in the day before.
  const from = BACK[dateOption]
    ? sub(startOfDay(new Date(end - 1)), BACK[dateOption])
    : start;
  return { start_date: from.toISOString(), end_date: end.toISOString() };
}

// What the server reads at once (SCORE_ANALYTICS_MAX_DAYS).
const MAX_DAYS = 370;

/** Whether a range is longer than the server reads at once. */
export const isTooLong = (window) =>
  (new Date(window.end_date) - new Date(window.start_date)) / 86400000 >
  MAX_DAYS;
