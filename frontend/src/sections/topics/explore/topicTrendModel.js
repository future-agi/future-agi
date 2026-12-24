// What a topic's small 14-day Trend line reads: sessions a day, or the
// topic's measure a day when the read drew it, and the day its release
// landed on. TopicTrend draws them.

export const TREND_DAYS = 14;
export const DAY_MS = 24 * 60 * 60 * 1000;

/** A date's UTC day, as ms: "2026-12-11" or an ISO time. */
export const dayOf = (date) =>
  Date.parse(`${String(date).slice(0, 10)}T00:00:00Z`);

/** The values of the last 14 days of a sorted series, gaps filled with 0. */
export function trendValues(sparkline) {
  const points = (sparkline ?? []).filter((p) =>
    Number.isFinite(dayOf(p.date)),
  );
  if (!points.length) return [];
  const byDay = new Map(points.map((p) => [dayOf(p.date), p.value || 0]));
  const last = dayOf(points.at(-1).date);
  const first = Math.max(
    dayOf(points[0].date),
    last - (TREND_DAYS - 1) * DAY_MS,
  );
  const values = [];
  for (let day = first; day <= last; day += DAY_MS) {
    values.push(byDay.get(day) ?? 0);
  }
  return values.slice(-TREND_DAYS);
}

export const hasTrend = (topic) => trendValues(topic.sparkline).length > 1;

/**
 * The measure a day over the same last 14 days as the sessions line: `{
 * days, values }`, a day with no reading null. Null unless two days have a
 * reading, so a line can be drawn.
 */
export function measureValues(measure, sparkline) {
  const read = (measure ?? []).filter((p) => Number.isFinite(dayOf(p?.date)));
  const byDay = new Map();
  read.forEach((p) => {
    if (Number.isFinite(p.value)) byDay.set(dayOf(p.date), p.value);
  });
  if (byDay.size < 2) return null;
  const dates = [];
  [...(sparkline ?? []), ...read].forEach((p) => {
    const day = dayOf(p?.date);
    if (Number.isFinite(day)) dates.push(day);
  });
  const last = Math.max(...dates);
  const first = Math.max(Math.min(...dates), last - (TREND_DAYS - 1) * DAY_MS);
  const days = [];
  for (let day = first; day <= last; day += DAY_MS) days.push(day);
  const values = days.map((day) => byDay.get(day) ?? null);
  return values.filter((v) => v !== null).length < 2 ? null : { days, values };
}

/** The index of the drawn day the release landed on, or -1. */
export function releaseIndex(release, days) {
  const at = Date.parse(release?.at);
  if (!release?.name || !Number.isFinite(at)) return -1;
  return days.indexOf(dayOf(new Date(at).toISOString()));
}
