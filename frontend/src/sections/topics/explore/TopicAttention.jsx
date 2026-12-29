import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  IconButton,
  Link,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { seriesColor } from "src/theme/data-colors";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { copyToClipboard } from "src/utils/copyToClipboard";
import {
  UNFILTERED_WHY,
  causeTip,
  unfilteredTip,
} from "src/sections/topics/why/whyEntry";
import { FEW_ROWS } from "src/sections/topics/why/whyApi";
import {
  deltaText,
  drawnDays,
  greyTip,
  highlights,
  metric,
  shortDay,
  signedChange,
} from "./exploreModel";
import { UNTESTED_CHANGE, isTested } from "./measures";
import { simulateTip } from "./topic/loop/loopModel";
import OutcomeBar from "./OutcomeBars";
import {
  CHIP_LABELS,
  CHIP_TIPS,
  featureRequest,
  newTopicDays,
  opensSavedWhy,
  opensUnfilteredWhy,
  readingsOf,
  shownChange,
  shownChips,
  smoothPath,
  strongChange,
  wholeDays,
} from "./live/liveModel";

// Shared card styles; many Topics files import them from here.
// eslint-disable-next-line react-refresh/only-export-components
export const panel = {
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "8px",
  minWidth: 0,
  bgcolor: "background.paper",
  overflow: "hidden",
  fontVariantNumeric: "tabular-nums",
};
const horizontal = { direction: "row", alignItems: "center", gap: 1 };
// eslint-disable-next-line react-refresh/only-export-components
export const titleStyle = {
  typography: "m3",
  fontWeight: 600,
  fontSize: 12,
  lineHeight: 1.5,
};
const caption = { typography: "s1", fontSize: 10, color: "text.secondary" };
const number = {
  fontWeight: 600,
  fontSize: 18,
  letterSpacing: "-.025em",
  lineHeight: 1.3,
};

// What a project counts when the rows do not say: sessions.
const SESSIONS = { one: "session", many: "sessions" };
const capital = (word) => word.charAt(0).toUpperCase() + word.slice(1);
// A rate's change in points, as the topic chart words it: "+3 pts",
// "−1 pt", "±0 pts".
const pointsChange = (delta) => {
  const n = Math.round(delta * 100);
  const sign = n > 0 ? "+" : n < 0 ? "−" : "±";
  return `${sign}${Math.abs(n)} ${Math.abs(n) === 1 ? "pt" : "pts"}`;
};

// Keeps a tooltip 8px inside the window, never against its edge.
const KEEP_IN_VIEW = {
  popper: {
    modifiers: [{ name: "preventOverflow", options: { padding: 8 } }],
  },
};

// A new topic, a missing tool, a cheaper route or a change in the mix has
// no fix that a simulation can test.
const NO_SIMULATION = new Set(["new", "unmet", "cost", "mix_changed"]);

// The goal's tooltip: why it is there, as the server says it ("Suggested
// goal: the 92% of the week before."), else that it is suggested.
const goalTip = (why) =>
  why
    ? `Suggested goal: ${String(why).replace(/\.?$/, ".")}`
    : "Suggested goal";

// The live lead's way into its saved explanation, by the measure's
// direction. A worse move keeps its literal words: "Why it dropped" where
// higher is better, "Why it rose" where lower is better. A better move reads
// as the improvement it is. With no direction known, the move is named as
// it went.
function leadWhyLabel(delta, higherIsBetter) {
  if (!Number.isFinite(delta) || delta === 0) return "Why it changed";
  const fell = delta < 0;
  if (higherIsBetter == null) return fell ? "Why it dropped" : "Why it rose";
  const worse = higherIsBetter ? fell : !fell;
  if (!worse) return "Why it improved";
  return fell ? "Why it dropped" : "Why it rose";
}

// "Down 31 points from 92% (previous 7 days)": which way, how far and what
// the change is measured against. `shown` is the chip's own amount ("31" on
// a rate, "$0.012" on any other measure), so the two always agree.
function changeTip(delta, previous, unit, comparison, shown) {
  const size =
    unit === "pct" ? `${shown} ${shown === "1" ? "point" : "points"}` : shown;
  const from = Number.isFinite(previous)
    ? ` from ${metric(previous, unit)}`
    : "";
  const against = comparison
    ? ` (${comparison.charAt(0).toLowerCase()}${comparison.slice(1)})`
    : "";
  return `${delta < 0 ? "Down" : "Up"} ${size}${from}${against}`;
}

/**
 * The change since the comparison, as a toned chip: grey where nothing tested
 * it (money, time, a score), and its tooltip says so. `compact` reads "↓ 31"
 * for a rate, and its tooltip says the direction, the points and the value
 * before. With `onWhy` the chip stays text but opens the explainer, its
 * tooltip ending with `whyTip` ("See why this changed: Prompt v2.4 ·
 * Likely"); it sits inside the row's link, so it stops the row's click.
 */
export function Delta({
  reading,
  measure,
  comparison,
  compact = false,
  onWhy = null,
  whyTip = "",
}) {
  const { delta, previous } = reading;
  if (!Number.isFinite(delta) || Math.abs(delta) < 1e-8) return null;
  const positive = measure.higher_is_better ? delta > 0 : delta < 0;
  const tested = isTested(reading, measure.unit);
  const grey = !tested || measure.higher_is_better == null;
  const tone = grey
    ? "text.secondary"
    : positive
      ? "success.main"
      : "error.main";
  const full = deltaText(delta, measure.unit);
  // A compact rate drops its " pp": "↓ 31".
  const text = compact && full.endsWith(" pp") ? full.slice(0, -3) : full;
  // A saved report keeps its "Previous report · 92%". A compact chip's tip
  // reads the chip's own amount, after its arrow.
  const changed = compact
    ? changeTip(delta, previous, measure.unit, comparison, text.slice(2))
    : `${comparison || "Previous report"} · ${metric(previous, measure.unit)}`;
  const tip = [changed, !tested && UNTESTED_CHANGE, onWhy && whyTip]
    .filter(Boolean)
    .join(". ");
  const go = (event) => {
    event.preventDefault();
    event.stopPropagation();
    onWhy();
  };
  const hit = onWhy
    ? {
        role: "link",
        tabIndex: 0,
        "data-testid": "why-delta-link",
        onClick: go,
        onKeyDown: (event) => {
          if (event.key === "Enter") go(event);
        },
      }
    : {};
  return (
    <Tooltip title={tip} arrow slotProps={KEEP_IN_VIEW}>
      <Box
        component="span"
        {...hit}
        sx={{
          ...(onWhy && {
            cursor: "pointer",
            "&:hover": { textDecoration: "underline" },
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "border.focus",
            },
          }),
          fontSize: 10,
          fontWeight: 500,
          borderRadius: "4px",
          px: 0.75,
          py: 0.25,
          whiteSpace: "nowrap",
          color: tone,
          bgcolor: (t) =>
            alpha(
              grey
                ? t.palette.text.secondary
                : positive
                  ? t.palette.success.main
                  : t.palette.error.main,
              0.08,
            ),
        }}
      >
        {text}
      </Box>
    </Tooltip>
  );
}
Delta.propTypes = {
  comparison: PropTypes.string,
  reading: PropTypes.object.isRequired,
  measure: PropTypes.object.isRequired,
  compact: PropTypes.bool,
  /** Opens the explainer for this change. */
  onWhy: PropTypes.func,
  /** What it opens, said after the change in the tooltip. */
  whyTip: PropTypes.string,
};

/**
 * A change too small to call out, or one the server can't tell from the usual
 * ups and downs (`shownChange` false): grey, with a sign for the arrow the
 * others have. One that nothing tested keeps its arrow.
 */
export function QuietChange({ reading, unit, variant = "s1" }) {
  const text = deltaText(reading.delta, unit);
  return (
    <Typography
      component="span"
      variant={variant}
      color="text.secondary"
      title={greyTip(reading, unit)}
    >
      {isTested(reading, unit) ? signedChange(text) : text}
    </Typography>
  );
}
QuietChange.propTypes = {
  /** The topic's measure: its `delta`, `significant` and `q`. */
  reading: PropTypes.object.isRequired,
  unit: PropTypes.string,
  variant: PropTypes.string,
};

/**
 * One topic chip ("New", "No tool"…). Unknown ids draw nothing. A saved
 * report's New means new since the last report, so it takes no live tip.
 */
export function TopicChip({ id, tip, dense = false, live = false }) {
  const label = CHIP_LABELS[id];
  if (!label) return null;
  const worse = id === "got_worse";
  const chip = (
    <Box
      component="span"
      sx={{
        ...caption,
        px: dense ? 0.5 : 0.75,
        borderRadius: "4px",
        whiteSpace: "nowrap",
        flexShrink: 0,
        color: worse ? "error.main" : "text.secondary",
        bgcolor: worse
          ? (t) => alpha(t.palette.error.main, 0.08)
          : "action.hover",
      }}
    >
      {label}
    </Box>
  );
  const title = tip || (live || id !== "new" ? CHIP_TIPS[id] : null);
  return title ? (
    <Tooltip title={title} arrow describeChild>
      {chip}
    </Tooltip>
  ) : (
    chip
  );
}
TopicChip.propTypes = {
  id: PropTypes.string.isRequired,
  tip: PropTypes.string,
  dense: PropTypes.bool,
  live: PropTypes.bool,
};

