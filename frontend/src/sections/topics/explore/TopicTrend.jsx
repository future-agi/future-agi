import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { seriesColor } from "src/theme/data-colors";

// A topic's sessions a day over the report's last 14 days, as a small line
// that screen readers read as its numbers. Days with no sessions count as 0.

const DAYS = 14;
const WIDTH = 64;
const HEIGHT = 20;
const DAY_MS = 24 * 60 * 60 * 1000;

const dayOf = (date) => Date.parse(`${date}T00:00:00Z`);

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

/** What the line shows, read out in place of the drawing. */
const trendLabel = (values) =>
  `Sessions a day, oldest first: ${values.join(", ")}`;

export default function TopicTrend({ sparkline }) {
  const theme = useTheme();
  const values = trendValues(sparkline);
  if (values.length < 2) return null;
  const top = Math.max(1, ...values);
  const step = WIDTH / (values.length - 1);
  const path = values
    .map((value, i) => {
      const x = (i * step).toFixed(1);
      const y = (HEIGHT - 1 - (value / top) * (HEIGHT - 2)).toFixed(1);
      return `${i ? "L" : "M"}${x},${y}`;
    })
    .join(" ");
  return (
    <Box
      component="svg"
      data-testid="topic-trend"
      role="img"
      aria-label={trendLabel(values)}
      viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
      preserveAspectRatio="none"
      sx={{ display: "block", width: WIDTH, height: HEIGHT }}
    >
      <path
        d={path}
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

TopicTrend.propTypes = { sparkline: PropTypes.array };
