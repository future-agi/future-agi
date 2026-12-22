import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { seriesColor } from "src/theme/data-colors";
import {
  DAY_MS,
  dayOf,
  measureValues,
  releaseIndex,
  trendValues,
} from "./topicTrendModel";

// A topic's last 14 days as a small line that screen readers read as its
// numbers. With the topic's measure a day (`measure`, from a read that draws
// it) the line is the measure, on its own scale, broken on a day with no
// reading; without it, the line is sessions a day, days with none at 0. The
// release the topic is clearly worse on (`release`, the server's attribution
// rule) is a dashed line on its day, as on every other chart of the measure.

const WIDTH = 64;
const HEIGHT = 20;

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

// The line's colour: the series colour by default; on the live Table, red
// on a topic that clearly got worse and quiet grey on every other one.
const strokeOf = (theme, tone) => {
  if (tone === "worse") return theme.palette.status.danger.solid;
  if (tone === "quiet") return theme.palette.text.disabled;
  return seriesColor(theme, 0);
};

export default function TopicTrend({
  sparkline,
  measure = null,
  release,
  tone,
}) {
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
      data-tone={tone}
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
        stroke={strokeOf(theme, tone)}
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
  /** "worse" draws the line red, "quiet" grey; else the series colour. */
  tone: PropTypes.oneOf(["worse", "quiet"]),
};