// What the lead's chart draws: the selected measure a day when the server
// sends it, else the topic's units a day over the server's 14 days.
// A rate read from only a few units a day reads as a jump (0% on one session):
// such days are left out of the line, as the topic's own chart leaves them out,
// and under filters those of any other measure too.
function trendOf(topic, measure, units) {
  const read = topic.daily.filter((d) => Number.isFinite(d.value));
  const strict = topic.filtered || (topic.live && measure.unit === "pct");
  const observations = read.filter(
    (d) => !(strict && readingsOf(d, d.sessions) < FEW_ROWS),
  );
  // A story that counts draws its units a day against its count goal, over
  // whole days only: today's part day would read as the problem vanishing.
  if (topic.countValue)
    return {
      points: wholeDays(topic.trend ?? topic.sparkline),
      unit: "count",
      label: `${capital(units.many)} a day`,
      daily: false,
      goal: Number.isFinite(topic.countGoal) ? topic.countGoal : null,
    };
  if (observations.length >= 2)
    return {
      points: observations,
      unit: measure.unit,
      label: measure.label,
      daily: true,
      thin: observations.length < read.length,
    };
  return {
    points: topic.trend ?? topic.sparkline,
    unit: "count",
    label: `Daily ${units.many}`,
    daily: false,
  };
}

// The value axis. A rate has a gridline every 10 points, so a goal of 90%
// sits on one: all labelled up to six lines, else every other one (the top
// one always). Any other measure has five lines, three of them labelled.
function axisTicks(lo, hi, unit) {
  if (unit !== "pct")
    return [0, 0.25, 0.5, 0.75, 1].map((f, i) => ({
      value: lo + f * (hi - lo),
      label: i % 2 === 0,
    }));
  const steps = Math.max(1, Math.round((hi - lo) * 10));
  return Array.from({ length: steps + 1 }, (_, k) => ({
    value: Math.round((lo + k / 10) * 10) / 10,
    label: steps <= 6 || (steps - k) % 2 === 0,
  }));
}

// After Simulate has tried a fix, the lead's chart goes on past its last day
// into a shaded test zone, with a dashed green line to the result in the
// chart's own unit: the rate with the fix, or, for a story that counts, the
// units a day that are left once the fix passes its share of them. Null
// where the result has no such reading (a rate that is better lower), and where
// a few cases were tried: they say nothing of all the topic's.
const FIX_DAYS = 4;
const FIX_CASES = 30;
const DAY_MS = 86400000;
function fixReading(tried, unit, topic, measure) {
  if (!tried || !Number.isFinite(tried.with_fix)) return null;
  if (!(tried.cases >= FIX_CASES)) return null;
  if (topic.countValue)
    return unit === "count" && Number.isFinite(topic.countValue.now)
      ? topic.countValue.now * (1 - tried.with_fix)
      : null;
  return unit === "pct" && measure.higher_is_better !== false
    ? tried.with_fix
    : null;
}

