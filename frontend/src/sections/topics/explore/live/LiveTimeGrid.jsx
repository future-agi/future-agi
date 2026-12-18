import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, Stack, Tooltip, Typography, useTheme } from "@mui/material";
import { seriesColor } from "src/theme/data-colors";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { Delta } from "../TopicAttention";
import { metric, shortDay } from "../exploreModel";
import { strongChange, worsened } from "./liveModel";

// Live Topics' Over time view, as the design draws it: one small card per
// topic in a three-column grid, its measure a day as a line over faint
// daily sessions, with the project's releases dashed ("v2.4 · Nov 24").
// Cards that changed come first and are outlined: red got worse, green got
// better, purple new; the header counts them.

const W = 100;
const H = 40;

/** worse, better, new or same: how a card is outlined. */
function toneOf(topic, measure) {
  if (worsened(topic.measure, measure)) return "worse";
  if (
    measure?.higher_is_better != null &&
    strongChange(topic.measure, measure.unit)
  )
    return "better";
  if ((topic.chips ?? []).includes("new")) return "new";
  return "same";
}
const ORDER = { worse: 0, better: 1, new: 2, same: 3 };
const OUTLINE = {
  worse: "error.main",
  better: "success.main",
  new: "primary.main",
  same: "divider",
};

const dayOf = (t) => new Date(t).toISOString().slice(0, 10);

// The line's colour follows the card's outline: red worse, green better,
// purple new; the series colour otherwise.
const LINE = {
  worse: (theme) => theme.palette.error.main,
  better: (theme) => theme.palette.success.main,
  new: (theme) => theme.palette.primary.main,
  same: (theme) => seriesColor(theme, 0),
};

// The server's 14 days of a card: its daily volume (the unsliced trend)
// and its measure a day, whatever the time range.
const fourteen = (topic) => (topic.trend ?? topic.sparkline ?? []).slice(-14);

/**
 * One y range for every card, so lines compare across cards: a rate on
 * 0-100%, any other measure from 0 to the highest day of any card.
 */
function sharedRange(topics, unit) {
  if (unit === "pct") return { lo: 0, hi: 1 };
  const read = topics.flatMap((topic) =>
    (topic.measure_daily ?? []).map((p) => p.value).filter(Number.isFinite),
  );
  return { lo: 0, hi: Math.max(...read, 0) || 1 };
}

function MiniChart({ topic, unit, releases, tone, range }) {
  const theme = useTheme();
  const bars = fourteen(topic);
  const days = bars.map((p) => p.date);
  const line = new Map(
    (topic.measure_daily ?? []).map((p) => [p.date, p.value]),
  );
  const values = days.map((day) => line.get(day));
  const read = values.filter(Number.isFinite);
  if (days.length < 2) return null;
  const top = Math.max(1, ...bars.map((p) => p.value || 0));
  const { lo, hi } = range;
  const span = hi - lo || 1;
  const x = (i) => (W * (i + 0.5)) / days.length;
  const y = (v) => H - 2 - ((H - 4) * (v - lo)) / span;
  const points = values
    .map((v, i) => [v, i])
    .filter(([v]) => Number.isFinite(v));
  const path = points
    .map(([v, i], k) => `${k ? "L" : "M"}${x(i)},${y(v)}`)
    .join(" ");
  const marks = (releases ?? [])
    .map((release) => ({ release, i: days.indexOf(dayOf(release.t)) }))
    .filter(({ i }) => i >= 0);
  // Every card draws the release line; only a card the release moved (its
  // change card ties it to that day) names it.
  const named = marks.filter(
    ({ release }) => topic.marker?.date === dayOf(release.t),
  );
  const axis = unit === "pct" ? [1, 0.5, 0] : null;
  return (
    <Box sx={{ position: "relative", pl: axis ? 3.5 : 0 }}>
      <Box
        component="svg"
        viewBox={`0 0 ${W} ${H}`}
        preserveAspectRatio="none"
        aria-hidden="true"
        sx={{ width: "100%", height: 64, display: "block" }}
      >
        {bars.map((p, i) => (
          <rect
            key={p.date}
            x={x(i) - W / days.length / 2 + 0.6}
            width={Math.max(0.5, W / days.length - 1.2)}
            y={H - (H * 0.6 * (p.value || 0)) / top}
            height={(H * 0.6 * (p.value || 0)) / top}
            fill={theme.palette.action.selected}
          />
        ))}
        {marks.map(({ release, i }) => (
          <line
            key={release.id ?? release.name}
            x1={x(i)}
            x2={x(i)}
            y1={0}
            y2={H}
            stroke={theme.palette.text.secondary}
            strokeDasharray="2 2"
            vectorEffect="non-scaling-stroke"
          />
        ))}
        {read.length > 1 && (
          <path
            d={path}
            fill="none"
            stroke={LINE[tone]?.(theme) ?? seriesColor(theme, 0)}
            strokeWidth={2}
            vectorEffect="non-scaling-stroke"
            data-testid="time-card-line"
            data-tone={tone}
          />
        )}
      </Box>
      {axis && (
        <Box
          aria-hidden="true"
          sx={{
            position: "absolute",
            left: 0,
            top: 0,
            height: 64,
            display: "flex",
            flexDirection: "column",
            justifyContent: "space-between",
          }}
        >
          {axis.map((tick) => (
            <Typography
              key={tick}
              variant="s3"
              color="text.tertiary"
              sx={{ lineHeight: 1 }}
            >
              {metric(tick, "pct")}
            </Typography>
          ))}
        </Box>
      )}
      <Stack
        direction="row"
        justifyContent="space-between"
        data-testid="time-card-days"
        sx={{ mt: 0.25 }}
      >
        <Typography variant="s3" color="text.tertiary">
          {shortDay(days[0])}
        </Typography>
        <Typography variant="s3" color="text.tertiary">
          {shortDay(days.at(-1))}
        </Typography>
      </Stack>
      {named.slice(0, 1).map(({ release, i }) => (
        <Typography
          key={release.id ?? release.name}
          variant="s3"
          color="text.secondary"
          noWrap
          sx={{
            position: "absolute",
            top: -2,
            left: `${(100 * x(i)) / W}%`,
            transform: x(i) > W / 2 ? "translateX(-100%)" : "none",
            px: 0.5,
            maxWidth: "60%",
          }}
        >
          {release.name} · {shortDay(dayOf(release.t))}
        </Typography>
      ))}
    </Box>
  );
}
MiniChart.propTypes = {
  topic: PropTypes.object.isRequired,
  unit: PropTypes.string,
  releases: PropTypes.array,
  tone: PropTypes.string,
  range: PropTypes.shape({ lo: PropTypes.number, hi: PropTypes.number })
    .isRequired,
};

