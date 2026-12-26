import React, { useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, Stack, Tooltip, Typography, useTheme } from "@mui/material";
import { seriesColor } from "src/theme/data-colors";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { Delta, TopicChip } from "../TopicAttention";
import { metric, shortDay } from "../exploreModel";
import { useModelSwitches } from "src/sections/topics/why/modelSwitches";
import {
  expectedFor,
  useExpectedMarks,
} from "src/sections/topics/why/releaseMarkers";
import { FEW_ROWS } from "src/sections/topics/why/whyApi";
import { isTested } from "../measures";
import {
  readingsOf,
  settledDays,
  shownChange,
  strongChange,
  worsened,
} from "./liveModel";

// Live Topics' Over time view, as the design draws it: one small card per
// topic in a three-column grid, its measure a day as a line over faint
// daily sessions. A card draws a release dashed and named ("Prompt v2.4 ·
// Dec 11") only when its topic is clearly worse on it, as the server's
// release attribution says (the row's `release`). Hovering a card reads
// out a day: the day and its release, the measure and the sessions. Cards
// that changed come first and are outlined: red got worse, green got
// better, purple new; the header counts them.

const W = 100;
const H = 40;

/**
 * worse, better, new or same: how a card is outlined. A change the server
 * could not tell from noise (`significant` false: too few units on a side, as
 * a previous window before the data starts has), or that nothing tested (a
 * cost), is not called better or worse.
 */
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
// Changes first, in the server's order (the biggest change first); the
// unchanged cards after them by size, most sessions first, as the design
// orders its flat cards (overview.js:2612).
function cardOrder(a, b) {
  const byTone = ORDER[a.tone] - ORDER[b.tone];
  if (byTone) return byTone;
  if (a.tone === "same") {
    const bySize = (b.topic.sessions || 0) - (a.topic.sessions || 0);
    if (bySize) return bySize;
  }
  return a.i - b.i;
}
const OUTLINE = {
  worse: "error.main",
  better: "success.main",
  new: "primary.main",
  same: "divider",
};

const dayOf = (t) => new Date(t).toISOString().slice(0, 10);

// A new card's chip tooltip: "New since Dec 14" (overview.js:2626), from
// when the server first saw the topic.
const newSince = (topic) =>
  Number.isFinite(Date.parse(topic?.first_seen_at))
    ? `New since ${shortDay(topic.first_seen_at)}`
    : "New this week";

// The line's colour follows the card's outline: red worse, green better,
// purple new; the design's neutral chart line (the data palette's blue)
// for the rest, so an unchanged card never reads as new.
const LINE = {
  worse: (theme) => theme.palette.error.main,
  better: (theme) => theme.palette.success.main,
  new: (theme) => theme.palette.primary.main,
  same: (theme) => seriesColor(theme, 1),
};
// The header's key, in the design's order; New only when a card is new.
const KEY = [
  ["worse", "Worse"],
  ["better", "Better"],
  ["new", "New"],
  ["same", "Same"],
];

/**
 * The header's line, as the design words it: "1 got worse, 2 new vs
 * previous 7 days. Changes first. Faint bars are sessions a day." Of a measure
 * whose changes nothing tests, a cost, it says that instead.
 */
function timeHeader({ worse, better, fresh, against, units, tested }) {
  const parts = [
    worse ? `${worse} got worse` : "None got worse",
    better ? `${better} got better` : null,
    fresh ? `${fresh} new` : null,
  ].filter(Boolean);
  const told = tested
    ? `${parts.join(", ")} vs ${against}. Changes first.`
    : `Changes vs ${against} are not tested, so they may be chance.`;
  return `${told} Faint bars are ${units.toLowerCase()} a day.`;
}

// The server's 14 days of a card: its daily volume (the unsliced trend)
// and its measure a day, whatever the time range. Today (UTC) with nothing
// in it yet is still filling up: it is not drawn, as on the topic chart.
const fourteen = (topic) => {
  const days = (topic.trend ?? topic.sparkline ?? []).slice(-14);
  const kept = settledDays(days.map((p) => ({ ...p, sessions: p.value })));
  return days.slice(0, kept.length);
};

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