function Trend({ topic, measure, units, fix = null }) {
  const theme = useTheme();
  const [cursor, setCursor] = useState(null);
  const {
    points,
    unit,
    label,
    daily,
    thin = false,
    goal: countGoal = null,
  } = trendOf(topic, measure, units);
  const live = Boolean(topic.live);
  // A saved report draws its daily sessions behind the line; a live chart
  // draws the line alone.
  const withBars = daily && !live;
  const peakSessions = withBars
    ? Math.max(
        0,
        ...points.map((p) => (Number.isFinite(p.sessions) ? p.sessions : 0)),
      )
    : 0;
  const color = seriesColor(theme, 0);
  const previous = daily ? topic.measure.previous : null;
  const goal = daily
    ? Number.isFinite(topic.goal)
      ? topic.goal
      : null
    : countGoal;
  const reference = goal ?? previous;
  if (points.length < 2)
    return (
      <Stack gap={1} justifyContent="center" sx={{ flex: 1, py: 2 }}>
        <Typography variant="s1" color="text.secondary">
          {formatCount(topic.sessions)} {units.many}
        </Typography>
        <OutcomeBar topic={topic} max={topic.sessions || 1} />
      </Stack>
    );
  const fixValue = fixReading(fix, unit, topic, measure);
  const fixed = fixValue != null;
  const values = points.map((p) => p.value);
  if (Number.isFinite(reference)) values.push(reference);
  if (fixed) values.push(fixValue);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const margin = (max - min) * 0.14 || Math.max(max * 0.1, 0.05);
  const lo =
    unit === "count"
      ? 0
      : unit === "pct"
        ? Math.max(0, Math.floor((min - margin) * 10) / 10)
        : unit === "number"
          ? min - margin
          : Math.max(0, min - margin);
  const hi =
    unit === "pct"
      ? Math.min(1, Math.ceil((max + margin) * 10) / 10)
      : max + margin;
  const ticks = axisTicks(lo, hi, unit);
  const tickLabels = ticks.filter((t) => t.label);
  const widest = tickLabels
    .map((t) => metric(t.value, unit))
    .reduce((a, b) => (b.length > a.length ? b : a), "");
  const start = Date.parse(points[0].date),
    duration = Date.parse(points.at(-1).date) - start;
  // The test zone takes FIX_DAYS more days on the right.
  const reach = duration + (fixed ? FIX_DAYS * DAY_MS : 0);
  const xAt = (time) => (reach ? (596 * (time - start)) / reach + 2 : 300);
  const x = (p) => xAt(Date.parse(p.date));
  const y = (v) => 4 + 132 * (1 - (v - lo) / (hi - lo || 1));
  const coordinates = points.map((p) => [x(p), y(p.value)]);
  const last = points.length - 1;
  const zoneX = x(points[last]);
  // From the last reading to the result, easing in as the design draws it.
  const fixPath = fixed
    ? Array.from({ length: FIX_DAYS + 1 }, (_, k) => {
        const from = points[last].value;
        const eased = 1 - (1 - k / FIX_DAYS) ** 2;
        return [
          xAt(Date.parse(points[last].date) + k * DAY_MS),
          y(from + (fixValue - from) * eased),
        ];
      })
    : null;
  const zoneRight = `${100 - (100 * zoneX) / 600}%`;
  const index = cursor == null ? last : Math.min(last, cursor);
  const active = points[index];
  // On a recorded release's day the readout names it, as the topic chart's
  // does ("Dec 10 · Prompt v2.4 · 93%"), on every chart that draws its
  // marker (a daily measure, or a story's count).
  const releasedThen =
    (daily || Boolean(topic.countValue)) &&
    topic.marker?.release &&
    topic.marker.date === active.date &&
    topic.marker.label
      ? ` · ${topic.marker.label}`
      : "";
  const valueText = `${shortDay(active.date)}${releasedThen} · ${metric(active.value, unit)}`;
  // A story that counts is better lower, whatever the measure.
  const hib = topic.countValue ? false : measure.higher_is_better;
  // A live line turns red only for a change big enough for its chip, so the
  // line, the number and the chip agree; a count, once it is over its goal.
  const belowTarget = topic.countValue
    ? Number.isFinite(countGoal) && topic.countValue.now > countGoal
    : Number.isFinite(previous) &&
      hib != null &&
      (hib ? topic.measure.value < previous : topic.measure.value > previous) &&
      (live
        ? strongChange(topic.measure, measure.unit)
        : isTested(topic.measure, measure.unit));
  const line = belowTarget ? theme.palette.error.main : color;
  const onset =
    (daily || Boolean(topic.countValue)) &&
    topic.marker &&
    points.find((p) => p.date === topic.marker.date);
  // Where the line takes the alarm colour: at the release, or else (live)
  // after the last reading on the right side of the goal or of the value
  // before, so a stretch that was fine is never drawn as the problem.
  let cut = onset ? points.indexOf(onset) : 0;
  if (!onset && live && belowTarget && Number.isFinite(reference)) {
    const fine = (v) => (hib ? v >= reference : v <= reference);
    cut = points.reduce((at, p, i) => (fine(p.value) ? i : at), -1) + 1;
  }
  const marked = Boolean(onset) && cut > 0;
  // A release turns the line at its own day, where its marker stands (it
  // turned a day early before); else the highlighted segment starts at the
  // last reading on the right side.
  const beforeChange = marked
    ? Math.min(last, cut)
    : Math.min(last, Math.max(0, cut - 1));
  const fraction = (p) => `${(100 * x(p)) / 600}%`;
  // The goal is a stat beside the title and a label on its line, so the
  // caption row names only the chart's span. The row stays as it is while
  // the chart is read point by point: the day's numbers float by the line.
  const quiet = goal != null;
  // The day before the one read, for its change in points; under half a
  // point it says nothing, as the topic chart does (charts.js:339).
  const before = index > 0 ? points[index - 1] : null;
  const dayChange =
    unit === "pct" &&
    before &&
    Number.isFinite(before.value) &&
    Math.abs(active.value - before.value) >= 0.005
      ? pointsChange(active.value - before.value)
      : null;
  // The days the chart draws, first to last: they stay the server's 14 at
  // most, whatever period the number beside the title is of.
  const span =
    live &&
    Number.isFinite(duration) &&
    `${quiet || daily ? "Daily, " : ""}${drawnDays(points[0].date, points[last].date)}`;
  const heading = [
    !quiet && label,
    span,
    thin &&
      `days of fewer than ${FEW_ROWS} ${units.many} are too few for ${unit === "pct" ? "a rate" : "a number"}`,
  ]
    .filter(Boolean)
    .join(" · ");
  // The label sits above the goal line, or below it when the line ends just
  // above the goal, so the two never overlap.
  const goalY = goal == null ? 0 : y(goal);
  const goalBelow =
    goal != null &&
    y(points[last].value) < goalY &&
    goalY - y(points[last].value) < 14;
  return (
    <Box
      sx={{
        flex: 1,
        display: "flex",
        flexDirection: "column",
        mt: 1,
        // The plot itself is 184px tall on a wide screen, as designed.
        minHeight: { xs: 156, md: 232 },
      }}
    >
      <Stack
        {...horizontal}
        justifyContent="space-between"
        sx={{ ...caption, mb: 0.75, minHeight: 18 }}
      >
        {heading && <span>{heading}</span>}
        {goal == null && Number.isFinite(reference) && (
          <span>
            {topic.comparison || "Previous report"} · {metric(reference, unit)}
          </span>
        )}
      </Stack>
      <Box sx={{ display: "flex", gap: 1, flex: 1, py: 0.5 }}>
        <Box
          sx={{
            ...caption,
            position: "relative",
            textAlign: "right",
            minWidth: 32,
          }}
        >
          {/* Holds the column at its widest label; the labels sit on their
              lines. */}
          <Box
            component="span"
            aria-hidden
            sx={{
              display: "block",
              height: 0,
              overflow: "hidden",
              visibility: "hidden",
              whiteSpace: "nowrap",
            }}
          >
            {widest}
          </Box>
          {tickLabels.map((tick) => (
            <Box
              key={tick.value}
              component="span"
              sx={{
                position: "absolute",
                right: 0,
                top: `${(100 * y(tick.value)) / 140}%`,
                transform: "translateY(-50%)",
                whiteSpace: "nowrap",
              }}
            >
              {metric(tick.value, unit)}
            </Box>
          ))}
        </Box>
        <Box
          role="slider"
          tabIndex={0}
          aria-label={label}
          aria-valuemin={1}
          aria-valuemax={points.length}
          aria-valuenow={index + 1}
          aria-valuetext={valueText}
          onPointerMove={(event) => {
            const box = event.currentTarget.getBoundingClientRect();
            const at = ((event.clientX - box.left) * 600) / box.width;
            setCursor(
              points.reduce(
                (best, p, i) =>
                  Math.abs(x(p) - at) < Math.abs(x(points[best]) - at)
                    ? i
                    : best,
                0,
              ),
            );
          }}
          onPointerLeave={() => setCursor(null)}
          onBlur={() => setCursor(null)}
          onKeyDown={(event) => {
            const next = {
              ArrowLeft: index - 1,
              ArrowDown: index - 1,
              ArrowRight: index + 1,
              ArrowUp: index + 1,
              Home: 0,
              End: last,
            }[event.key];
            if (next != null) {
              event.preventDefault();
              setCursor(Math.min(last, Math.max(0, next)));
            }
          }}
          sx={{
            flex: 1,
            position: "relative",
            cursor: "crosshair",
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "border.focus",
            },
          }}
        >
          <Box
            component="svg"
            aria-hidden="true"
            viewBox="0 0 600 140"
            preserveAspectRatio="none"
            sx={{
              position: "absolute",
              inset: 0,
              width: "100%",
              height: "100%",
              overflow: "visible",
            }}
          >
            {ticks.map((tick) => (
              <line
                key={tick.value}
                x1="0"
                x2="600"
                y1={y(tick.value)}
                y2={y(tick.value)}
                stroke={theme.palette.divider}
                strokeDasharray="4 3"
                vectorEffect="non-scaling-stroke"
              />
            ))}
            {fixed && (
              <rect
                data-testid="hero-test-zone"
                x={zoneX}
                y="0"
                width={600 - zoneX}
                height="140"
                fill={theme.palette.action.hover}
              />
            )}
            {peakSessions > 0 &&
              points.map((point) => {
                if (!Number.isFinite(point.sessions) || point.sessions <= 0)
                  return null;
                const height = (34 * point.sessions) / peakSessions;
                const width = Math.min(22, 345 / points.length);
                const center = Math.min(
                  600 - width / 2,
                  Math.max(width / 2, x(point)),
                );
                return (
                  <rect
                    key={point.date}
                    x={center - width / 2}
                    y={136 - height}
                    width={width}
                    height={height}
                    rx={2}
                    fill={theme.palette.status.neutral.border}
                    opacity={point === active ? 0.8 : 0.4}
                  />
                );
              })}
            {Number.isFinite(reference) && (
              <line
                x1="0"
                x2="600"
                y1={y(reference)}
                y2={y(reference)}
                stroke={theme.palette.text.secondary}
                strokeDasharray="5 4"
                vectorEffect="non-scaling-stroke"
              />
            )}
            {cut > 0 && (
              <path
                d={smoothPath(coordinates, 0, beforeChange)}
                stroke={color}
                fill="none"
                strokeWidth="2"
                strokeLinejoin="round"
                vectorEffect="non-scaling-stroke"
              />
            )}
            {marked && (
              <line
                x1={x(onset)}
                x2={x(onset)}
                y1="0"
                y2="140"
                stroke={theme.palette.text.secondary}
                strokeDasharray="3 3"
                vectorEffect="non-scaling-stroke"
              />
            )}
            <path
              d={smoothPath(coordinates, beforeChange, last)}
              data-testid="hero-line-now"
              data-from={points[beforeChange]?.date}
              stroke={line}
              strokeWidth="2"
              strokeLinejoin="round"
              strokeLinecap="round"
              fill="none"
              vectorEffect="non-scaling-stroke"
            />
            {fixed && (
              <path
                d={smoothPath(fixPath)}
                data-testid="hero-fix-line"
                data-value={fixValue}
                stroke={theme.palette.success.main}
                strokeWidth="2"
                strokeDasharray="5 4"
                strokeLinecap="round"
                fill="none"
                vectorEffect="non-scaling-stroke"
              />
            )}
            {cursor != null && (
              <line
                x1={x(active)}
                x2={x(active)}
                y1="0"
                y2="140"
                stroke={theme.palette.text.disabled}
                strokeDasharray="3 2"
              />
            )}
          </Box>
          {goal != null && (
            <Box
              aria-hidden
              sx={{
                ...caption,
                position: "absolute",
                // Before the test zone, which the goal line runs on into.
                right: fixed ? zoneRight : 0,
                top: `${(100 * goalY) / 140}%`,
                transform: goalBelow
                  ? "translateY(3px)"
                  : "translateY(calc(-100% - 3px))",
                px: 0.5,
                lineHeight: 1.3,
                bgcolor: "background.paper",
                pointerEvents: "none",
              }}
            >
              Goal
            </Box>
          )}
          {marked && (
            <Tooltip
              title={
                topic.marker.release
                  ? `${topic.marker.label} · ${shortDay(onset.date)}`
                  : `First seen in this sample on ${shortDay(onset.date)}`
              }
              arrow
            >
              <Box
                onPointerMove={(event) => {
                  // Over its label the chart reads the release's own day,
                  // not the day the label happens to cover.
                  event.stopPropagation();
                  setCursor(cut);
                }}
                sx={{
                  ...caption,
                  position: "absolute",
                  left: fraction(onset),
                  top: 0,
                  px: 0.5,
                  maxWidth: "42%",
                  bgcolor: "background.paper",
                  pointerEvents: "auto",
                  whiteSpace: "nowrap",
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  transform: x(onset) > 335 ? "translateX(-100%)" : "none",
                }}
              >
                {topic.marker.label}
                {!topic.marker.release && " · first seen"}
              </Box>
            </Tooltip>
          )}
          <Box
            sx={{
              position: "absolute",
              width: 8,
              height: 8,
              borderRadius: "50%",
              // The dot takes the colour of the stretch it sits on.
              bgcolor: index < cut ? color : line,
              border: "1.5px solid",
              borderColor: "background.paper",
              left: fraction(active),
              top: `${(100 * y(active.value)) / 140}%`,
              transform: "translate(-50%,-50%)",
            }}
          />
          {fixed && (
            <Box
              aria-hidden
              sx={{
                position: "absolute",
                width: 8,
                height: 8,
                borderRadius: "50%",
                bgcolor: "success.main",
                left: `${(100 * fixPath[FIX_DAYS][0]) / 600}%`,
                top: `${(100 * fixPath[FIX_DAYS][1]) / 140}%`,
                transform: "translate(-50%,-50%)",
              }}
            />
          )}
          {/* The day read: its date, value, change on the day before and
              volume, in a tip beside the crosshair, as the design's chart
              does. The slider's value text says the same. */}
          {cursor != null && (
            <Box
              aria-hidden
              data-testid="trend-tip"
              sx={{
                ...caption,
                position: "absolute",
                top: 4,
                left: fraction(active),
                transform:
                  x(active) > 420
                    ? "translateX(calc(-100% - 12px))"
                    : "translateX(12px)",
                px: 1,
                py: 0.75,
                bgcolor: "background.paper",
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "6px",
                pointerEvents: "none",
                whiteSpace: "nowrap",
              }}
            >
              <Box sx={{ color: "text.primary", fontWeight: 500 }}>
                {`${shortDay(active.date)}${releasedThen}`}
              </Box>
              <Box>
                {`${label} `}
                <Box component="b" sx={{ color: "text.primary" }}>
                  {metric(active.value, unit)}
                </Box>
              </Box>
              {dayChange && <Box>{`${dayChange} vs the day before`}</Box>}
              {daily && Number.isFinite(active.sessions) && (
                <Box>{`${formatCount(active.sessions)} ${units.many}`}</Box>
              )}
            </Box>
          )}
        </Box>
      </Box>
      <Stack
        {...horizontal}
        justifyContent="space-between"
        // The days end where the test zone starts.
        sx={{ ...caption, ml: 5, pr: fixed ? zoneRight : 0 }}
      >
        <span>{shortDay(points[0].date)}</span>
        {points.length > 4 && (
          <span>{shortDay(points[Math.floor(last / 2)].date)}</span>
        )}
        <span>{shortDay(points[last].date)}</span>
      </Stack>
    </Box>
  );
}
Trend.propTypes = {
  topic: PropTypes.object.isRequired,
  measure: PropTypes.object.isRequired,
  units: PropTypes.object.isRequired,
  // What Simulate found for the lead's fix, once a run has a result.
  fix: PropTypes.object,
};

