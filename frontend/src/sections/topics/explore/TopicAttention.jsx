import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import { seriesColor } from "src/theme/data-colors";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { deltaText, highlights, metric, shortDay } from "./exploreModel";
import OutcomeBar from "./OutcomeBars";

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
export const titleStyle = {
  typography: "m3",
  fontWeight: 600,
  fontSize: 13,
  lineHeight: 1.5,
};
const caption = { typography: "s1", fontSize: 11, color: "text.secondary" };
const number = {
  fontWeight: 600,
  fontSize: 20,
  letterSpacing: "-.025em",
  lineHeight: 1.3,
};

export function Delta({ reading, measure, comparison }) {
  const { delta, previous } = reading;
  if (!Number.isFinite(delta) || Math.abs(delta) < 1e-8) return null;
  const positive = measure.higher_is_better ? delta > 0 : delta < 0;
  const tone =
    measure.higher_is_better == null
      ? "text.secondary"
      : positive
        ? "success.main"
        : "error.main";
  return (
    <Tooltip
      title={`${comparison || "Previous report"} · ${metric(previous, measure.unit)}`}
      arrow
    >
      <Box
        component="span"
        sx={{
          fontSize: 11,
          fontWeight: 500,
          borderRadius: "4px",
          px: 0.75,
          py: 0.25,
          whiteSpace: "nowrap",
          color: tone,
          bgcolor: (t) =>
            alpha(
              measure.higher_is_better == null
                ? t.palette.text.secondary
                : positive
                  ? t.palette.success.main
                  : t.palette.error.main,
              0.08,
            ),
        }}
      >
        {deltaText(delta, measure.unit)}
      </Box>
    </Tooltip>
  );
}
Delta.propTypes = {
  comparison: PropTypes.string,
  reading: PropTypes.object.isRequired,
  measure: PropTypes.object.isRequired,
};

