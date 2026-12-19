import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { seriesColor } from "src/theme/data-colors";

// A topic's last 14 days as a small line that screen readers read as its
// numbers. With the topic's measure a day (`measure`, from a read that draws
// it) the line is the measure, on its own scale, broken on a day with no
// reading; without it, the line is sessions a day, days with none at 0. The
// release the topic is clearly worse on (`release`, the server's attribution
// rule) is a dashed line on its day, as on every other chart of the measure.

const DAYS = 14;
const WIDTH = 64;
const HEIGHT = 20;
const DAY_MS = 24 * 60 * 60 * 1000;

const dayOf = (date) => Date.parse(`${String(date).slice(0, 10)}T00:00:00Z`);

/** The values of the last 14 days of a sorted series, gaps filled with 0. */
export function trendValues(sparkline) {
  const points = (sparkline ?? []).filter((p) =>
    Number.isFinite(dayOf(p.date)),
  );
  if (!points.length) return [];
  const byDay = new Map(points.map((p) => [dayOf(p.date), p.value || 0]));
  const last = dayOf(points.at(-1).date);
  const first = Math.max(dayOf(points[0].date), last - (DAYS - 1) * DAY_MS);
  const values = [];
  for (let day = first; day <= last; day += DAY_MS) {
    values.push(byDay.get(day) ?? 0);
  }
  return values.slice(-DAYS);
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
  const first = Math.max(Math.min(...dates), last - (DAYS - 1) * DAY_MS);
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

const shortDay = (day) =>
  new Date(day).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    timeZone: "UTC",
  });

/** What the line shows, read out in place of the drawing. */
function trendLabel(values, measured, release) {
  const read = values.map((v) => (v === null ? "no reading" : v)).join(", ");
  const what = measured ? "The measure a day" : "Sessions a day";
  const tail = release ? `. ${release.name} on ${shortDay(release.day)}` : "";
  return `${what}, oldest first: ${read}${tail}`;
}

/** The SVG path through the values, broken at a day with none. */
function linePath(values, lo, hi) {
  const step = WIDTH / (values.length - 1);
  const span = hi - lo || 1;
  let open = false;
  return values
    .map((value, i) => {
      if (value === null) {
        open = false;
        return "";
      }
      const x = (i * step).toFixed(1);
      const y = (HEIGHT - 1 - ((value - lo) / span) * (HEIGHT - 2)).toFixed(1);
      const move = open ? "L" : "M";
      open = true;
      return `${move}${x},${y}`;
    })
    .filter(Boolean)
    .join(" ");
}

export default function TopicTrend({ sparkline, measure = null, release }) {
  const theme = useTheme();
  const measured = measureValues(measure, sparkline);
  let values;
  let days;
  let lo;
  let hi;
  if (measured) {
    ({ values, days } = measured);
    const read = values.filter((v) => v !== null);
    lo = Math.min(...read);
    hi = Math.max(...read);
    // A flat measure sits in the middle, as a flat line.
    if (hi - lo < 1e-9) {
      lo -= 1;
      hi += 1;
    }
  } else {
    values = trendValues(sparkline);
    if (values.length < 2) return null;
    const dated = sparkline.filter((p) => Number.isFinite(dayOf(p.date)));
    const lastDay = dayOf(dated.at(-1).date);
    days = values.map((_, i) => lastDay - (values.length - 1 - i) * DAY_MS);
    lo = 0;
    hi = Math.max(1, ...values);
  }
  const at = releaseIndex(release, days);
  const marker = at >= 0 ? { name: release.name, day: days[at] } : null;
  const x = at >= 0 ? (at * WIDTH) / (values.length - 1) : null;
  return (
    <Box
      component="svg"
      data-testid="topic-trend"
      data-measure={measured ? "true" : undefined}
      role="img"
      aria-label={trendLabel(values, Boolean(measured), marker)}
      viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
      preserveAspectRatio="none"
      sx={{ display: "block", width: WIDTH, height: HEIGHT }}
    >
      {marker && (
        <line
          data-testid="topic-trend-release"
          x1={x}
          x2={x}
          y1={0}
          y2={HEIGHT}
          stroke={theme.palette.text.secondary}
          strokeDasharray="2 2"
          vectorEffect="non-scaling-stroke"
        >
          <title>{`${marker.name} · ${shortDay(marker.day)}`}</title>
        </line>
      )}
      <path
        d={linePath(values, lo, hi)}
        fill="none"
        stroke={seriesColor(theme, 0)}
        strokeWidth={1.5}
        strokeLinecap="round"
        strokeLinejoin="round"
        vectorEffect="non-scaling-stroke"
      />
    </Box>
  );
}

TopicTrend.propTypes = {
  sparkline: PropTypes.array,
  /** The topic's measure a day (`measure_daily`), when the read drew it. */
  measure: PropTypes.array,
  /** The release the topic is clearly worse on: `{ id, name, at }`. */
  release: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    at: PropTypes.string,
  }),
};