// One narrow bar a day, spread across the card.
function DayBars({ days, color, label, marker = null }) {
  const top = Math.max(1, ...days.map((d) => d.value));
  const width = `min(24px, ${100 / (2 * days.length)}%)`;
  // A release the card's topic shipped on one of its days: a dashed line
  // just before that day's bar, as the design's card bars draw it.
  const release = marker?.release ? marker : null;
  return (
    <Stack
      direction="row"
      alignItems="end"
      justifyContent="space-between"
      role={label ? "img" : undefined}
      aria-label={label}
      sx={{ height: 30, width: "100%" }}
    >
      {days.map((d) => (
        <React.Fragment key={d.date}>
          {release && release.date === d.date && (
            <Box
              data-testid="card-release"
              title={`${release.label} · ${shortDay(d.date)}`}
              sx={{
                alignSelf: "stretch",
                flexShrink: 0,
                borderLeft: "1px dashed",
                borderColor: "text.tertiary",
              }}
            />
          )}
          <Box
            title={`${shortDay(d.date)} · ${d.value}`}
            sx={{
              width,
              flexShrink: 0,
              bgcolor: color,
              borderRadius: "2px 2px 0 0",
              height: `${(100 * d.value) / top}%`,
            }}
          />
        </React.Fragment>
      ))}
    </Stack>
  );
}
DayBars.propTypes = {
  days: PropTypes.array.isRequired,
  color: PropTypes.string.isRequired,
  label: PropTypes.string,
  /** The card's release: `{ date, label, release }`; drawn when `release`. */
  marker: PropTypes.object,
};

// A card's ⋯ menu. It sits beside the card's button, never inside it, so
// opening it never opens the topic.
const stop = (event) => event.stopPropagation();

// A side card's big number, with what it is in its tooltip.
function BigNumber({ tip = null, children }) {
  const value = (
    <Box sx={number} data-testid="card-number">
      {children}
    </Box>
  );
  if (!tip) return value;
  return (
    <Tooltip title={tip} arrow describeChild slotProps={KEEP_IN_VIEW}>
      {value}
    </Tooltip>
  );
}
BigNumber.propTypes = {
  tip: PropTypes.string,
  children: PropTypes.node,
};

// A drop's title, as the design heads a grouping's generated drop card:
// "Neutral down 3 points" on a rate, the size of the change otherwise.
function dropTitle(name, value) {
  const delta = Number.isFinite(value.delta)
    ? value.delta
    : value.now - value.before;
  const way = delta < 0 ? "down" : "up";
  if (value.unit !== "pct")
    return `${name} ${way} ${metric(Math.abs(delta), value.unit)}`;
  // The points between the two rounded rates the card prints (74% and 70%
  // read "down 4 points", even when 73.9 to 70.4 is 3.5).
  const shown =
    Number.isFinite(value.now) && Number.isFinite(value.before)
      ? Math.round(value.now * 100) - Math.round(value.before * 100)
      : null;
  const n = Math.abs(shown ?? Math.round(delta * 100));
  return `${name} ${way} ${n} ${n === 1 ? "point" : "points"}`;
}

// A drop's line, as the design's side card draws it: the measure a day
// across the card in red (grey for one that nothing tested), what it was
// before printed at its start and a dot on the last day (the value now is the
// card's big number).
const DROP_W = 100;
const DROP_H = 32;
function DropLine({ days, before, unit, label }) {
  const theme = useTheme();
  const points = days
    .map((d, i) => [d.value, i])
    .filter(([value]) => Number.isFinite(value));
  if (points.length < 2) return null;
  const read = points.map(([value]) => value);
  if (Number.isFinite(before)) read.push(before);
  const pad = (Math.max(...read) - Math.min(...read)) * 0.1 || 0.01;
  const lo = Math.min(...read) - pad;
  const hi = Math.max(...read) + pad;
  const x = (i) => (DROP_W * i) / Math.max(1, days.length - 1);
  const y = (value) => (DROP_H * (hi - value)) / (hi - lo);
  const [lastValue, lastIndex] = points.at(-1);
  const color = isTested(null, unit)
    ? theme.palette.error.main
    : theme.palette.text.secondary;
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={0.75}
      role="img"
      aria-label={label}
      data-testid="card-drop-line"
      sx={{ width: "100%" }}
    >
      {Number.isFinite(before) && (
        <Box sx={{ ...caption, flexShrink: 0 }} data-testid="card-drop-was">
          {metric(before, unit)}
        </Box>
      )}
      <Box sx={{ position: "relative", flex: 1, height: DROP_H }}>
        <Box
          component="svg"
          viewBox={`0 0 ${DROP_W} ${DROP_H}`}
          preserveAspectRatio="none"
          aria-hidden="true"
          sx={{ width: "100%", height: DROP_H, display: "block" }}
        >
          <path
            d={smoothPath(points.map(([value, i]) => [x(i), y(value)]))}
            fill="none"
            stroke={color}
            strokeWidth={2}
            strokeLinecap="round"
            vectorEffect="non-scaling-stroke"
          />
        </Box>
        <Box
          aria-hidden="true"
          sx={{
            position: "absolute",
            left: `${(100 * x(lastIndex)) / DROP_W}%`,
            top: `${(100 * y(lastValue)) / DROP_H}%`,
            width: 6,
            height: 6,
            borderRadius: "50%",
            bgcolor: color,
            transform: "translate(-50%, -50%)",
          }}
        />
      </Box>
    </Stack>
  );
}
DropLine.propTypes = {
  // The measure a day: `{ date, value }`.
  days: PropTypes.array.isRequired,
  before: PropTypes.number,
  unit: PropTypes.string,
  label: PropTypes.string,
};

// A peak's two bars: the share of that ask, then of everyone (or a group's
// value, then the rest of its topic's).
function PeakBars({ peak, labels = ["That ask", "All"] }) {
  const rows = [
    [labels[0], peak.now, "status.danger.solid"],
    [labels[1], peak.before, "border.strong"],
  ];
  // A rate fills its share of the track; any other value its part of the
  // larger of the two.
  const top =
    peak.unit && peak.unit !== "pct"
      ? Math.max(Math.abs(peak.now) || 0, Math.abs(peak.before) || 0) || 1
      : 1;
  // The names take the room the longer one needs (a group such as
  // "Concierge 3.1" is not cut short), up to a third of the card; both bars
  // start at the same place.
  return (
    <Box
      sx={{
        width: "100%",
        display: "grid",
        gridTemplateColumns: "minmax(36px, max-content) minmax(0, 1fr)",
        alignItems: "center",
        columnGap: 0.75,
        rowGap: 0.25,
      }}
    >
      {rows.map(([label, value, color]) => (
        <React.Fragment key={label}>
          <Tooltip title={label} arrow placement="top-start">
            <Box
              sx={{
                ...caption,
                maxWidth: 120,
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
              }}
            >
              {label}
            </Box>
          </Tooltip>
          <Box sx={{ height: 6, bgcolor: "action.hover" }}>
            <Box
              sx={{
                height: 6,
                borderRadius: "2px",
                bgcolor: color,
                width: `${Math.min(100, (100 * Math.abs(Number(value) || 0)) / top)}%`,
              }}
            />
          </Box>
        </React.Fragment>
      ))}
    </Box>
  );
}
PeakBars.propTypes = {
  peak: PropTypes.object.isRequired,
  // The two bars' names: the group, then what it is set against.
  labels: PropTypes.arrayOf(PropTypes.string),
};

