// The Logs page's request volume: the window it covers and the bucket size.
// It reads GET /agentcc/request-logs/volume/ (agentcc/views/request_log.py
// volume), which applies the list's own filters, search included.

import { formatEventRange, formatEventTime } from "../utils/eventTime";
import { parseFilterTime } from "./logDates";

const HOUR = 60 * 60 * 1000;
const DAY = 24 * HOUR;

const UNIT = { minute: "minute", hour: "hour", day: "day" };

/**
 * The window and bucket size for the logs' time filters. With no start time,
 * the 24 hours before the end, unless the caller names the oldest request
 * (`oldest`); the Logs page does not, as that would count the whole history.
 * Up to now when no end is set. Buckets: by minute up to 6 hours, by hour up
 * to 7 days, else by day (the API's own sizes).
 */
export function volumeWindow(filters = {}, now = new Date(), oldest = null) {
  const after = parseFilterTime(filters.startedAfter);
  const before = parseFilterTime(filters.startedBefore);
  const end = before || now;
  const first = after ? null : parseFilterTime(oldest);
  const start = after || first || new Date(end.getTime() - DAY);
  const span = Math.abs(end.getTime() - start.getTime());
  const granularity =
    span <= 6 * HOUR ? "minute" : span <= 7 * DAY ? "hour" : "day";
  return {
    start: start.toISOString(),
    end: end.toISOString(),
    granularity,
    openEnd: !before,
    lastDay: !after && !before && !first,
  };
}

/**
 * The title as parts, so the strip can render each time as a <time> element:
 * `{ text, from, to }`, where `from` and `to` are ISO times (or null) and
 * `text` is the title up to the first time, with `joiner` between the two.
 * The bucket size is the answer's (`data.granularity`, the buckets the API
 * cut and the bars show) when there is one, else the window's.
 */
export function volumeTitleParts(
  { start, end, granularity: asked, lastDay, openEnd },
  data,
) {
  const granularity = data?.granularity || asked;
  const per = `Requests per ${UNIT[granularity] || granularity}`;
  if (lastDay) return { text: `${per}, last 24 hours`, from: null, to: null };
  // The API ends an open window at its own time, not at this computer's.
  if (openEnd) return { text: `${per}, since `, from: start, to: null };
  return { text: `${per}, `, from: start, to: end };
}

/**
 * "Requests per hour, last 24 hours", "..., since <start or first request>" (no
 * end is set) or "..., <from> to <to>", which names the day at both ends. Times read as the From / To chips do: "Nov 23, 09:07 AM".
 */
export function volumeTitle(window, data) {
  const { text, from, to } = volumeTitleParts(window, data);
  if (!from) return text;
  return `${text}${to ? formatEventRange(from, to) : formatEventTime(from)}`;
}

/**
 * OK, error and refused counts per bucket, and the totals. A request the
 * gateway refused (a denied tool call, the viewer's budget or rate limit) is
 * its own bucket: the API counts it in refused_count and leaves it out of
 * error_count, so it is never an error here. An answer without
 * refused_count has no refusals. Errors and refusals never add up past the
 * bucket's requests; refusals are counted first.
 */
export function volumeSeries(points = []) {
  const ok = [];
  const errors = [];
  const refused = [];
  let requests = 0;
  let failed = 0;
  let refusedTotal = 0;
  points.forEach((point) => {
    const x = Date.parse(point.bucket);
    const count = Number(point.request_count) || 0;
    const refusedCount = Math.min(Number(point.refused_count) || 0, count);
    const errorCount = Math.min(
      Number(point.error_count) || 0,
      count - refusedCount,
    );
    requests += count;
    failed += errorCount;
    refusedTotal += refusedCount;
    ok.push({ x, y: count - errorCount - refusedCount });
    errors.push({ x, y: errorCount });
    refused.push({ x, y: refusedCount });
  });
  return { ok, errors, refused, requests, failed, refusedTotal };
}

/**
 * What the bars draw for `volume`: every part that is not zero is at least
 * `smallest` of the tallest bar, so a few errors among many requests can be
 * seen. The height comes off the bar's largest part, so the bar itself keeps its
 * height where that part has room. `count` is the number to show for a part.
 */
export function drawnVolume({ ok, errors, refused }, smallest) {
  const names = ["ok", "errors", "refused"];
  const bars = ok.map((part, i) => [part, errors[i], refused[i]]);
  const total = (heights) => heights.reduce((sum, height) => sum + height, 0);
  const tallest = bars.reduce(
    (max, bar) => Math.max(max, total(bar.map(({ y }) => y))),
    0,
  );
  const least = tallest * smallest;
  const drawn = bars.map((bar) => {
    const counts = bar.map(({ y }) => y);
    const heights = counts.map((y) => (y > 0 ? Math.max(y, least) : 0));
    const largest = counts.indexOf(Math.max(...counts));
    if (counts[largest] > 0) {
      const others = total(heights) - heights[largest];
      heights[largest] = Math.max(total(counts) - others, least);
    }
    return heights;
  });
  return Object.fromEntries(
    names.map((name, n) => [
      name,
      bars.map((bar, i) => ({ x: bar[n].x, y: drawn[i][n], count: bar[n].y })),
    ]),
  );
}
