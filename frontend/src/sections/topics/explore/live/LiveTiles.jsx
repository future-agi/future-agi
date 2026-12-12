import React from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Typography, useTheme } from "@mui/material";
import Iconify from "src/components/iconify";
import { seriesColor } from "src/theme/data-colors";
import { panel } from "../TopicAttention";
import { DIAGNOSTICS } from "./liveModel";

// Preview only what the overview already contains. In particular, never
// generate or retrieve a map, evals or a cohort query just to draw a tile.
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
function Preview({ id, topics }) {
  const theme = useTheme();
  const ink = seriesColor(theme, 0);
  if (id === "map" && topics.some((topic) => topic.sessions > 0)) {
    const peak = Math.max(...topics.map((topic) => topic.sessions));
    return (
      <Box
        component="svg"
        aria-hidden="true"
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
      <Box sx={{ display: "flex", alignItems: "center", height: 48 }}>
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
          {normalized.map((v, i) => (
            <rect
              key={i}
              x={(i * 120) / normalized.length}
              y={v > 0 ? 24 - v * 22 : 24}
              rx={1.5}
              width={120 / normalized.length - 3}
              height={Math.abs(v) * 22}
              fill={v < 0 ? seriesColor(theme, 1) : ink}
              opacity={0.85}
            />
          ))}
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
};

export default function LiveTiles({ options, topics, onView }) {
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
          <Preview id={item.id} topics={sample} />
        </ButtonBase>
      ))}
    </Box>
  );
}
LiveTiles.propTypes = {
  options: PropTypes.array.isRequired,
  topics: PropTypes.array.isRequired,
  onView: PropTypes.func.isRequired,
};