function CardMenu({ topic }) {
  const [anchor, setAnchor] = useState(null);
  const copy = async () => {
    setAnchor(null);
    const copied = await copyToClipboard(featureRequest(topic));
    // The same words as the row's ⋯ and the Fix first row.
    enqueueSnackbar(
      copied
        ? `Copied a feature request for ${topic.name}`
        : "Could not copy the feature request.",
      { variant: copied ? "success" : "error" },
    );
  };
  return (
    <>
      <Tooltip title="More" arrow>
        <IconButton
          size="small"
          aria-label={`${topic.name} actions`}
          aria-haspopup="menu"
          aria-expanded={Boolean(anchor)}
          onClick={(event) => setAnchor(event.currentTarget)}
          sx={{ color: "text.secondary" }}
        >
          <Iconify icon="solar:menu-dots-bold" width={14} />
        </IconButton>
      </Tooltip>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <MenuItem onClick={copy}>
          <ListItemIcon>
            <Iconify icon="solar:copy-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Copy feature request</ListItemText>
        </MenuItem>
      </Menu>
    </>
  );
}
CardMenu.propTypes = { topic: PropTypes.object.isRequired };

// The share of a topic's sessions that ended resolved: the measure itself
// when it is the resolution rate, so the card and the table agree.
function resolvedShare(topic, measure) {
  if (measure.id === "resolution_rate" && Number.isFinite(topic.measure.value))
    return topic.measure.value;
  if (!topic.outcomes || !topic.sessions) return null;
  return (topic.outcomes.resolved ?? 0) / topic.sessions;
}

// What Simulate found when it tried a fix on the topic's failing cases, as
// the design words it: "88% with fix · was 61%" (the cases' pass rate with
// the winning change, and before it).
const simulationLine = (tried) =>
  `${metric(tried.with_fix, "pct")} with fix · was ${metric(tried.was, "pct")}`;
// A card whose fix can be tried: Simulate fix until a run has a result, then
// the topic's fix plan.
const FIX_ACTIONS = new Set(["simulate_fix", "fix_plan"]);
// The cards the server's title gives a reason after the topic's name.
const REASONED = new Set(["concentration", "peaks", "grew", "fewer"]);
function reasonOf({ name, cardTitle }) {
  const title = String(cardTitle ?? "");
  if (!title.startsWith(name)) return title || null;
  return capital(title.slice(name.length).replace(/^:?\s+/, "")) || null;
}
// What a peak's sessions share, where the grouping says it.
const PEAK_SAYS = { short: "have this fault, ", feel: "feel this way, " };
// How strong a live card's daily bars are drawn: the design's soft bars.
const SOFT_BARS = 0.35;

function SimulationResult({ tried }) {
  return (
    <Stack
      {...horizontal}
      gap={0.5}
      title="Test run, not live"
      data-testid="card-simulation"
      sx={{ typography: "s1", color: "status.success.fg" }}
    >
      <Iconify icon="solar:check-circle-linear" width={13} />
      {simulationLine(tried)}
    </Stack>
  );
}
SimulationResult.propTypes = { tried: PropTypes.object.isRequired };