/**
 * The release a card draws: its topic's attributed release (`{ id, name,
 * at }`, the server's rule) on one of the card's days, with the index of
 * that day; null with none, or one outside the days drawn.
 */
function cardRelease(topic, days, expected = []) {
  const release = topic?.release;
  const at = Date.parse(release?.at);
  if (!release?.name || !Number.isFinite(at)) return null;
  const i = days.indexOf(dayOf(at));
  if (i < 0) return null;
  // A release marked as expected says so, as the topic chart does.
  const marked = expectedFor({ name: release.name, t: at }, expected);
  return { name: release.name, day: days[i], i, expected: Boolean(marked) };
}

const EXPECTED_WORDS = "marked as expected";

/** "Prompt v2.4 · Dec 11", or "Prompt v2.4 · marked as expected". */
function releaseText(release) {
  const when = release.expected ? EXPECTED_WORDS : shortDay(release.day);
  return `${release.name} · ${when}`;
}

/** The days a grid draws, `{ start, end }` as ISO times, or null. */
function gridWindow(topics) {
  const days = (topics ?? [])
    .flatMap((topic) => fourteen(topic).map((p) => p.date))
    .filter(Boolean)
    .sort();
  if (!days.length) return null;
  const end = Date.parse(days.at(-1));
  if (!Number.isFinite(Date.parse(days[0])) || !Number.isFinite(end)) {
    return null;
  }
  return {
    start: new Date(Date.parse(days[0])).toISOString(),
    end: new Date(end + 24 * 60 * 60 * 1000).toISOString(),
  };
}

/**
 * A day's readout as the topic chart's hover words it: "Dec 11 · Prompt
 * v2.4" (the release only on its own day), the measure that day ("Resolution
 * rate 93%", "no reading", or too few for one), and the units that day
 * ("1,770 sessions").
 */
function dayReadout({
  day,
  release,
  value,
  before,
  thin,
  readings,
  sessions,
  measure,
  units,
}) {
  const named = release?.expected
    ? `${release.name} (${EXPECTED_WORDS})`
    : release?.name;
  const head = [shortDay(day), release?.day === day ? named : ""]
    .filter(Boolean)
    .join(" · ");
  const label = measure?.label || "Measure";
  // The sessions below may be many: then it is their readings that are few.
  const tooFew =
    readings < sessions ? "too few readings for a rate" : "too few for a rate";
  const reading = Number.isFinite(value)
    ? `${label} ${metric(value, measure?.unit)}`
    : `${label}: ${thin ? tooFew : "no reading"}`;
  // A rate's change against the day before, in points; under half a point
  // it says nothing (charts.js:339).
  const change =
    measure?.unit === "pct" &&
    Number.isFinite(value) &&
    Number.isFinite(before) &&
    Math.abs(value - before) >= 0.005
      ? dayBefore(value - before)
      : null;
  return [
    head,
    reading,
    change,
    `${formatCount(sessions || 0)} ${units}`,
  ].filter(Boolean);
}

// "+3 pts vs the day before", "−1 pt vs the day before".
function dayBefore(delta) {
  const n = Math.round(delta * 100);
  const sign = n > 0 ? "+" : "−";
  return `${sign}${Math.abs(n)} ${Math.abs(n) === 1 ? "pt" : "pts"} vs the day before`;
}

// A model that took another's place reached every topic that day: its line is
// on every card, and the header names it once ("gpt-4o → gpt-5.1 · Dec 16").
const switchDay = (change) => dayOf(change.t);

