import React from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Typography, useTheme } from "@mui/material";
import Iconify from "src/components/iconify";
import { seriesColor } from "src/theme/data-colors";
import { panel } from "../TopicAttention";
import { DIAGNOSTICS } from "./liveModel";
import MapTilePreview from "./MapTilePreview";

// One row of Explore tiles under the topics: each a short name and a mini
// chart in the form of its view (diverging columns, an area, dumbbells,
// ranked bars, two lines, back-to-back bars, paired bars, the map), drawn
// from what the overview already holds and with no numbers, so a thumbnail
// never contradicts its view. One mark per tile is red, the rest quiet.
// Never generate or retrieve a map, evals or a cohort query just to draw a
// tile: Silent failures draws the topics the overview already flags as
// failing with no error (a fixed sketch when none is), Evals has nothing in
// the overview, so it draws a fixed sketch of its chart in quiet ink; the
// Map tile draws its icon until the caller knows a layout exists.
const icons = {
  moved: "solar:sort-vertical-linear",
  hurt: "solar:users-group-rounded-linear",
  evals: "solar:checklist-linear",
  silent: "solar:chat-round-line-linear",
  fixfirst: "solar:bolt-linear",
  trends: "solar:graph-up-linear",
  spend: "solar:dollar-linear",
  map: "solar:map-linear",
};
// A tile's short name; its view's title is its tooltip and its name.
const CHIPS = {
  moved: "Moved",
  trends: "Trends",
  hurt: "Hardest hit",
  evals: "Evals",
  fixfirst: "Fix first",
  silent: "Silent failures",
  spend: "Spend",
  map: "Map",
};
const MAP_TITLE = "Map";

const W = 120;
const H = 48;
const sum = (values) => values.reduce((total, v) => total + (v || 0), 0);
const unresolvedOf = (topic) => topic.outcomes?.unresolved ?? 0;

// The chart each view draws, as marks in a 120 × 48 box. Each returns null
// when the overview holds nothing for it.
function movedColumns(topics, measure) {
  const hib = measure?.higher_is_better;
  const steps = topics
    .filter((t) => Number.isFinite(t.measure?.delta) && t.sessions > 0)
    .map((t) => ({ id: t.id, c: t.sessions * t.measure.delta }))
    .sort((a, b) => Math.abs(b.c) - Math.abs(a.c))
    .slice(0, 7)
    .sort((a, b) => a.c - b.c);
  if (!steps.length || !steps.some((s) => s.c)) return null;
  // The one red column: the biggest change the wrong way.
  const worst =
    typeof hib !== "boolean"
      ? null
      : hib
        ? steps[0].c < 0
          ? steps[0]
          : null
        : steps.at(-1).c > 0
          ? steps.at(-1)
          : null;
  return { steps, worst };
}

// The topic whose volume grew most over its two weeks (a new one first).
function trendSeries(topics) {
  let best = null;
  for (const topic of topics) {
    const days = (topic.trend ?? topic.sparkline ?? []).map((p) => p.value);
    if (days.length < 2) continue;
    const half = Math.floor(days.length / 2);
    const before = sum(days.slice(0, half));
    const after = sum(days.slice(half));
    const ratio = before ? after / before : after ? 9 : 0;
    if (!best || ratio > best.ratio) best = { ratio, days };
  }
  return best && best.days.some(Boolean) ? best.days : null;
}

// Each topic's unresolved rate against the rest of the project; the widest
// gap leads and is red.
function hurtPairs(topics) {
  const all = sum(topics.map((t) => t.sessions));
  const allUnresolved = sum(topics.map(unresolvedOf));
  const rows = topics
    .filter((t) => t.sessions > 0 && all - t.sessions > 0)
    .map((t) => ({
      rest: (allUnresolved - unresolvedOf(t)) / (all - t.sessions),
      group: unresolvedOf(t) / t.sessions,
    }))
    .sort((a, b) => b.group - b.rest - (a.group - a.rest))
    .slice(0, 4);
  return rows.length && rows.some((r) => r.group || r.rest) ? rows : null;
}