function Side({
  topic,
  measure,
  volume,
  onOpen,
  units,
  onFix,
  onFixPlan,
  simulateReady = true,
  onHover,
}) {
  const theme = useTheme();
  const color = seriesColor(theme, 0);
  const { kind, live } = topic;
  // A live card's daily bars are the design's soft chart bars, a light tint
  // of the series colour in light and dark; a saved report's keep theirs.
  const barColor = live ? alpha(color, SOFT_BARS) : color;
  const fresh = kind === "new";
  const unmet = kind === "unmet";
  // The server's 14 days, whatever the period.
  const days = topic.trend ?? topic.sparkline;
  const values = days.slice(-14);
  // A server card says what its figure is. Without one (a saved report, or
  // a ranking made from the topics alone) the first card shows volume.
  const byVolume = kind ? kind === "grew" || kind === "fewer" : volume;
  const counted =
    !fresh && !unmet && (Boolean(byVolume) || topic.measure.value == null);
  // A missing tool reads the selected measure; its resolved share stands in
  // only when that measure is the resolution rate or has no value here.
  const measured =
    unmet &&
    measure.id !== "resolution_rate" &&
    Number.isFinite(topic.measure.value);
  const story = [topic.tooltip, topic.filteredNote].filter(Boolean).join(" ");
  // The card's one chip, from the server; the drop itself is the delta chip.
  // A live cost card shows none: its title says the cost ("…on a cheaper
  // route"), and the design drops a kind chip that repeats it.
  const chips =
    live && kind === "cost"
      ? []
      : topic.chip
        ? shownChips([topic.chip], ["got_worse"])
        : topic.chips.includes("new")
          ? ["new"]
          : [];
  const menu = Boolean(live) && topic.action?.id === "copy_request";
  let figure;
  let chart;
  // A peak (falls short on one ask) shows the comparison it exists for:
  // that ask's share against everyone's.
  const peak =
    live && kind === "peaks" && Number.isFinite(topic.cardValue?.now)
      ? topic.cardValue
      : null;
  // A drop the server found (a rate down 3 points or more, as a grouping's
  // generated cards on How users feel are): the design's card line. Its
  // title says the drop, its number is the value now with what it was in
  // its tooltip, and its chart is the measure a day from what it was.
  const drop =
    live &&
    kind === "regression" &&
    topic.cardValue?.unit !== "count" &&
    Number.isFinite(topic.cardValue?.now) &&
    Number.isFinite(topic.cardValue?.before)
      ? topic.cardValue
      : null;
  const dropDays = drop
    ? (topic.daily ?? []).filter((d) => Number.isFinite(d.value))
    : [];
  // A concentration (one group worse than the rest of its topic) shows the
  // comparison it exists for, as a peak does: the group's value against the
  // rest's, under the server's title ("…: worst on Concierge 3.1").
  const concentrated =
    live &&
    kind === "concentration" &&
    Number.isFinite(topic.cardValue?.now) &&
    Number.isFinite(topic.cardValue?.before)
      ? topic.cardValue
      : null;
  // Why the card is here ("Worst on Concierge 3.1", "Down 42% this week"), on
  // a line of its own: after the name it was cut off.
  const reason = live && REASONED.has(kind) ? reasonOf(topic) : null;
  const group = concentrated
    ? reason?.match(/^Worst (?:on|where) (.+)/)?.[1] ?? "This group"
    : null;
  // The cheaper route says what it proposes, as the design's card line does:
  // "Same answers for less: <topic> on a cheaper route (estimated N% lower
  // cost)", the estimate only where a cheaper model already serves it.
  const route = live && kind === "cost" && topic.cardTitle;
  const title = drop ? dropTitle(topic.name, drop) : route || topic.name;
  // What the big number is, for its tooltip.
  const period = topic.periodDays === 7 ? "this week" : "in this period";
  let figureTip = live
    ? `${formatCount(topic.sessions)} ${units.many} ${period}`
    : null;
  if (peak) {
    // What the big number counts: the share of that ask's units this
    // topic holds, against its share of all. The server's line names the
    // ask as the topic list does ("…of Fix CI runs…"); the title lowers it
    // only to read as a sentence ("…peaks on fix ci").
    const ask = reason?.split("Peaks on ")[1];
    figure = [
      metric(peak.now, "pct"),
      `${PEAK_SAYS[topic.lens] ?? ""}vs ${metric(peak.before, "pct")} across all`,
    ];
    chart = (
      <PeakBars
        peak={peak}
        labels={[ask ? capital(ask) : "That ask", `All ${units.many}`]}
      />
    );
    figureTip =
      String(topic.tooltip ?? "").replace(/\.$/, "") ||
      `${metric(peak.now, "pct")} of ${ask ? `${ask} ` : "that ask's "}${units.many} end ${topic.name.toLowerCase()}, against ${metric(peak.before, "pct")} across all ${units.many}`;
  } else if (concentrated) {
    const unit = concentrated.unit || measure.unit;
    figure = [
      metric(concentrated.now, unit),
      `vs ${metric(concentrated.before, unit)} for the rest`,
    ];
    figureTip = `${measure.label} · ${group} against the rest of ${topic.name}`;
    chart = <PeakBars peak={concentrated} labels={[group, "Rest"]} />;
  } else if (drop) {
    figure = [metric(drop.now, drop.unit), "now"];
    figureTip = [
      measure.label,
      `Was ${metric(drop.before, drop.unit)}${topic.comparison ? ` (${topic.comparison.toLowerCase()})` : ""}`,
    ].join(" · ");
    chart = dropDays.length > 1 && (
      <DropLine
        days={topic.daily}
        before={drop.before}
        unit={drop.unit}
        label={`${measure.label} a day: from ${metric(drop.before, drop.unit)} to ${metric(drop.now, drop.unit)} now`}
      />
    );
  } else if (fresh) {
    const { last, days: seen, partial } = newTopicDays(days);
    if (topic.periodDays > 14)
      // Over a longer period than its two weeks of bars, one day's count
      // says little of it: the period's own does.
      figure = [formatCount(topic.sessions), `${units.many} in this period`];
    else if (last)
      figure = [
        formatCount(last.value),
        partial
          ? `${units.many} so far today`
          : `${units.many} on ${shortDay(last.date)}`,
      ];
    else figure = [formatCount(topic.sessions), units.many];
    chart = seen.length > 1 && (
      <DayBars
        days={seen}
        color={barColor}
        label={`${capital(units.many)} a day: ${seen.map((d) => formatCount(d.value)).join(", ")}`}
        marker={topic.marker}
      />
    );
  } else if (unmet) {
    if (!measured) {
      const share = resolvedShare(topic, measure);
      figure =
        share == null
          ? [formatCount(topic.sessions), units.many]
          : [metric(share, "pct"), "resolved"];
    }
    chart = <OutcomeBar topic={topic} max={topic.sessions || 1} soft muted />;
  } else if (counted) {
    const was = reason && topic.cardValue?.before;
    figure = [
      formatCount(topic.sessions),
      Number.isFinite(was)
        ? `${units.many}, was ${formatCount(was)}`
        : units.many,
    ];
  }
  // The measure's own number: what it is, and what it was before.
  if (!figure && live)
    figureTip = [
      measure.label,
      Number.isFinite(topic.measure.previous) &&
        `Was ${metric(topic.measure.previous, measure.unit)}${topic.comparison ? ` (${topic.comparison.toLowerCase()})` : ""}`,
    ]
      .filter(Boolean)
      .join(" · ");
  if (!chart && !fresh)
    chart =
      counted && values.length > 1 ? (
        <DayBars days={values} color={barColor} marker={topic.marker} />
      ) : topic.basic &&
        measure.id === "error_share" &&
        Number.isFinite(topic.measure.value) ? (
        <Box
          sx={{
            height: 10,
            borderRadius: "3px",
            display: "flex",
            width: "100%",
            overflow: "hidden",
            bgcolor: alpha(color, 0.32),
          }}
        >
          <Box
            sx={{
              ml: "auto",
              bgcolor: "status.danger.solid",
              width: `${topic.measure.value * 100}%`,
            }}
          />
        </Box>
      ) : (
        <OutcomeBar
          topic={topic}
          max={topic.sessions || 1}
          soft={Boolean(live)}
          muted={Boolean(live)}
        />
      );
  // A live card shows a change only as big as a table row would show, and
  // none when the filters leave it no before.
  const change =
    !topic.noBefore && (!live || shownChange(topic.measure, measure.unit));
  // What Simulate found for this topic's fix, once a run has a result.
  const tried = live ? topic.simulation ?? null : null;
  // The card's one action: Simulate fix where the server says a fix can be
  // tried (it opens the topic's simulate step); once tried, Fix plan (the
  // topic's Close the loop); else Open topic.
  // Where no environment can replay the cases yet, Fix plan stands in for
  // Simulate fix, as the topic's own card leaves the step out.
  const fixable = Boolean(live) && FIX_ACTIONS.has(topic.action?.id);
  const simulate = fixable && !tried && Boolean(onFix) && simulateReady;
  const planned =
    fixable && (Boolean(tried) || !simulateReady) && Boolean(onFixPlan);
  // Hovering a card marks its topic's row in the list below.
  const hover = onHover
    ? {
        onMouseEnter: () => onHover(topic.id),
        onMouseLeave: () => onHover(null),
        onFocus: () => onHover(topic.id),
        onBlur: () => onHover(null),
      }
    : {};
  return (
    <Box
      sx={{ position: "relative", display: "flex", minWidth: 0 }}
      data-card-topic={topic.id}
      {...hover}
    >
      <ButtonBase
        onClick={() => onOpen(topic)}
        aria-label={`Open topic: ${topic.name}`}
        sx={{
          ...panel,
          flex: 1,
          display: "flex",
          flexDirection: "column",
          alignItems: "stretch",
          textAlign: "left",
          p: 1.75,
          gap: 0.75,
          "&:hover": { borderColor: "text.disabled", bgcolor: "action.hover" },
          "&.Mui-focusVisible": { borderColor: "border.focus" },
        }}
      >
        <Stack {...horizontal} sx={{ pr: menu ? 3.5 : 0 }}>
          {/* The title carries the card's story too, as its chip does. */}
          <Tooltip
            title={story ? `${title}: ${story}` : title}
            arrow
            describeChild
            placement="top-start"
            slotProps={KEEP_IN_VIEW}
          >
            <Typography noWrap sx={{ ...titleStyle, flex: 1 }}>
              {title}
            </Typography>
          </Tooltip>
          {chips.map((id) => (
            <TopicChip
              key={id}
              id={id}
              tip={story || undefined}
              live={Boolean(live)}
            />
          ))}
        </Stack>
        {reason && (
          <Typography
            variant="s1"
            color="text.secondary"
            data-testid="card-reason"
            sx={{ overflowWrap: "anywhere" }}
          >
            {reason}
          </Typography>
        )}
        {/* After a simulation the card says only its result. */}
        {tried ? (
          <SimulationResult tried={tried} />
        ) : (
          <Stack {...horizontal} alignItems="baseline">
            {figure ? (
              <>
                <BigNumber tip={figureTip}>{figure[0]}</BigNumber>
                <Box sx={caption}>{figure[1]}</Box>
              </>
            ) : (
              <>
                <BigNumber tip={figureTip}>
                  {metric(topic.measure.value, measure.unit)}
                </BigNumber>
                <Box sx={caption}>{measure.label.toLowerCase()}</Box>
                {change && (
                  <Delta
                    reading={topic.measure}
                    measure={measure}
                    comparison={topic.comparison}
                    compact={Boolean(live)}
                  />
                )}
              </>
            )}
          </Stack>
        )}
        <Box
          sx={{
            mt: "auto",
            minHeight: 24,
            display: "flex",
            alignItems: "center",
          }}
        >
          {chart}
        </Box>
        <Stack
          direction="row"
          alignItems="center"
          gap={0.5}
          sx={{
            ...caption,
            mt: 0.5,
            minHeight: 24,
            visibility: simulate || planned ? "hidden" : "visible",
          }}
        >
          Open topic
          <Iconify icon="solar:arrow-right-linear" width={13} />
        </Stack>
      </ButtonBase>
      {planned && (
        <Box sx={{ position: "absolute", bottom: 10, left: 10 }}>
          <Tooltip
            title={
              tried || simulateReady
                ? `${topic.name} at Close the loop: the fix plan`
                : `${topic.name} at Close the loop: the fix plan. No environment can replay its ${units.many} yet, so there is nothing to simulate.`
            }
            arrow
            describeChild
          >
            <Button
              size="small"
              color="inherit"
              onClick={() => onFixPlan(topic)}
              aria-label={`Fix plan: ${topic.name}`}
              endIcon={<Iconify icon="solar:arrow-right-linear" width={13} />}
            >
              Fix plan
            </Button>
          </Tooltip>
        </Box>
      )}
      {simulate && (
        <Box sx={{ position: "absolute", bottom: 10, left: 10 }}>
          <Tooltip title={simulateTip(units)} arrow describeChild>
            <Button
              size="small"
              color="inherit"
              onClick={() => onFix(topic)}
              aria-label={`Simulate fix: ${topic.name}`}
              startIcon={<Iconify icon="solar:play-linear" width={13} />}
            >
              Simulate fix
            </Button>
          </Tooltip>
        </Box>
      )}
      {menu && (
        // Focus moving into the ⋯ and its menu (a click, a tap, the menu's
        // own items) is not the card's hover: it never re-renders the page
        // under the opening menu.
        <Box
          sx={{ position: "absolute", top: 8, right: 8 }}
          onFocus={stop}
          onBlur={stop}
        >
          <CardMenu topic={topic} />
        </Box>
      )}
    </Box>
  );
}
Side.propTypes = {
  topic: PropTypes.object.isRequired,
  measure: PropTypes.object.isRequired,
  volume: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
  units: PropTypes.object.isRequired,
  // Opens the topic's simulate step (a card whose fix can be tried).
  onFix: PropTypes.func,
  // Opens the topic's Close the loop (a card whose fix Simulate has tried).
  onFixPlan: PropTypes.func,
  // False where no environment can replay the cases: Fix plan instead.
  simulateReady: PropTypes.bool,
  // (topic id | null): the card under the pointer or in focus.
  onHover: PropTypes.func,
};

