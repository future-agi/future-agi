import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Stack, Typography, useTheme } from "@mui/material";
import { seriesColor } from "src/theme/data-colors";
import { releaseLabel } from "src/sections/topics/why/releaseMarkers";
import { deltaText, metric, shortDay } from "./exploreModel";

// "↓ 30 pp vs day before", "same vs day before".
const changeText = (value, before, unit) =>
  `${value === before ? "same" : deltaText(value - before, unit)} vs day before`;

/**
 * The day at the crosshair as a hover card beside it: the date, then each
 * topic in view with its value (which leads) and its change against the day
 * before. It flips to the crosshair's left in the chart's right half and
 * never takes the pointer.
 */
function TimelineTip({ day, rows, unit, left }) {
  const theme = useTheme();
  return (
    <Box
      aria-hidden="true"
      data-testid="topic-timeline-tip"
      sx={{
        position: "absolute",
        top: 0,
        left: `${left}%`,
        transform:
          left > 55 ? "translateX(calc(-100% - 12px))" : "translateX(12px)",
        zIndex: 2,
        pointerEvents: "none",
        minWidth: 180,
        maxWidth: 320,
        p: 1.5,
        borderRadius: "8px",
        bgcolor: "background.paper",
        border: "1px solid",
        borderColor: theme.palette.border?.default || "divider",
        boxShadow: theme.customShadows?.dropdown,
      }}
    >
      <Typography
        variant="s1"
        sx={{ display: "block", fontWeight: 600, mb: 0.5 }}
      >
        {shortDay(day)}
      </Typography>
      <Stack spacing={0.5}>
        {rows.map(({ id, name, color, value, before }) => (
          <Stack key={id} direction="row" alignItems="center" spacing={0.75}>
            <Box
              component="span"
              sx={{
                width: 12,
                height: 2,
                borderRadius: 1,
                bgcolor: color,
                flexShrink: 0,
              }}
            />
            <Typography
              variant="s1"
              color="text.secondary"
              noWrap
              sx={{ flexGrow: 1, minWidth: 0 }}
            >
              {name}
            </Typography>
            <Typography
              variant="s1"
              sx={{
                fontWeight: 600,
                fontVariantNumeric: "tabular-nums",
                pl: 1,
              }}
            >
              {metric(value, unit)}
            </Typography>
            {Number.isFinite(value) && Number.isFinite(before) && (
              <Typography
                variant="s3"
                color="text.secondary"
                sx={{
                  fontVariantNumeric: "tabular-nums",
                  whiteSpace: "nowrap",
                }}
              >
                {changeText(value, before, unit)}
              </Typography>
            )}
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}

TimelineTip.propTypes = {
  day: PropTypes.string.isRequired,
  rows: PropTypes.array.isRequired,
  unit: PropTypes.string,
  left: PropTypes.number.isRequired,
};

const NONE = [];

// The day a release (`{ name, t }`, its time in ms) lands on among the
// chart's days ("2026-11-24"), or -1.
const releaseDay = (days, release) =>
  days.indexOf(new Date(release.t).toISOString().slice(0, 10));

// Keep the visual comparison readable even with hundreds of taxonomy rows.
// The full daily table, and its individual topic links, stay below. The
// project's releases in its days are dashed lines labelled "Prompt v2.4 ·
// Nov 24", and the readout of a release's day names it.
export default function TopicTimeline({ topics, measure, releases = NONE }) {
  const theme = useTheme();
  const [focus, setFocus] = useState(null);
  const [index, setIndex] = useState(null);
  const visible = topics.slice(0, 5);
  const days = [
    ...new Set(
      visible.flatMap((topic) => topic.sparkline.map((point) => point.date)),
    ),
  ]
    .sort()
    .slice(-14);
  if (days.length < 2) return null;
  const measured = visible.some((topic) =>
    topic.daily.some((p) => Number.isFinite(p.value)),
  );
  const unit = measured ? measure.unit : "count";
  const series = visible.map((topic, i) => {
    const values = new Map(
      (measured ? topic.daily : topic.sparkline).map((d) => [d.date, d.value]),
    );
    return {
      topic,
      color: seriesColor(theme, i),
      values: days.map((day) => values.get(day)),
    };
  });
  const observed = series.flatMap((s) => s.values).filter(Number.isFinite);
  if (!observed.length) return null;
  const lo = Math.min(0, ...observed);
  const hi = unit === "pct" ? 1 : Math.max(...observed, 0) || 1;
  const at = Math.min(index ?? days.length - 1, days.length - 1);
  const x = (i) => (100 * i) / (days.length - 1);
  const y = (value) => (100 * (hi - value)) / (hi - lo);
  const description = series
    .map((s) => `${s.topic.name} ${metric(s.values[at], unit)}`)
    .join(", ");
  const marks = releases
    .map((release) => ({ release, i: releaseDay(days, release) }))
    .filter(({ i }) => i >= 0);
  const releasedAt = marks.find(({ i }) => i === at)?.release;
  const dayText = releasedAt
    ? `${shortDay(days[at])} · Release: ${releasedAt.name}`
    : shortDay(days[at]);
  return (
    <Box component="section" aria-label="Topic trends" sx={{ p: 2 }}>
      <Stack
        direction="row"
        alignItems="center"
        gap={1.5}
        flexWrap="wrap"
        sx={{ mb: 2 }}
      >
        <Typography
          variant="s1"
          color="text.secondary"
          data-testid="timeline-readout-day"
        >
          {dayText}
        </Typography>
        {series.map(({ topic, color, values }) => (
          <ButtonBase
            key={topic.id}
            aria-pressed={focus === topic.id}
            onClick={() => setFocus(focus === topic.id ? null : topic.id)}
            sx={{
              px: 1,
              py: 0.5,
              typography: "s1",
              gap: 0.75,
              borderRadius: "4px",
              maxWidth: "100%",
              bgcolor: focus === topic.id ? "action.selected" : "transparent",
              "&:hover": { bgcolor: "action.hover" },
              "&:focus-visible": {
                outline: "2px solid",
                outlineColor: "border.focus",
              },
            }}
          >
            <Box
              sx={{
                height: 8,
                width: 8,
                borderRadius: "50%",
                bgcolor: color,
                flexShrink: 0,
              }}
            />
            <Typography variant="s1" noWrap>
              {topic.name}
            </Typography>
            <strong>{metric(values[at], unit)}</strong>
          </ButtonBase>
        ))}
      </Stack>
      <Box sx={{ display: "flex", gap: 1.5 }}>
        <Stack
          justifyContent="space-between"
          sx={{
            height: 196,
            textAlign: "right",
            color: "text.secondary",
            fontSize: 10,
          }}
        >
          {[1, 0.75, 0.5, 0.25, 0].map((f) => (
            <span key={f}>{metric(lo + (hi - lo) * f, unit)}</span>
          ))}
        </Stack>
        <Box
          role="slider"
          tabIndex={0}
          aria-label={measured ? measure.label : "Daily sessions"}
          aria-valuenow={at + 1}
          aria-valuemin={1}
          aria-valuemax={days.length}
          aria-valuetext={`${dayText} · ${description}`}
          onPointerMove={(event) => {
            const rect = event.currentTarget.getBoundingClientRect();
            setIndex(
              Math.max(
                0,
                Math.round(
                  ((event.clientX - rect.left) * (days.length - 1)) /
                    rect.width,
                ),
              ),
            );
          }}
          // The card goes with the pointer or the focus; the legend then
          // reads the last day again.
          onPointerLeave={() => setIndex(null)}
          onBlur={() => setIndex(null)}
          onKeyDown={(event) => {
            const next = {
              ArrowLeft: at - 1,
              ArrowRight: at + 1,
              Home: 0,
              End: days.length - 1,
            }[event.key];
            if (next != null) {
              event.preventDefault();
              setIndex(Math.min(days.length - 1, Math.max(0, next)));
            }
          }}
          sx={{
            height: 184,
            mt: 0.75,
            position: "relative",
            flex: 1,
            minWidth: 0,
            cursor: "crosshair",
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "border.focus",
            },
          }}
        >
          <Box
            component="svg"
            viewBox="0 0 100 100"
            preserveAspectRatio="none"
            aria-hidden="true"
            sx={{ width: "100%", height: "100%", overflow: "visible" }}
          >
            {[0, 25, 50, 75, 100].map((v) => (
              <line
                key={v}
                x1={0}
                x2={100}
                y1={v}
                y2={v}
                stroke={theme.palette.divider}
                strokeDasharray="4 4"
                vectorEffect="non-scaling-stroke"
              />
            ))}
            {series.map(({ topic, values, color }) => (
              <path
                key={topic.id}
                d={values
                  .map((value, i) =>
                    Number.isFinite(value)
                      ? `${Number.isFinite(values[i - 1]) ? "L" : "M"}${x(i)},${y(value)}`
                      : "",
                  )
                  .join(" ")}
                stroke={color}
                strokeWidth={focus === topic.id ? 3 : 2}
                opacity={!focus || focus === topic.id ? 1 : 0.14}
                fill="none"
                strokeLinejoin="round"
                vectorEffect="non-scaling-stroke"
              />
            ))}
            {marks.map(({ release, i }) => (
              <line
                key={release.id ?? `${release.name}-${release.t}`}
                x1={x(i)}
                x2={x(i)}
                y1={0}
                y2={100}
                stroke={theme.palette.text.secondary}
                strokeDasharray="4 4"
                vectorEffect="non-scaling-stroke"
              />
            ))}
            <line
              x1={x(at)}
              x2={x(at)}
              y1={0}
              y2={100}
              stroke={theme.palette.text.disabled}
              strokeDasharray="3 3"
              vectorEffect="non-scaling-stroke"
            />
          </Box>
          {marks.map(({ release, i }) => (
            <Typography
              key={release.id ?? `${release.name}-${release.t}`}
              variant="s3"
              color="text.secondary"
              noWrap
              aria-hidden
              data-testid="timeline-release"
              sx={{
                position: "absolute",
                top: -18,
                left: `${x(i)}%`,
                transform: x(i) > 60 ? "translateX(-100%)" : undefined,
                px: 0.5,
                maxWidth: "45%",
                pointerEvents: "none",
              }}
            >
              {releaseLabel(release)}
            </Typography>
          ))}
          {series.map(
            ({ topic, color, values }) =>
              Number.isFinite(values[at]) &&
              (!focus || focus === topic.id) && (
                <Box
                  key={topic.id}
                  sx={{
                    position: "absolute",
                    left: `${x(at)}%`,
                    top: `${y(values[at])}%`,
                    width: 8,
                    height: 8,
                    borderRadius: "50%",
                    bgcolor: color,
                    border: "1px solid",
                    borderColor: "background.paper",
                    transform: "translate(-50%,-50%)",
                  }}
                />
              ),
          )}
          {index != null && (
            <TimelineTip
              day={days[at]}
              unit={unit}
              left={x(at)}
              rows={series
                .filter(({ topic }) => !focus || focus === topic.id)
                .map(({ topic, color, values }) => ({
                  id: topic.id,
                  name: topic.name,
                  color,
                  value: values[at],
                  before: at > 0 ? values[at - 1] : undefined,
                }))}
            />
          )}
        </Box>
      </Box>
      <Stack
        direction="row"
        justifyContent="space-between"
        sx={{ ml: 5, color: "text.secondary", fontSize: 10 }}
      >
        <span>{shortDay(days[0])}</span>
        <span>{shortDay(days.at(-1))}</span>
      </Stack>
    </Box>
  );
}
TopicTimeline.propTypes = {
  topics: PropTypes.array.isRequired,
  measure: PropTypes.object.isRequired,
  /** The project's releases in the chart's days: `[{ id, name, t }]`. */
  releases: PropTypes.array,
};