function fixBars(topics) {
  const rows = topics
    .map((t) => unresolvedOf(t))
    .filter((v) => v > 0)
    .sort((a, b) => b - a)
    .slice(0, 4);
  return rows.length ? rows : null;
}

// Each topic's share of sessions against its share of spend; the one that
// costs most past its traffic (1.5 times or more) is red.
function spendPairs(topics) {
  const spent = topics.filter((t) => (t.cost?.total_usd ?? 0) > 0);
  const totalSpend = sum(spent.map((t) => t.cost.total_usd));
  const totalSessions = sum(spent.map((t) => t.sessions));
  if (!totalSpend || !totalSessions) return null;
  const rows = spent
    .map((t) => ({
      a: t.sessions / totalSessions,
      b: t.cost.total_usd / totalSpend,
    }))
    .map((r) => ({ ...r, ratio: r.a ? r.b / r.a : 0 }))
    .sort((x, y) => y.b - x.b)
    .slice(0, 4);
  const top = [...rows].sort((x, y) => y.ratio - x.ratio)[0];
  return { rows, hot: top && top.ratio >= 1.5 ? top : null };
}

// The quiet topics' struggle signal, from the overview's No errors read
// (`silent`: the topic's rate and the project's), strongest first; the
// strongest is red. They logged no errors, so nothing shows left of the
// centre line.
function silentRows(topics) {
  const rows = topics
    .filter((t) => t.sessions > 0 && Number.isFinite(t.silent?.rate))
    .map((t) => ({
      id: t.id,
      rate: t.silent.rate,
      base: Number.isFinite(t.silent.project_rate)
        ? t.silent.project_rate
        : null,
    }))
    .sort((a, b) => b.rate - a.rate)
    .slice(0, 5);
  return rows.length ? rows : null;
}

// The fixed sketches: Evals is an eval line (dashed) over a users line that
// drops away from it; Silent failures is errors to the left of a centre
// line and the struggle signal to the right.
const EVALS_SKETCH = {
  eval: "2,15 30,14 60,15 90,14 118,13",
  users: "2,17 40,16 56,17 64,34 90,33 118,32",
};
const SILENT_SKETCH = [
  [10, 46],
  [22, 34],
  [6, 28],
  [14, 20],
  [8, 14],
];
function Sketch({ id }) {
  const theme = useTheme();
  const quiet = theme.palette.text.disabled;
  const ink = theme.palette.text.tertiary;
  // A sketch is drawn from no data, so it marks nothing red: a red mark
  // would claim a silent failure, or an eval that misses users, that this
  // project may not have. Its lead is in darker ink instead.
  const hot = ink;
  return (
    <Box
      component="svg"
      viewBox={`0 0 ${W} ${H}`}
      preserveAspectRatio="none"
      aria-hidden="true"
      data-testid={`tile-sketch-${id}`}
      data-tone="neutral"
      sx={{ display: "block", height: H, width: "100%" }}
    >
      {id === "evals" ? (
        <>
          <polyline
            points={EVALS_SKETCH.eval}
            fill="none"
            stroke={quiet}
            strokeWidth={1.5}
            strokeDasharray="3 2"
            vectorEffect="non-scaling-stroke"
          />
          <polyline
            points={EVALS_SKETCH.users}
            fill="none"
            stroke={hot}
            strokeWidth={1.75}
            strokeLinejoin="round"
            vectorEffect="non-scaling-stroke"
          />
        </>
      ) : (
        <>
          <line
            x1="60"
            x2="60"
            y1="0"
            y2={H}
            stroke={theme.palette.divider}
            vectorEffect="non-scaling-stroke"
          />
          {SILENT_SKETCH.map(([left, right], i) => (
            <React.Fragment key={i}>
              <rect
                x={59 - left}
                y={i * 9 + 3}
                width={left}
                height={5}
                rx={1.5}
                fill={quiet}
              />
              <rect
                x={61}
                y={i * 9 + 3}
                width={right}
                height={5}
                rx={1.5}
                fill={i === 0 ? hot : ink}
              />
            </React.Fragment>
          ))}
        </>
      )}
    </Box>
  );
}
Sketch.propTypes = { id: PropTypes.oneOf(["evals", "silent"]).isRequired };