function Heading({ onMore }) {
  return (
    <Stack {...horizontal} sx={{ mb: 1.25 }}>
      <Typography component="h2" sx={{ ...titleStyle, flex: 1 }}>
        Worth your attention
      </Typography>
      <Link
        component="button"
        type="button"
        variant="s1"
        color="text.link"
        underline="hover"
        onClick={onMore}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          gap: 0.5,
          fontWeight: 500,
        }}
      >
        More views
        <Iconify icon="solar:arrow-down-linear" width={14} />
      </Link>
    </Stack>
  );
}
Heading.propTypes = { onMore: PropTypes.func.isRequired };

// The cards' shapes while the server ranks them: one lead and two beside it.
function Loading({ onMore }) {
  return (
    <Box component="section" aria-label="Worth your attention">
      <Heading onMore={onMore} />
      <Box
        role="progressbar"
        aria-busy="true"
        aria-label="Loading what changed"
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "minmax(0,1fr)",
            md: "minmax(0,2fr) minmax(240px,1fr)",
          },
          gap: 1.5,
          "& .MuiSkeleton-root": { bgcolor: "divider" },
        }}
      >
        <Stack sx={{ ...panel, p: 2, minHeight: 262, gap: 1.5 }}>
          <Skeleton variant="rounded" width="45%" height={14} />
          <Skeleton variant="rounded" sx={{ flex: 1, minHeight: 180 }} />
        </Stack>
        <Box
          sx={{
            display: "grid",
            gap: 1.5,
            gridAutoRows: { md: "1fr" },
          }}
        >
          {[0, 1].map((i) => (
            <Stack key={i} sx={{ ...panel, p: 1.75, gap: 1 }}>
              <Skeleton variant="rounded" width="60%" height={12} />
              <Skeleton variant="rounded" width="35%" height={20} />
              <Skeleton variant="rounded" height={30} />
            </Stack>
          ))}
        </Box>
      </Box>
    </Box>
  );
}
Loading.propTypes = { onMore: PropTypes.func.isRequired };

// Topics in scope, none with a session: nothing is worth attention. With
// sessions all in none of them (`elsewhere`), it says that.
function Empty({ onMore, units, filtered, elsewhere }) {
  let none = `No ${units.many} in this period`;
  if (elsewhere) none = `None of the topics has ${units.many} in this period`;
  else if (filtered) none = `No ${units.many} match these filters`;
  return (
    <Box component="section" aria-label="Worth your attention">
      <Heading onMore={onMore} />
      <Box sx={{ ...panel, px: 2, py: 3, textAlign: "center" }}>
        <Typography variant="s1" color="text.secondary">
          {none}
        </Typography>
      </Box>
    </Box>
  );
}
Empty.propTypes = {
  onMore: PropTypes.func.isRequired,
  units: PropTypes.object.isRequired,
  filtered: PropTypes.bool,
  elsewhere: PropTypes.bool,
};