function MiniChart({
  topic,
  measure,
  units,
  tone,
  range,
  expected = [],
  switches = [],
}) {
  const theme = useTheme();
  const [hover, setHover] = useState(null);
  const unit = measure?.unit;
  const bars = fourteen(topic);
  const days = bars.map((p) => p.date);
  const line = new Map(
    (topic.measure_daily ?? []).map((p) => [p.date, p.value]),
  );
  // A rate read from only a few of a day's sessions is near 0% or 100%: the
  // bar says how many sessions there were, and the line leaves the day out, as
  // the topic's own chart does.
  const daily = new Map((topic.measure_daily ?? []).map((p) => [p.date, p]));
  const readings = days.map((day, i) =>
    readingsOf(daily.get(day), bars[i].value || 0),
  );
  const thin = days.map(
    (day, i) =>
      unit === "pct" &&
      Number.isFinite(line.get(day)) &&
      readings[i] < FEW_ROWS,
  );
  const values = days.map((day, i) => (thin[i] ? null : line.get(day)));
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
  // Only the release this topic is clearly worse on is drawn and named.
  const release = cardRelease(topic, days, expected);
  const axis = unit === "pct" ? [1, 0.5, 0] : null;
  const readout =
    hover === null
      ? ""
      : dayReadout({
          day: days[hover],
          release,
          value: values[hover],
          before: hover > 0 ? values[hover - 1] : null,
          thin: thin[hover],
          readings: readings[hover],
          sessions: bars[hover]?.value,
          measure,
          units,
        });
  const pick = (event) => {
    const box = event.currentTarget.getBoundingClientRect();
    if (!box.width) return;
    const share = (event.clientX - box.left) / box.width;
    const i = Math.floor(share * days.length);
    setHover(Math.min(days.length - 1, Math.max(0, i)));
  };
  return (
    <Box sx={{ position: "relative", pl: axis ? "28px" : 0 }}>
      <Tooltip
        open={hover !== null}
        followCursor
        disableInteractive
        title={
          readout ? (
            <Box data-testid="time-card-readout">
              {readout.map((text) => (
                <Typography key={text} variant="s3" component="div">
                  {text}
                </Typography>
              ))}
            </Box>
          ) : (
            ""
          )
        }
      >
        <Box
          sx={{ position: "relative" }}
          onMouseMove={pick}
          onMouseLeave={() => setHover(null)}
          data-testid="time-card-chart"
        >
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
            {switches
              .map((change) => days.indexOf(switchDay(change)))
              .filter((i) => i >= 0 && i !== release?.i)
              .map((i) => (
                <line
                  key={i}
                  x1={x(i)}
                  x2={x(i)}
                  y1={0}
                  y2={H}
                  stroke={theme.palette.text.disabled}
                  strokeDasharray="4 2"
                  vectorEffect="non-scaling-stroke"
                  data-testid="time-card-switch-line"
                />
              ))}
            {release && (
              <line
                x1={x(release.i)}
                x2={x(release.i)}
                y1={0}
                y2={H}
                stroke={theme.palette.text.secondary}
                // A change marked as expected is a break: longer dashes.
                strokeDasharray={release.expected ? "4 2" : "2 2"}
                vectorEffect="non-scaling-stroke"
                data-testid="time-card-release-line"
                data-expected={release.expected ? "true" : undefined}
              />
            )}
            {hover !== null && (
              <line
                x1={x(hover)}
                x2={x(hover)}
                y1={0}
                y2={H}
                stroke={theme.palette.divider}
                vectorEffect="non-scaling-stroke"
              />
            )}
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
          {release && (
            <Typography
              variant="s3"
              color="text.secondary"
              noWrap
              data-testid="time-card-release"
              sx={{
                position: "absolute",
                top: -2,
                left: `${(100 * x(release.i)) / W}%`,
                transform: x(release.i) > W / 2 ? "translateX(-100%)" : "none",
                px: 0.5,
                maxWidth: "60%",
                pointerEvents: "none",
              }}
            >
              {releaseText(release)}
            </Typography>
          )}
        </Box>
      </Tooltip>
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
    </Box>
  );
}
MiniChart.propTypes = {
  topic: PropTypes.object.isRequired,
  measure: PropTypes.object,
  units: PropTypes.string,
  tone: PropTypes.string,
  range: PropTypes.shape({ lo: PropTypes.number, hi: PropTypes.number })
    .isRequired,
  // The project's changes marked as expected (useExpectedMarks).
  expected: PropTypes.array,
  // The project's model switches (useModelSwitches).
  switches: PropTypes.array,
};