function Frame({ id, children }) {
  return (
    <Box
      component="svg"
      viewBox={`0 0 ${W} ${H}`}
      preserveAspectRatio="none"
      aria-hidden="true"
      data-testid={`tile-chart-${id}`}
      sx={{ display: "block", height: H, width: "100%", overflow: "visible" }}
    >
      {children}
    </Box>
  );
}
Frame.propTypes = { id: PropTypes.string.isRequired, children: PropTypes.node };

function Preview({ id, topics, measure, mapReady, mapClusters }) {
  const theme = useTheme();
  if (id === "map" && mapClusters?.length)
    return <MapTilePreview clusters={mapClusters} />;
  const hot = theme.palette.status.danger.solid;
  const mute = theme.palette.text.disabled;
  const line = seriesColor(theme, 0);
  // Silent failures draws the project's quiet topics when the overview
  // flags any; Evals has nothing in the overview, so it keeps its sketch.
  const quietRows = id === "silent" ? silentRows(topics) : null;
  if (quietRows) {
    const peak = Math.max(0.0001, ...quietRows.map((r) => r.rate));
    const mid = W / 2;
    const x = (v) => mid + 1 + (v / peak) * (mid - 2);
    const step = H / quietRows.length;
    return (
      <Frame id={id}>
        <line
          x1={mid}
          x2={mid}
          y1="0"
          y2={H}
          stroke={theme.palette.divider}
          vectorEffect="non-scaling-stroke"
        />
        {quietRows.map((row, i) => {
          const y = step * i + (step - 5) / 2;
          const red = i === 0;
          return (
            <g key={row.id} data-tone={red ? "worse" : "muted"}>
              <rect
                x={mid + 1}
                y={y}
                width={Math.max(3, x(row.rate) - mid - 1)}
                height={5}
                rx={1.5}
                fill={red ? hot : mute}
              />
              {row.base !== null && (
                <line
                  x1={x(Math.min(row.base, peak))}
                  x2={x(Math.min(row.base, peak))}
                  y1={y - 1}
                  y2={y + 6}
                  stroke={theme.palette.text.tertiary}
                  vectorEffect="non-scaling-stroke"
                />
              )}
            </g>
          );
        })}
      </Frame>
    );
  }
  if (id === "evals" || id === "silent") return <Sketch id={id} />;
  if (id === "map" && mapReady && topics.some((topic) => topic.sessions > 0)) {
    const peak = Math.max(...topics.map((topic) => topic.sessions));
    return (
      <Box
        component="svg"
        aria-hidden="true"
        data-testid="tile-map-preview"
        viewBox={`0 0 ${W} ${H}`}
        sx={{ height: H, width: "100%" }}
      >
        {topics.map((topic, i) => {
          const count = Math.ceil((24 * topic.sessions) / peak);
          return (
            <g key={topic.id} fill={seriesColor(theme, i)} opacity={0.78}>
              {Array.from({ length: count }, (_, j) => (
                <circle
                  key={j}
                  r={1.6}
                  cx={
                    18 + 40 * (i % 3) + Math.cos(j * 2.4) * Math.sqrt(j) * 2.8
                  }
                  cy={
                    12 +
                    24 * Math.floor(i / 3) +
                    Math.sin(j * 2.4) * Math.sqrt(j) * 2.1
                  }
                />
              ))}
            </g>
          );
        })}
      </Box>
    );
  }
  const icon = (
    <Box
      data-testid={`tile-icon-${id}`}
      sx={{ display: "flex", alignItems: "center", height: H }}
    >
      <Iconify width={25} icon={icons[id]} sx={{ color: "text.tertiary" }} />
    </Box>
  );
  if (id === "moved") {
    const model = movedColumns(topics, measure);
    if (!model) return icon;
    const { steps, worst } = model;
    const peak = Math.max(...steps.map((s) => Math.abs(s.c)));
    const gap = 6;
    const width = Math.min(14, (W - gap * (steps.length - 1)) / steps.length);
    const left = (W - (width * steps.length + gap * (steps.length - 1))) / 2;
    const mid = H / 2;
    return (
      <Frame id={id}>
        <line
          x1="0"
          x2={W}
          y1={mid}
          y2={mid}
          stroke={theme.palette.divider}
          vectorEffect="non-scaling-stroke"
        />
        {steps.map((step, i) => {
          const height = Math.max(2, (Math.abs(step.c) / peak) * (mid - 2));
          const red = step === worst;
          return (
            <rect
              key={step.id}
              data-tone={red ? "worse" : "muted"}
              x={left + i * (width + gap)}
              y={step.c >= 0 ? mid - height : mid}
              width={width}
              height={height}
              rx={2}
              fill={red ? hot : mute}
            />
          );
        })}
      </Frame>
    );
  }
  if (id === "trends") {
    const days = trendSeries(topics);
    if (!days) return icon;
    const peak = Math.max(1, ...days);
    const points = days.map((v, i) => [
      (W * i) / (days.length - 1),
      4 + (1 - v / peak) * (H - 8),
    ]);
    const path = points.map(([x, y]) => `${x},${y}`).join(" L");
    return (
      <Frame id={id}>
        <path d={`M0,${H} L${path} L${W},${H} Z`} fill={line} opacity={0.16} />
        <path
          d={`M${path}`}
          fill="none"
          stroke={line}
          strokeWidth={2}
          strokeLinejoin="round"
          vectorEffect="non-scaling-stroke"
        />
      </Frame>
    );
  }
  if (id === "hurt") {
    const rows = hurtPairs(topics);
    if (!rows) return icon;
    const peak = Math.max(0.0001, ...rows.flatMap((r) => [r.rest, r.group]));
    const r0 = 3.5;
    const x = (v) => r0 + (v / peak) * (W - 2 * r0);
    const step = H / rows.length;
    return (
      <Frame id={id}>
        {rows.map((row, i) => {
          const y = step * i + step / 2;
          const colour = i === 0 ? hot : mute;
          return (
            <g key={i} data-tone={i === 0 ? "worse" : "muted"}>
              <line
                x1={x(row.rest)}
                x2={x(row.group)}
                y1={y}
                y2={y}
                stroke={colour}
                strokeWidth={2}
              />
              <circle cx={x(row.rest)} cy={y} r={r0} fill={mute} />
              <circle cx={x(row.group)} cy={y} r={r0} fill={colour} />
            </g>
          );
        })}
      </Frame>
    );
  }
  if (id === "fixfirst") {
    const rows = fixBars(topics);
    if (!rows) return icon;
    const gap = 6;
    const height = Math.min(8, (H - gap * (rows.length - 1)) / rows.length);
    const top = (H - (height * rows.length + gap * (rows.length - 1))) / 2;
    return (
      <Frame id={id}>
        {rows.map((value, i) => (
          <rect
            key={i}
            data-tone={i === 0 ? "worse" : "muted"}
            x="0"
            y={top + i * (height + gap)}
            width={Math.max(3, (value / rows[0]) * W)}
            height={height}
            rx={2}
            fill={i === 0 ? hot : mute}
          />
        ))}
      </Frame>
    );
  }
  if (id === "spend") {
    const model = spendPairs(topics);
    if (!model) return icon;
    const { rows } = model;
    const peak = Math.max(0.0001, ...rows.flatMap((r) => [r.a, r.b]));
    const bar = 4;
    const inner = 2;
    const gap = Math.max(
      4,
      (H - rows.length * (bar * 2 + inner)) / Math.max(1, rows.length - 1),
    );
    const used = rows.length * (bar * 2 + inner) + (rows.length - 1) * gap;
    const top = Math.max(0, (H - used) / 2);
    return (
      <Frame id={id}>
        {rows.map((row, i) => {
          const y = top + i * (bar * 2 + inner + gap);
          const red = row === model.hot;
          return (
            <g key={i} data-tone={red ? "worse" : "muted"}>
              <rect
                x="0"
                y={y}
                width={Math.max(3, (row.a / peak) * W)}
                height={bar}
                rx={2}
                fill={mute}
              />
              <rect
                x="0"
                y={y + bar + inner}
                width={Math.max(3, (row.b / peak) * W)}
                height={bar}
                rx={2}
                fill={red ? hot : line}
              />
            </g>
          );
        })}
      </Frame>
    );
  }
  return icon;
}
Preview.propTypes = {
  id: PropTypes.string.isRequired,
  topics: PropTypes.array.isRequired,
  measure: PropTypes.object,
  mapReady: PropTypes.bool,
  mapClusters: PropTypes.array,
};