export default function TopicAttention({
  topics,
  measure,
  onOpen,
  onExplain,
  onCompare,
  ranked,
  onWhy,
  onFix,
  onFixPlan,
  simulateReady = true,
  busy,
  onMore,
  filtered,
  elsewhere = false,
  onHover,
}) {
  // Live Topics passes null while the server ranks its cards, so a guessed
  // lead never swaps for the server's one.
  if (ranked === null) return <Loading onMore={onMore} />;
  const units = topics.find((t) => t.units)?.units ?? SESSIONS;
  // The server's ranking (an array) is the cards it chose: none means no
  // story, and the section is not shown. Without one (a saved report, or
  // a read that is off or failed) the topics themselves are ranked. A
  // topic with no sessions in scope is never worth attention.
  const byServer = Array.isArray(ranked);
  const withSessions = topics.filter((t) => t.sessions > 0);
  const [lead, ...others] = byServer
    ? ranked
    : highlights(withSessions, measure);
  if (!lead)
    return topics.length && !(byServer && withSessions.length) ? (
      <Empty
        onMore={onMore}
        units={units}
        filtered={topics.some((t) => t.filtered)}
        elsewhere={elsewhere}
      />
    ) : null;
  const live = Boolean(lead.live);
  // The server picked no card worth fixing first (a grouping where no fix
  // can be simulated): its cards stand side by side, none of them a hero.
  // (Basic error counts rank their own lead, with no server cards.)
  if (byServer && live && !lead.hero && !lead.basic)
    return (
      <Box component="section" aria-label="Worth your attention">
        <Heading onMore={onMore} />
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "minmax(0,1fr)",
              md: `repeat(${Math.min(3, ranked.length)},minmax(0,1fr))`,
            },
            gap: 1.5,
          }}
        >
          {ranked.map((topic) => (
            <Side
              key={topic.id}
              topic={topic}
              measure={measure}
              onOpen={onOpen}
              units={units}
              onFix={onFix}
              onFixPlan={onFixPlan}
              simulateReady={simulateReady}
              onHover={onHover}
            />
          ))}
        </Box>
      </Box>
    );
  // A story that counts ("2× as often" on falls short) reads units a day
  // against a count goal, not the measure.
  const perDay = live && lead.countValue ? lead.countValue : null;
  const volume = !perDay && lead.measure.value == null;
  // A live card shows a change only as big as a table row would show, and
  // none when the filters leave it no before (overview.js dChip).
  const change =
    !perDay &&
    !lead.noBefore &&
    (!live || shownChange(lead.measure, measure.unit));
  const declining =
    change &&
    isTested(lead.measure, measure.unit) &&
    Number.isFinite(lead.measure.delta) &&
    measure.higher_is_better != null &&
    (measure.higher_is_better
      ? lead.measure.delta < 0
      : lead.measure.delta > 0);
  // The way into why the lead moved. A live card names the move exactly
  // when its click opens the explanation saved for this window: a worse
  // move by its direction ("Why it dropped", "Why it rose"), a better one as
  // "Why it improved". With the page's filters on it opens that same
  // explanation, worked out on every session, as "Why (unfiltered)", as the
  // design does; with none saved it starts one for the filtered sessions. A
  // saved report's card names only a decline, by the measure's direction.
  const narrowed = filtered ?? Boolean(lead.filtered);
  const opensSaved = live && opensSavedWhy(lead, narrowed);
  const opensUnfiltered = live && opensUnfilteredWhy(lead, narrowed);
  const whyText = live
    ? opensSaved
      ? leadWhyLabel(lead.measure.delta, measure.higher_is_better)
      : opensUnfiltered
        ? UNFILTERED_WHY
        : "Explain this change"
    : declining
      ? measure.higher_is_better
        ? "Why it dropped"
        : "Why it rose"
      : "Explain change";
  const goal =
    !volume && !perDay && Number.isFinite(lead.goal) ? lead.goal : null;
  const goalText = perDay
    ? Number.isFinite(lead.countGoal)
      ? `goal < ${formatCount(Math.round(lead.countGoal))}`
      : null
    : goal == null
      ? null
      : `goal ${measure.higher_is_better === false ? "< " : ""}${metric(goal, measure.unit)}`;
  // What Simulate found for the lead's fix, once a run has a result.
  const tried = live ? lead.simulation ?? null : null;
  // A live card offers Simulate fix only where the server says a fix can be
  // tried, and Fix plan once Simulate has tried it; a saved report's, by
  // its kind.
  // Where no environment can replay the cases yet, a live lead offers Fix
  // plan in its place.
  const simulate =
    Boolean(onFix) &&
    (live
      ? lead.action?.id === "simulate_fix" && !tried && simulateReady
      : !NO_SIMULATION.has(lead.kind));
  const planned =
    live &&
    Boolean(onFixPlan) &&
    FIX_ACTIONS.has(lead.action?.id) &&
    (Boolean(tried) || !simulateReady);
  // The big number's tip: what it is, and what it was before.
  const valueTip = perDay
    ? `${capital(units.many)} a day${Number.isFinite(perDay.before) ? ` · Was ${formatCount(Math.round(perDay.before))} a day` : ""}`
    : volume
      ? null
      : [
          measure.label,
          Number.isFinite(lead.measure.previous) &&
            `Was ${metric(lead.measure.previous, measure.unit)}${lead.comparison ? ` (${lead.comparison.toLowerCase()})` : ""}`,
        ]
          .filter(Boolean)
          .join(" · ");
  // The title already says a drop, a cost or where it is concentrated.
  const chips =
    lead.chip && lead.kind !== "cost"
      ? shownChips([lead.chip], ["got_worse", "costs_most", "concentrated"])
      : [];
  const story = [lead.tooltip, lead.filteredNote].filter(Boolean).join(" ");
  const name = (
    <>
      {lead.headline || lead.name}
      {!lead.headline && declining && measure.id === "resolution_rate"
        ? " · Resolution fell"
        : ""}
    </>
  );
  // The story opens under the title, from the title's words only, so it
  // never covers the heading above or opens over the space beside it.
  const title = (
    <Typography
      component="h3"
      sx={{
        ...titleStyle,
        flex: "1 1 145px",
        overflowWrap: "anywhere",
      }}
    >
      {story ? (
        <Tooltip title={story} arrow describeChild placement="bottom-start">
          <Box component="span">{name}</Box>
        </Tooltip>
      ) : (
        name
      )}
    </Typography>
  );
  return (
    <Box component="section" aria-label="Worth your attention">
      <Heading onMore={onMore} />
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "minmax(0,1fr)",
            md: others.length
              ? "minmax(0,2fr) minmax(240px,1fr)"
              : "minmax(0,1fr)",
          },
          gap: 1.5,
        }}
      >
        <Stack
          sx={{ ...panel, p: 2, minHeight: 262 }}
          data-card-topic={lead.id}
          {...(onHover && {
            onMouseEnter: () => onHover(lead.id),
            onMouseLeave: () => onHover(null),
          })}
        >
          <Stack {...horizontal} flexWrap="wrap">
            {title}
            {chips.map((id) => (
              <TopicChip key={id} id={id} live={live} />
            ))}
            {!live &&
              !volume &&
              Number.isFinite(lead.measure.previous) &&
              Number.isFinite(lead.measure.delta) &&
              Math.abs(lead.measure.delta) > 1e-8 && (
                <Box
                  sx={{
                    fontSize: 14,
                    color: "text.secondary",
                    whiteSpace: "nowrap",
                  }}
                  title={lead.comparison || "Previous report"}
                >
                  {metric(lead.measure.previous, measure.unit)} →
                </Box>
              )}
            <Tooltip title={valueTip || ""} arrow describeChild>
              <Box
                sx={{
                  ...number,
                  color:
                    declining || (perDay && perDay.delta > 0)
                      ? "error.main"
                      : "text.primary",
                }}
              >
                {perDay
                  ? formatCount(Math.round(perDay.now))
                  : volume
                    ? formatCount(lead.sessions)
                    : metric(lead.measure.value, measure.unit)}
              </Box>
            </Tooltip>
            {perDay && <Box sx={caption}>{`${units.many} a day`}</Box>}
            {volume && <Box sx={caption}>{units.many}</Box>}
            {/* A live lead always names its measure beside its number. */}
            {!volume && !perDay && live && (
              <Box sx={caption}>
                {[measure.label.toLowerCase(), lead.periodLabel]
                  .filter(Boolean)
                  .join(", ")}
              </Box>
            )}
            {change && (
              <Delta
                reading={lead.measure}
                measure={measure}
                comparison={lead.comparison}
                compact={live}
              />
            )}
            {goalText && (
              <Tooltip title={goalTip(lead.goalWhy)} arrow describeChild>
                <Box
                  component="span"
                  sx={{
                    typography: "s1",
                    color: "text.tertiary",
                    whiteSpace: "nowrap",
                  }}
                >
                  {goalText}
                </Box>
              </Tooltip>
            )}
            {/* Once Simulate has tried a fix: the cases' pass rate with it. */}
            {tried && (
              <Box
                component="span"
                title={`Test run, not live: ${simulationLine(tried)}, on the topic's failing cases`}
                data-testid="hero-simulation"
                sx={{
                  typography: "s1",
                  color: "status.success.fg",
                  whiteSpace: "nowrap",
                }}
              >
                {/* A hero that counts a day says what the rate is, so it
                    never reads as a count. */}
                {perDay
                  ? `${metric(tried.with_fix, "pct")} of ${Number.isFinite(tried.cases) ? `the ${formatCount(tried.cases)} cases` : "the cases"} tried pass with the fix`
                  : `fix ${metric(tried.with_fix, "pct")}`}
              </Box>
            )}
          </Stack>
          {/* The filters keep only the release's units: there is no before,
              and the card says so where its change would be. */}
          {live && lead.filteredNote && (
            <Typography variant="s1" color="text.secondary" sx={{ mt: 0.5 }}>
              {lead.filteredNote}
            </Typography>
          )}
          <Trend
            key={lead.id}
            topic={lead}
            measure={measure}
            units={units}
            fix={tried}
          />
          <Stack
            {...horizontal}
            flexWrap="wrap"
            justifyContent="flex-end"
            sx={{ mt: 1.5 }}
          >
            {simulate && (
              <Tooltip title={simulateTip(units)} arrow describeChild>
                <Box component="span" sx={{ mr: "auto" }}>
                  <Button
                    size="small"
                    variant="contained"
                    color="primary"
                    disabled={busy || !lead.sessions}
                    onClick={() => onFix(lead)}
                    startIcon={<Iconify icon="solar:play-linear" width={14} />}
                  >
                    Simulate fix
                  </Button>
                </Box>
              </Tooltip>
            )}
            {planned && (
              <Tooltip
                title={
                  tried || simulateReady
                    ? "The fix plan on the topic page"
                    : `The fix plan on the topic page. No environment can replay these ${units.many} yet, so there is nothing to simulate.`
                }
                arrow
                describeChild
              >
                <Box component="span" sx={{ mr: "auto" }}>
                  <Button
                    size="small"
                    variant="contained"
                    color="primary"
                    onClick={() => onFixPlan(lead)}
                    endIcon={
                      <Iconify icon="solar:arrow-right-linear" width={14} />
                    }
                  >
                    Fix plan
                  </Button>
                </Box>
              </Tooltip>
            )}
            {onWhy && (
              // The cause the saved explanation names, in the button's
              // tooltip, as the design keeps it off the card.
              <Tooltip
                title={
                  opensSaved
                    ? causeTip(lead.why)
                    : opensUnfiltered
                      ? unfilteredTip(lead.why, units.many)
                      : ""
                }
                arrow
              >
                <span>
                  <Button
                    size="small"
                    color="inherit"
                    disabled={busy || !lead.sessions}
                    variant={live ? "text" : "outlined"}
                    startIcon={
                      live ? undefined : (
                        <Iconify icon="solar:graph-down-linear" width={14} />
                      )
                    }
                    onClick={() => onWhy(lead)}
                    data-testid="why-hero-button"
                  >
                    {whyText}
                  </Button>
                </span>
              </Tooltip>
            )}
            {onExplain && (
              <Button
                size="small"
                variant="contained"
                color="primary"
                disabled={busy || !lead.sessions}
                onClick={() => onExplain(lead)}
                startIcon={
                  <Iconify icon="solar:document-text-linear" width={14} />
                }
              >
                Explain in Insights
              </Button>
            )}
            {lead.marker && onCompare && (
              <Button
                size="small"
                color="inherit"
                onClick={() => onCompare(lead.marker.key)}
              >
                Compare versions
              </Button>
            )}
            <Button
              size="small"
              color="inherit"
              onClick={() => onOpen(lead)}
              endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
            >
              Open topic
            </Button>
          </Stack>
        </Stack>
        {others.length > 0 && (
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: {
                xs: "minmax(0,1fr)",
                sm: others.length > 1 ? "repeat(2,minmax(0,1fr))" : "1fr",
                md: "minmax(0,1fr)",
              },
              gridAutoRows: { md: "1fr" },
              gap: 1.5,
            }}
          >
            {others.map((topic, i) => (
              <Side
                key={topic.id}
                topic={topic}
                measure={measure}
                volume={i === 0}
                onOpen={onOpen}
                units={units}
                onFix={onFix}
                onFixPlan={onFixPlan}
                simulateReady={simulateReady}
                onHover={onHover}
              />
            ))}
          </Box>
        )}
      </Box>
    </Box>
  );
}
TopicAttention.propTypes = {
  topics: PropTypes.array.isRequired,
  measure: PropTypes.object.isRequired,
  onOpen: PropTypes.func.isRequired,
  onExplain: PropTypes.func,
  onFix: PropTypes.func,
  // Opens a topic's Close the loop once Simulate has tried its fix.
  onFixPlan: PropTypes.func,
  // False where no environment of the project can replay a topic's cases:
  // the cards offer Fix plan, never a Simulate fix that has nothing to run.
  simulateReady: PropTypes.bool,
  onWhy: PropTypes.func,
  // Live Topics' server-ranked cards; null while they load.
  ranked: PropTypes.array,
  onCompare: PropTypes.func,
  busy: PropTypes.bool,
  onMore: PropTypes.func.isRequired,
  // The page's own filters are on; else each live row's server note says.
  filtered: PropTypes.bool,
  // Some of the scope's sessions are in none of the topics.
  elsewhere: PropTypes.bool,
  // (topic id | null): the card under the pointer, whose row the list marks.
  onHover: PropTypes.func,
};