export default function LiveTimeGrid({
  topics,
  measure,
  releases,
  topicPath,
  comparison,
  units = "sessions",
}) {
  const cards = topics
    .map((topic, i) => ({ topic, tone: toneOf(topic, measure), i }))
    .sort((a, b) => ORDER[a.tone] - ORDER[b.tone] || a.i - b.i);
  const worse = cards.filter((card) => card.tone === "worse").length;
  const better = cards.filter((card) => card.tone === "better").length;
  const range = sharedRange(topics, measure.unit);
  const against = comparison
    ? comparison.charAt(0).toLowerCase() + comparison.slice(1)
    : "the period before";
  return (
    <Box sx={{ p: 2 }} component="section" aria-label="Topics over time">
      <Typography
        variant="s1"
        color="text.secondary"
        sx={{ mb: 1.5 }}
        data-testid="time-grid-header"
      >
        {worse} got worse, {better} got better vs {against}
      </Typography>
      <Box
        sx={{
          display: "grid",
          gap: 1.5,
          gridTemplateColumns: {
            xs: "1fr",
            sm: "repeat(2,minmax(0,1fr))",
            md: "repeat(3,minmax(0,1fr))",
          },
        }}
      >
        {cards.map(({ topic, tone }) => (
          <Box
            key={topic.id}
            component={RouterLink}
            to={topicPath(topic)}
            data-tone={tone}
            sx={{
              p: 1.5,
              minWidth: 0,
              display: "block",
              border: "1px solid",
              borderColor: OUTLINE[tone],
              borderRadius: "8px",
              color: "text.primary",
              textDecoration: "none",
              "&:hover,&:focus-visible": { bgcolor: "action.hover" },
            }}
          >
            <Stack direction="row" alignItems="center" gap={1} sx={{ mb: 1 }}>
              <Tooltip
                title={`${topic.name} · ${formatCount(topic.sessions)} ${units}`}
                arrow
              >
                <Typography
                  variant="s1"
                  noWrap
                  sx={{ fontWeight: 500, flex: 1 }}
                >
                  {topic.name}
                </Typography>
              </Tooltip>
              <Typography variant="s1">
                {metric(topic.measure?.value, measure.unit)}
              </Typography>
              {strongChange(topic.measure, measure.unit) && (
                <Delta
                  reading={topic.measure}
                  measure={measure}
                  comparison={comparison}
                  compact
                />
              )}
            </Stack>
            <MiniChart
              topic={topic}
              unit={measure.unit}
              releases={releases}
              tone={tone}
              range={range}
            />
          </Box>
        ))}
      </Box>
    </Box>
  );
}
LiveTimeGrid.propTypes = {
  topics: PropTypes.array.isRequired,
  measure: PropTypes.object.isRequired,
  // The project's releases in the window: [{id, name, t}].
  releases: PropTypes.array,
  topicPath: PropTypes.func.isRequired,
  // The window the changes compare with ("Previous 7 days").
  comparison: PropTypes.string,
  units: PropTypes.string,
};