export default function LiveTimeGrid({
  projectId = null,
  topics,
  measure,
  topicPath,
  comparison,
  units = "sessions",
}) {
  const cards = topics
    .map((topic, i) => ({ topic, tone: toneOf(topic, measure), i }))
    .sort(cardOrder);
  const worse = cards.filter((card) => card.tone === "worse").length;
  const better = cards.filter((card) => card.tone === "better").length;
  const fresh = cards.filter((card) => card.tone === "new").length;
  const key = KEY.filter(([tone]) => tone !== "new" || fresh > 0);
  const theme = useTheme();
  const range = sharedRange(topics, measure.unit);
  // The changes marked as expected over the days the cards draw: a card's
  // release that is one of them says so.
  const expected = useExpectedMarks(projectId, gridWindow(topics), {
    enabled: Boolean(projectId) && topics.some((topic) => topic.release),
  });
  const switches = useModelSwitches(projectId, gridWindow(topics));
  const against = comparison
    ? comparison.charAt(0).toLowerCase() + comparison.slice(1)
    : "the period before";
  return (
    <Box sx={{ p: 2 }} component="section" aria-label="Topics over time">
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        columnGap={2}
        rowGap={0.5}
        sx={{ mb: 1.5 }}
      >
        <Typography
          variant="s1"
          color="text.secondary"
          sx={{ flex: 1, minWidth: 0 }}
          data-testid="time-grid-header"
        >
          {timeHeader({
            worse,
            better,
            fresh,
            against,
            units,
            tested: isTested(null, measure.unit),
          })}
        </Typography>
        <Stack
          direction="row"
          alignItems="center"
          flexWrap="wrap"
          columnGap={1.5}
          rowGap={0.5}
          data-testid="time-grid-key"
        >
          {key.map(([tone, label]) => (
            <Stack key={tone} direction="row" alignItems="center" gap={0.5}>
              <Box
                aria-hidden="true"
                sx={{
                  width: 10,
                  height: 3,
                  borderRadius: "2px",
                  bgcolor: LINE[tone](theme),
                }}
              />
              <Typography variant="s3" color="text.secondary">
                {label}
              </Typography>
            </Stack>
          ))}
          {switches.map((change) => (
            <Stack
              key={change.id}
              direction="row"
              alignItems="center"
              gap={0.5}
              data-testid="time-grid-switch"
            >
              <Box
                aria-hidden="true"
                sx={{
                  height: 10,
                  borderLeft: "1px dashed",
                  borderColor: "text.disabled",
                }}
              />
              <Typography variant="s3" color="text.secondary">
                {`${change.name} · ${shortDay(switchDay(change))}`}
              </Typography>
            </Stack>
          ))}
        </Stack>
      </Stack>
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
              {tone === "new" && (
                <Box component="span" data-testid="time-card-new">
                  <TopicChip id="new" dense live tip={newSince(topic)} />
                </Box>
              )}
              {shownChange(topic.measure, measure.unit) && (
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
              measure={measure}
              units={units}
              tone={tone}
              range={range}
              expected={expected}
              switches={switches}
            />
          </Box>
        ))}
      </Box>
    </Box>
  );
}
LiveTimeGrid.propTypes = {
  // The project, whose changes marked as expected the cards note.
  projectId: PropTypes.string,
  // Each topic's row; its `release` ({ id, name, at }) is the release the
  // server found it clearly worse on over the 14 days drawn.
  topics: PropTypes.array.isRequired,
  measure: PropTypes.object.isRequired,
  topicPath: PropTypes.func.isRequired,
  // The window the changes compare with ("Previous 7 days").
  comparison: PropTypes.string,
  units: PropTypes.string,
};