export default function LiveTiles({
  options,
  topics,
  onView,
  measure,
  mapReady = false,
  mapClusters = null,
  selected = null,
  voice = false,
}) {
  const views = [...DIAGNOSTICS, { id: "map", title: MAP_TITLE }].filter(
    (item) => options.some((v) => v.id === item.id),
  );
  const sample = [...topics]
    .sort((a, b) => b.sessions - a.sessions)
    .slice(0, 12);
  return (
    <Box
      sx={{
        ...panel,
        display: "grid",
        gridTemplateColumns: {
          xs: "repeat(2,minmax(0,1fr))",
          sm: "repeat(4,minmax(0,1fr))",
          lg: `repeat(${views.length},minmax(0,1fr))`,
        },
      }}
    >
      {views.map((item) => {
        const spendByTime = voice && item.id === "spend";
        const title = spendByTime ? "Where call time goes" : item.title;
        return (
          <ButtonBase
            key={item.id}
            title={title}
            aria-label={`Open ${title}`}
            aria-current={item.id === selected ? "true" : undefined}
            onClick={() => onView(item.id)}
            sx={{
              display: "flex",
              flexDirection: "column",
              gap: 1,
              alignItems: "stretch",
              minWidth: 0,
              textAlign: "left",
              p: 1.5,
              "&:hover": { bgcolor: "action.hover" },
              // The view on screen stays marked.
              ...(item.id === selected && {
                bgcolor: "action.selected",
                "&:hover": { bgcolor: "action.selected" },
              }),
              boxShadow: (theme) =>
                `inset -1px -1px 0 ${theme.palette.divider}`,
              "&:hover .topic-preview-arrow, &.Mui-focusVisible .topic-preview-arrow":
                { opacity: 1 },
              "&.Mui-focusVisible": {
                outline: "2px solid",
                outlineOffset: -2,
                outlineColor: "border.focus",
              },
            }}
          >
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 0.25,
                justifyContent: "space-between",
              }}
            >
              <Typography variant="s1" noWrap sx={{ fontWeight: 500 }}>
                {spendByTime ? "Call time" : CHIPS[item.id]}
              </Typography>
              <Box
                component="span"
                aria-hidden="true"
                className="topic-preview-arrow"
                sx={{ opacity: 0, color: "text.secondary" }}
              >
                ↗
              </Box>
            </Box>
            <Preview
              id={item.id}
              topics={sample}
              measure={measure}
              mapReady={mapReady}
              mapClusters={mapClusters}
            />
          </ButtonBase>
        );
      })}
    </Box>
  );
}
LiveTiles.propTypes = {
  options: PropTypes.array.isRequired,
  topics: PropTypes.array.isRequired,
  onView: PropTypes.func.isRequired,
  // The selected measure, so What moved marks the change the wrong way.
  measure: PropTypes.object,
  // Whether a map layout exists for this scope; the Map tile draws its
  // icon until it does.
  mapReady: PropTypes.bool,
  // The map read's clusters: the Map tile draws each group where the map
  // puts it.
  mapClusters: PropTypes.array,
  // The view on screen, when it is one of the tiles (the Map under the map).
  selected: PropTypes.string,
  // A voice project names Spend by call time.
  voice: PropTypes.bool,
};