function Trend({ topic, measure }) {
  const theme = useTheme();
  const [cursor, setCursor] = useState(null);
  const observations = topic.daily.filter((d) => Number.isFinite(d.value));
  const daily = observations.length >= 2;
  const points = daily ? observations : topic.sparkline;
  const unit = daily ? measure.unit : "count";
  const peakSessions = daily
    ? Math.max(
        0,
        ...points.map((p) => (Number.isFinite(p.sessions) ? p.sessions : 0)),
      )
    : 0;
  const color = seriesColor(theme, 0);
  const previous = daily ? topic.measure.previous : null;
  const goal = daily ? topic.goal : null;
  const reference = goal ?? previous;
  if (points.length < 2)
    return (
      <Stack gap={1} justifyContent="center" sx={{ flex: 1, py: 2 }}>
        <Typography variant="s1" color="text.secondary">
          {formatCount(topic.sessions)} sessions
        </Typography>
        <OutcomeBar topic={topic} max={topic.sessions || 1} />
      </Stack>
    );
  const values = points.map((p) => p.value);
  if (Number.isFinite(reference)) values.push(reference);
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
  const start = Date.parse(points[0].date),
    duration = Date.parse(points.at(-1).date) - start;
  const x = (p) =>
    duration ? (596 * (Date.parse(p.date) - start)) / duration + 2 : 300;
  const y = (v) => 4 + 132 * (1 - (v - lo) / (hi - lo || 1));
  const coordinates = points.map((p) => `${x(p)},${y(p.value)}`);
  const last = points.length - 1;
  const index = cursor == null ? last : Math.min(last, cursor);
  const active = points[index];
  const label = daily ? measure.label : "Daily sessions";
  const valueText = `${shortDay(active.date)} · ${metric(active.value, unit)}`;
  const belowTarget =
    Number.isFinite(previous) &&
    measure.higher_is_better != null &&
    (measure.higher_is_better
      ? topic.measure.value < previous
      : topic.measure.value > previous);
  const line = belowTarget ? theme.palette.error.main : color;
  const onset =
    daily && topic.marker && points.find((p) => p.date === topic.marker.date);
  const cut = onset ? points.indexOf(onset) : 0;
  // Start the highlighted segment at the last reading before the marker.
  const beforeChange = Math.max(0, cut - 1);
  const fraction = (p) => `${(100 * x(p)) / 600}%`;
  return (
    <Box
      sx={{
        flex: 1,
        display: "flex",
        flexDirection: "column",
        mt: 1,
        minHeight: { xs: 156, md: 204 },
      }}
    >
      <Stack
        {...horizontal}
        justifyContent="space-between"
        sx={{ ...caption, mb: 0.75 }}
      >
        <span>
          {label}
          {!daily && topic.basic && ` · ${points.length} days`}
        </span>
        {cursor != null ? (
          <span>
            {valueText}
            {daily && Number.isFinite(active.sessions)
              ? ` · ${formatCount(active.sessions)} sessions`
              : ""}
          </span>
        ) : (
          Number.isFinite(reference) && (
            <span>
              {goal != null
                ? "Suggested goal"
                : topic.comparison || "Previous report"}{" "}
              · {metric(reference, unit)}
            </span>
          )
        )}
      </Stack>
      <Box sx={{ display: "flex", gap: 1, flex: 1, py: 0.5 }}>
        <Stack
          justifyContent="space-between"
          sx={{ ...caption, textAlign: "right", minWidth: 32 }}
        >
          {[1, 0.5, 0].map((k) => (
            <span key={k}>{metric(lo + k * (hi - lo), unit)}</span>
          ))}
        </Stack>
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
            {[4, 37, 70, 103, 136].map((v) => (
              <line
                key={v}
                x1="0"
                x2="600"
                y1={v}
                y2={v}
                stroke={theme.palette.divider}
                strokeDasharray="4 3"
                vectorEffect="non-scaling-stroke"
              />
            ))}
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
              <>
                <polyline
                  points={coordinates.slice(0, beforeChange + 1).join(" ")}
                  stroke={color}
                  fill="none"
                  strokeWidth="2"
                  strokeLinejoin="round"
                  vectorEffect="non-scaling-stroke"
                />
                <line
                  x1={x(onset)}
                  x2={x(onset)}
                  y1="0"
                  y2="140"
                  stroke={theme.palette.text.secondary}
                  strokeDasharray="3 3"
                  vectorEffect="non-scaling-stroke"
                />
              </>
            )}
            <polyline
              points={coordinates.slice(beforeChange).join(" ")}
              stroke={line}
              strokeWidth="2"
              strokeLinejoin="round"
              strokeLinecap="round"
              fill="none"
              vectorEffect="non-scaling-stroke"
            />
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
          {cut > 0 && (
            <Box
              title={`${topic.marker.release ? "Release" : "First seen in this sample"} on ${shortDay(onset.date)}`}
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
          )}
          <Box
            sx={{
              position: "absolute",
              width: 8,
              height: 8,
              borderRadius: "50%",
              bgcolor: line,
              border: "1.5px solid",
              borderColor: "background.paper",
              left: fraction(active),
              top: `${(100 * y(active.value)) / 140}%`,
              transform: "translate(-50%,-50%)",
            }}
          />
        </Box>
      </Box>
      <Stack
        {...horizontal}
        justifyContent="space-between"
        sx={{ ...caption, ml: 5 }}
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
};

