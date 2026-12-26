// The numbers behind the page's drawings. Pure.
import { addDays, format, startOfDay, startOfWeek } from "date-fns";
import { toDate } from "../timeWindowPresets";
import { number, valueName } from "./scoreText";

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

/**
 * The bars of one score: { key, name, count, share, items, isHeadline, bar }.
 * Named answers (stars, thumbs, categories) and ranges of numbers alike.
 */
export function scoreBars({ distribution, scale, details }) {
  const { label, kind, n } = distribution;
  if (kind === "categorical")
    return distribution.categories.map((entry, index) => ({
      key: entry.value,
      name: valueName(label.type, entry.value),
      count: entry.count,
      share: n ? entry.count / n : 0,
      items: distribution.category_items?.[index],
      isHeadline: entry.value === details.headline.category,
      bar: { value: entry.value },
    }));
  const { buckets } = distribution;
  const bars = buckets.map((bucket, index) => ({
    key: String(bucket.lower),
    name:
      label.type === "star"
        ? `${bucket.lower} ${bucket.lower === 1 ? "star" : "stars"}`
        : bucket.lower === bucket.upper
          ? number(bucket.lower, label.type, scale)
          : `${number(bucket.lower, label.type, scale)}–${number(
              bucket.upper,
              label.type,
              scale,
            )}`,
    count: bucket.count,
    share: n ? bucket.count / n : 0,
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

/** Every day (or week) of the range, those without answers too, so a gap
 * looks like one. The server's days are the reader's own. */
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
    slots.push(
      byDate.get(date) ?? {
        date,
        empty: true,
        n: 0,
        mean: null,
        ratios: [],
        start: day.toISOString(),
        end: next.toISOString(),
      },
    );
    byDate.delete(date);
    day = next;
  }
  return byDate.size
    ? [...slots, ...byDate.values()].sort((a, b) => (a.date < b.date ? -1 : 1))
    : slots;
}

/** What the trend draws: the headline of each day, on a fixed scale where
 * there is one, so a flat line looks flat. */
export function trendModel({ trend, distribution, scale, details }) {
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
  return {
    min,
    max,
    points: trend.map((point, index) => ({
      ...point,
      value: values[index],
      height:
        values[index] == null ? null : (values[index] - min) / (max - min),
    })),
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

/** The picker's local "yyyy-MM-dd HH:mm:ss" window as ISO instants. */
export function toApiWindow(dateFilter) {
  const start = toDate(dateFilter?.[0]);
  const end = toDate(dateFilter?.[1]);
  if (!start || !end) return {};
  return { start_date: start.toISOString(), end_date: end.toISOString() };
}
