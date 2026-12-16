import React from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Typography, useTheme } from "@mui/material";
import Iconify from "src/components/iconify";
import { seriesColor } from "src/theme/data-colors";
import { panel } from "../TopicAttention";
import { DIAGNOSTICS } from "./liveModel";
import MapTilePreview from "./MapTilePreview";

// Preview only what the overview already contains. In particular, never
// generate or retrieve a map, evals or a cohort query just to draw a tile.
// Evals and Silent failures have nothing in the overview, so their tiles
// draw a fixed sketch of their chart in quiet ink; the Map tile draws its
// icon until the caller knows a layout exists.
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
const headlines = {
  moved: "Change in the selected measure",
  hurt: "Users per topic · compare user groups",
  evals: "Compare evals and outcomes",
  silent: "Struggles without a reported error",
  fixfirst: "Unresolved sessions by topic",
  trends: "Daily volume of the largest topic",
  spend: "Agent spend by topic",
  map: "Explore conversation similarities",
};
function previewValues(id, topics) {
  switch (id) {
    case "moved":
      return topics.map((t) => t.measure.delta);
    case "hurt":
      return topics.map((t) => t.users);
    case "fixfirst":
      return topics.map((t) => t.outcomes?.unresolved);
    case "trends":
      return topics[0]?.sparkline.map((p) => p.value) ?? [];
    case "spend":
      return topics.map((t) => t.cost?.total_usd);
    default:
      return [];
  }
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
  return (
    <Box
      component="svg"
      viewBox="0 0 120 48"
      preserveAspectRatio="none"
      aria-hidden="true"
      data-testid={`tile-sketch-${id}`}
      sx={{ display: "block", height: 48, width: "100%" }}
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
            stroke={ink}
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
            y2="48"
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
                fill={ink}
              />
            </React.Fragment>
          ))}
        </>
      )}
    </Box>
  );
}
Sketch.propTypes = { id: PropTypes.oneOf(["evals", "silent"]).isRequired };

// The colour of a "What moved" bar: worse or better by the measure's
// direction, one colour for both when the direction is unknown.
function movedTone(delta, measure) {
  const hib = measure?.higher_is_better;
  if (typeof hib !== "boolean" || !delta) return "neutral";
  const up = delta > 0;
  return up === hib ? "better" : "worse";
}

function Preview({ id, topics, measure, mapReady, mapClusters }) {
  const theme = useTheme();
  if (id === "map" && mapClusters?.length)
    return <MapTilePreview clusters={mapClusters} />;
  const ink = seriesColor(theme, 0);
  const tones = {
    worse: theme.palette.status.danger.solid,
    better: theme.palette.status.success.solid,
    neutral: ink,
  };
  if (id === "evals" || id === "silent") return <Sketch id={id} />;
  if (id === "map" && mapReady && topics.some((topic) => topic.sessions > 0)) {
    const peak = Math.max(...topics.map((topic) => topic.sessions));
    return (
      <Box
        component="svg"
        aria-hidden="true"
        data-testid="tile-map-preview"
        viewBox="0 0 120 48"
        sx={{ height: 48, width: "100%" }}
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
  const values = previewValues(id, topics).filter(Number.isFinite);
  const max = Math.max(0.0001, ...values.map(Math.abs));
  const normalized = values.map((v) => v / max);
  if (!values.length || !values.some(Boolean))
    return (
      <Box
        data-testid={`tile-icon-${id}`}
        sx={{ display: "flex", alignItems: "center", height: 48 }}
      >
        <Iconify width={28} icon={icons[id]} sx={{ color: "text.tertiary" }} />
      </Box>
    );
  return (
    <Box
      component="svg"
      viewBox="0 0 120 48"
      preserveAspectRatio="none"
      aria-hidden="true"
      sx={{ display: "block", height: 48, width: "100%" }}
    >
      {id === "trends" && normalized.length > 1 ? (
        <polyline
          points={normalized
            .map(
              (v, i) =>
                `${2 + (116 * i) / (normalized.length - 1)},${45 - v * 40}`,
            )
            .join(" ")}
          fill="none"
          stroke={ink}
          strokeWidth={1.75}
          strokeLinejoin="round"
          vectorEffect="non-scaling-stroke"
        />
      ) : id === "moved" ? (
        <>
          <line
            x1="0"
            x2="120"
            y1="24"
            y2="24"
            stroke={theme.palette.divider}
            strokeDasharray="3 2"
          />
          {normalized.map((v, i) => {
            const tone = movedTone(v, measure);
            return (
              <rect
                key={i}
                data-tone={tone}
                x={(i * 120) / normalized.length}
                y={v > 0 ? 24 - v * 22 : 24}
                rx={1.5}
                width={120 / normalized.length - 3}
                height={Math.abs(v) * 22}
                fill={tones[tone]}
                opacity={0.85}
              />
            );
          })}
        </>
      ) : (
        normalized
          .slice(0, 5)
          .map((v, i) => (
            <rect
              key={i}
              x="0"
              y={i * 9 + 3}
              width={Math.max(0, 118 * v)}
              height={5}
              rx={2}
              fill={
                id === "fixfirst"
                  ? theme.palette.status.danger.solid
                  : id === "spend"
                    ? seriesColor(theme, 2)
                    : ink
              }
              opacity={1 - 0.13 * i}
            />
          ))
      )}
    </Box>
  );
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
}) {
  const views = [...DIAGNOSTICS, { id: "map", label: "Map" }].filter((item) =>
    options.some((v) => v.id === item.id),
  );
  const sample = [...topics]
    .sort((a, b) => b.sessions - a.sessions)
    .slice(0, 6);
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
      {views.map((item) => (
        <ButtonBase
          key={item.id}
          title={headlines[item.id]}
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
            boxShadow: (theme) => `inset -1px -1px 0 ${theme.palette.divider}`,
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
              {item.label}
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
      ))}
    </Box>
  );
}
LiveTiles.propTypes = {
  options: PropTypes.array.isRequired,
  topics: PropTypes.array.isRequired,
  onView: PropTypes.func.isRequired,
  // The selected measure, so What moved colours worse and better.
  measure: PropTypes.object,
  // Whether a map layout exists for this scope; the Map tile draws its
  // icon until it does.
  mapReady: PropTypes.bool,
  // The map read's clusters: the Map tile draws each group where the map
  // puts it.
  mapClusters: PropTypes.array,
  // The view on screen, when it is one of the tiles (the Map under the map).
  selected: PropTypes.string,
};