function Side({ topic, measure, volume, onOpen }) {
  const color = seriesColor(useTheme(), 0);
  const values = topic.sparkline.slice(-14);
  const top = Math.max(1, ...values.map((v) => v.value));
  const count = volume || topic.measure.value == null;
  return (
    <ButtonBase
      onClick={() => onOpen(topic)}
      aria-label={`Open topic: ${topic.name}`}
      sx={{
        ...panel,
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
      <Stack {...horizontal}>
        <Typography noWrap title={topic.name} sx={{ ...titleStyle, flex: 1 }}>
          {topic.name}
        </Typography>
        {topic.chips.includes("new") && (
          <Box
            sx={{
              ...caption,
              px: 0.75,
              bgcolor: "action.hover",
              borderRadius: "4px",
            }}
          >
            New
          </Box>
        )}
      </Stack>
      <Stack {...horizontal} alignItems="baseline">
        <Box sx={number}>
          {count
            ? formatCount(topic.sessions)
            : metric(topic.measure.value, measure.unit)}
        </Box>
        <Box sx={caption}>
          {count ? "sessions" : measure.label.toLowerCase()}
        </Box>
        {!count && (
          <Delta
            reading={topic.measure}
            measure={measure}
            comparison={topic.comparison}
          />
        )}
      </Stack>
      <Box
        sx={{
          mt: "auto",
          minHeight: 24,
          display: "flex",
          alignItems: "center",
        }}
      >
        {count && values.length > 1 ? (
          <Stack
            direction="row"
            alignItems="end"
            gap={0.5}
            sx={{ height: 30, width: "100%" }}
          >
            {values.map((d) => (
              <Box
                key={d.date}
                title={`${shortDay(d.date)} · ${d.value}`}
                sx={{
                  flex: 1,
                  bgcolor: alpha(color, 0.65),
                  borderRadius: "2px 2px 0 0",
                  height: `${(100 * d.value) / top}%`,
                }}
              />
            ))}
          </Stack>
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
          <OutcomeBar topic={topic} max={topic.sessions || 1} />
        )}
      </Box>
      <Stack
        direction="row"
        alignItems="center"
        gap={0.5}
        sx={{ ...caption, mt: 0.5 }}
      >
        Open topic
        <Iconify icon="solar:arrow-right-linear" width={14} />
      </Stack>
    </ButtonBase>
  );
}
Side.propTypes = {
  topic: PropTypes.object.isRequired,
  measure: PropTypes.object.isRequired,
  volume: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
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
  busy,
  onMore,
}) {
  const [lead, ...others] = ranked?.length
    ? ranked
    : highlights(topics, measure);
  if (!lead) return null;
  const volume = lead.measure.value == null;
  const declining =
    Number.isFinite(lead.measure.delta) &&
    measure.higher_is_better != null &&
    (measure.higher_is_better
      ? lead.measure.delta < 0
      : lead.measure.delta > 0);
  return (
    <Box component="section" aria-label="Worth your attention">
      <Stack {...horizontal} sx={{ mb: 1.25 }}>
        <Typography component="h2" sx={{ ...titleStyle, flex: 1 }}>
          Worth your attention
        </Typography>
        <Button
          size="small"
          onClick={onMore}
          endIcon={<Iconify icon="solar:arrow-down-linear" width={15} />}
        >
          More views
        </Button>
      </Stack>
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
        <Stack sx={{ ...panel, p: 2, minHeight: 262 }}>
          <Stack {...horizontal} flexWrap="wrap">
            <Typography
              component="h3"
              sx={{
                ...titleStyle,
                flex: "1 1 145px",
                overflowWrap: "anywhere",
              }}
            >
              {lead.headline || lead.name}
              {!lead.headline && declining && measure.id === "resolution_rate"
                ? " · Resolution fell"
                : ""}
            </Typography>
            {!volume &&
              Number.isFinite(lead.measure.previous) &&
              Number.isFinite(lead.measure.delta) &&
              Math.abs(lead.measure.delta) > 1e-8 && (
                <Box
                  sx={{
                    fontSize: 15,
                    color: "text.secondary",
                    whiteSpace: "nowrap",
                  }}
                  title={lead.comparison || "Previous report"}
                >
                  {metric(lead.measure.previous, measure.unit)} →
                </Box>
              )}
            <Box
              sx={{
                ...number,
                color: declining ? "error.main" : "text.primary",
              }}
            >
              {volume
                ? formatCount(lead.sessions)
                : metric(lead.measure.value, measure.unit)}
            </Box>
            {volume && <Box sx={caption}>sessions</Box>}
            {!volume && lead.basic && (
              <Box sx={caption}>{measure.label.toLowerCase()}</Box>
            )}
            <Delta
              reading={lead.measure}
              measure={measure}
              comparison={lead.comparison}
            />
          </Stack>
          <Trend key={lead.id} topic={lead} measure={measure} />
          <Stack
            {...horizontal}
            flexWrap="wrap"
            justifyContent="flex-end"
            sx={{ mt: 1.5 }}
          >
            {onFix && (
              <Button
                size="small"
                variant="contained"
                color="inherit"
                disabled={busy || !lead.sessions}
                sx={{ mr: "auto" }}
                onClick={() => onFix(lead)}
                startIcon={<Iconify icon="solar:play-linear" width={15} />}
              >
                Simulate fix
              </Button>
            )}
            {onWhy && (
              <Button
                size="small"
                color="inherit"
                disabled={busy || !lead.sessions}
                variant="outlined"
                startIcon={
                  <Iconify icon="solar:graph-down-linear" width={15} />
                }
                onClick={() => onWhy(lead)}
              >
                {lead.measure.delta < 0 ? "Why it dropped" : "Explain change"}
              </Button>
            )}
            {onExplain && (
              <Button
                size="small"
                variant="contained"
                color="inherit"
                disabled={busy || !lead.sessions}
                onClick={() => onExplain(lead)}
                startIcon={
                  <Iconify icon="solar:document-text-linear" width={16} />
                }
              >
                Explain in Reports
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
              endIcon={<Iconify icon="solar:arrow-right-linear" width={15} />}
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
  onWhy: PropTypes.func,
  ranked: PropTypes.array,
  onCompare: PropTypes.func,
  busy: PropTypes.bool,
  onMore: PropTypes.func.isRequired,
};
