import React, { useContext, useMemo, useState } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  Stack,
  Typography,
  useTheme,
} from "@mui/material";
import { seriesColor } from "src/theme/data-colors";
import { Swatch } from "src/sections/projects/Insights/parts";
import {
  formatCost,
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { categoryResolution } from "./topicsFromInsights";
import { detailMarker, detailTrend, priorCategory } from "./topicDetailData";
import { insightsKeys } from "src/sections/projects/Insights/insightsApi";
import { useRunUnits } from "./useRunUnits";
import { FLOOR_SESSIONS, MIN_CELL } from "./api/splitApi";

const DAY = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  timeZone: "UTC",
});
const dayLabel = (day) => DAY.format(new Date(day));
const area = {
  border: "1px solid",
  borderColor: "divider",
  borderRadius: 1,
  minWidth: 0,
};
const numbers = { fontVariantNumeric: "tabular-nums" };

function changeText(current, prior, points = false) {
  if (
    !Number.isFinite(current) ||
    !Number.isFinite(prior) ||
    (!points && prior <= 0)
  )
    return null;
  const change = ((current - prior) * 100) / (points ? 1 : prior);
  const magnitude = Math.abs(change);
  if (magnitude < 0.05) return null;
  return `${change < 0 ? "↓" : "↑"} ${Number(magnitude.toFixed(1))}${points ? " pp" : "%"}`;
}

function TopicNumbers({ topic, run }) {
  const client = useContext(QueryClientContext);
  const id = run.result?.changes?.previous_run_id;
  const prior = priorCategory(
    run,
    topic,
    id && client?.getQueryState(insightsKeys.run(id)),
  );
  const stats = topic.stats;
  const change = run.result?.changes?.categories?.find(
    (c) => c.category_id === topic.id,
  );
  const prev = change?.previous_count ?? prior?.stats?.count;
  const before = change?.is_new ? null : prior?.stats;
  const values = [
    [
      "Sessions",
      formatCount(stats.count),
      !change?.is_new && Number.isFinite(prev)
        ? changeText(stats.count, prev) ?? `Previous run · ${formatCount(prev)}`
        : null,
    ],
    [
      "Resolution rate",
      formatPercent(categoryResolution(topic)),
      changeText(
        categoryResolution(topic),
        before && categoryResolution(prior),
        true,
      ),
    ],
    ["Users", formatCount(stats.users), changeText(stats.users, before?.users)],
    [
      "Escalated",
      Object.keys(stats.outcomes ?? {}).length
        ? formatCount(stats.outcomes.escalated ?? 0)
        : "–",
      changeText(stats.outcomes?.escalated, before?.outcomes?.escalated),
    ],
    // The Insights stats endpoint supplies the mean cost per analysed unit.
    [
      "Cost per session",
      formatCost(stats.cost),
      changeText(stats.cost, before?.cost),
    ],
  ];
  return (
    <Box
      component="dl"
      aria-label="Topic metrics"
      sx={{
        ...area,
        m: 0,
        display: "grid",
        gap: "1px",
        bgcolor: "divider",
        overflow: "hidden",
        gridTemplateColumns: {
          xs: "repeat(2, minmax(0, 1fr))",
          md: "repeat(5, minmax(0, 1fr))",
        },
      }}
    >
      {values.map(([label, value, note], i) => (
        <Box
          key={label}
          sx={{
            px: 2,
            py: 1.5,
            bgcolor: "background.paper",
            minWidth: 0,
            gridColumn: { xs: i === 4 ? "1 / -1" : "auto", md: "auto" },
          }}
        >
          <Typography component="dt" variant="s1" color="text.secondary">
            {label}
          </Typography>
          <Typography
            component="dd"
            sx={{
              ...numbers,
              m: 0,
              mt: 0.5,
              fontSize: 20,
              fontWeight: 600,
              overflowWrap: "anywhere",
            }}
          >
            {value}
          </Typography>
          {note && (
            <Typography
              component="dd"
              variant="s1"
              title={
                note.startsWith("Previous")
                  ? undefined
                  : "Compared with the previous report"
              }
              sx={{
                m: 0,
                mt: 0.5,
                display: "inline-block",
                px: 0.75,
                py: 0.25,
                borderRadius: "4px",
                bgcolor: "action.hover",
                ...numbers,
              }}
              color="text.secondary"
            >
              {note}
            </Typography>
          )}
        </Box>
      ))}
    </Box>
  );
}

TopicNumbers.propTypes = {
  topic: PropTypes.object.isRequired,
  run: PropTypes.object.isRequired,
};

// "+3 pts", "−2 pts", "±0 pts": a day's resolution against the day before.
function dayChange(point, before) {
  if (point?.resolution == null || before?.resolution == null) return null;
  const points = Math.round((point.resolution - before.resolution) * 100);
  const sign = points > 0 ? "+" : points < 0 ? "−" : "±";
  return `${sign}${Math.abs(points)} pts vs the day before`;
}

const pointLabel = ({ day, resolution, sessions }, before, lineName) =>
  [
    dayLabel(day),
    `${formatCount(sessions)} ${sessions === 1 ? "session" : "sessions"}`,
    resolution != null &&
      (lineName
        ? `${lineName} ${formatPercent(resolution)}`
        : `${formatPercent(resolution)} resolved`),
    dayChange({ resolution }, before),
  ]
    .filter(Boolean)
    .join(" · ");

const FULL_AXIS = { floor: 0, marks: [0, 0.25, 0.5, 0.75, 1] };

// The rate axis: 0-100% by default. A fitted axis starts at the tens below
// the lowest reading (less 5 points), so a 92% → 61% fall fills the chart
// (50-100%); readings near zero keep the full axis.
export function rateAxis(values, fit = false) {
  if (!fit) return FULL_AXIS;
  const finite = values.filter(Number.isFinite);
  if (!finite.length) return FULL_AXIS;
  // Rounded before the floor: (0.85 - 0.05) * 10 is 7.999999999999999, and
  // the server's rates (4 places) often land on such exact values.
  const tens = Number(((Math.min(...finite) - 0.05) * 10).toFixed(6));
  const floor = Math.floor(tens) / 10;
  if (floor < 0.4) return FULL_AXIS;
  // In whole points, so the marks land on 100% exactly.
  const step = 1 - floor > 0.3 ? 10 : 5;
  const marks = [];
  for (let point = Math.round(floor * 100); point <= 100; point += step)
    marks.push(point / 100);
  return { floor, marks };
}

// The line through the daily rates. A gap day starts a new stretch. Smooth
// segments are cubics with flat handles at both ends, so a curve never
// leaves the range between its two readings.
function linePath(series, x, y, smooth) {
  return series
    .flatMap((p, i) => {
      if (p.resolution == null) return [];
      const prev = series[i - 1];
      if (prev?.resolution == null) return [`M${x(i)},${y(p.resolution)}`];
      if (!smooth) return [`L${x(i)},${y(p.resolution)}`];
      const mid = (x(i - 1) + x(i)) / 2;
      return [
        `C${mid},${y(prev.resolution)} ${mid},${y(p.resolution)} ${x(i)},${y(p.resolution)}`,
      ];
    })
    .join(" ");
}

// One value of the hovered day: its key (a line or a bar), its name and the
// value, which leads.
function TipRow({ mark, name, value }) {
  return (
    <Stack direction="row" alignItems="center" spacing={0.75}>
      {mark}
      <Typography variant="s1" color="text.secondary" sx={{ flexGrow: 1 }}>
        {name}
      </Typography>
      <Typography variant="s1" sx={{ ...numbers, fontWeight: 600, pl: 1.5 }}>
        {value}
      </Typography>
    </Stack>
  );
}

TipRow.propTypes = {
  mark: PropTypes.node.isRequired,
  name: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
};

/**
 * The hovered day beside the crosshair, as a hover card: its date (and the
 * release first seen that day), its resolution with the change against the
 * day before, and its sessions. It stays clear of the pointer and flips to
 * the left of the crosshair in the chart's right half. The slider's value
 * text says the same to a screen reader.
 */
function PointTip({
  point,
  before,
  marker,
  left,
  stroke,
  rate,
  lineName = "Resolved",
  volumeName = "Sessions",
}) {
  const theme = useTheme();
  const change = dayChange(point, before);
  return (
    <Box
      aria-hidden="true"
      data-testid="detail-chart-tip"
      sx={{
        position: "absolute",
        top: 0,
        left: `${left}%`,
        transform:
          left > 55 ? "translateX(calc(-100% - 12px))" : "translateX(12px)",
        zIndex: 2,
        pointerEvents: "none",
        minWidth: 150,
        p: 1.5,
        borderRadius: "8px",
        bgcolor: "background.paper",
        border: "1px solid",
        borderColor: theme.palette.border?.default || "divider",
        boxShadow: theme.customShadows?.dropdown,
        whiteSpace: "nowrap",
      }}
    >
      <Typography
        variant="s1"
        sx={{ display: "block", fontWeight: 600, mb: 0.5 }}
      >
        {dayLabel(point.day)}
        {marker ? ` · ${marker.label}` : ""}
      </Typography>
      <Stack spacing={0.5}>
        {rate && point.resolution != null && (
          <TipRow
            mark={
              <Box
                component="span"
                sx={{ width: 12, height: 2, borderRadius: 1, bgcolor: stroke }}
              />
            }
            name={lineName}
            value={formatPercent(point.resolution)}
          />
        )}
        {change && (
          <Typography variant="s3" color="text.secondary">
            {change}
          </Typography>
        )}
        <TipRow
          mark={<Swatch size={8} color={theme.palette.status.neutral.border} />}
          name={volumeName}
          value={formatCount(point.sessions)}
        />
      </Stack>
    </Box>
  );
}

PointTip.propTypes = {
  point: PropTypes.object.isRequired,
  before: PropTypes.object,
  marker: PropTypes.object,
  left: PropTypes.number.isRequired,
  stroke: PropTypes.string.isRequired,
  rate: PropTypes.bool,
  lineName: PropTypes.string,
  volumeName: PropTypes.string,
};

/**
 * The daily resolution chart. By default it reads as it always has. On the
 * live topic page, `period` puts the period's own figures in the header
 * ({from, to, worse, tip}: the compared period's rate, this period's and
 * whether the change is a clear worsening, true, or improvement, false),
 * `fit` fits the rate axis to the readings and `smooth` draws a smooth line
 * with a dot only where it is read. Any other rate draws the same way:
 * `title` heads it ("Ended badly over time") and `lineName` names its line
 * ("Ended"). `threshold` ({value, label}) draws an alert's dashed line
 * ("Alert below 85%").
 */
export function DetailChart({
  series,
  marker,
  pending,
  retry,
  period,
  fit = false,
  smooth = false,
  title,
  lineName,
  threshold,
  endpoints = true,
  volumeName = "Sessions",
  plotHeight = 170,
}) {
  const theme = useTheme();
  const stroke = seriesColor(theme, 0);
  const [hover, setHover] = useState(null);
  if (series.length < 2) return null;
  const valid = series.filter((p) => p.resolution != null);
  const start = valid[0]?.resolution;
  const last = valid.at(-1)?.resolution;
  const max = Math.max(1, ...series.map((p) => p.sessions));
  const rate = valid.length > 0;
  const periodShown =
    Number.isFinite(period?.from) && Number.isFinite(period?.to);
  const line = Number.isFinite(threshold?.value) ? threshold : null;
  const axis = rateAxis(
    [
      ...valid.map((p) => p.resolution),
      ...(periodShown ? [period.from, period.to] : []),
      ...(line ? [line.value] : []),
    ],
    fit && rate,
  );
  const share = (r) => (r - axis.floor) / (1 - axis.floor);
  const tone =
    period?.worse === true
      ? "error.main"
      : period?.worse === false
        ? "success.main"
        : "text.primary";
  const x = (i) => 100 * ((i + 0.5) / series.length);
  const cohorts = marker?.cohorts ?? [];
  const releases = cohorts.map((group) => ({
    ...group,
    index: series.findIndex((p) => p.day === group.date),
  }));
  const comparable =
    releases.length > 1 &&
    releases.every(
      (group) =>
        group.index >= 0 &&
        group.sessions >= MIN_CELL &&
        Number.isFinite(group.resolution),
    ) &&
    releases.reduce((sum, group) => sum + group.sessions, 0) >=
      FLOOR_SESSIONS &&
    series.reduce((sum, day) => sum + day.sessions, 0) ===
      releases.reduce((sum, group) => sum + group.sessions, 0);
  const overlapping = releases.some(
    (group, i) => i > 0 && group.date <= releases[i - 1].last,
  );
  const markers = releases.slice(1).filter((group) => group.index >= 0);
  const y = (r) => 100 * (1 - share(r));
  const path = linePath(series, x, y, smooth);
  // A smooth line shows a dot only where it is read, and on a day with no
  // reading either side (no line would show it).
  const dotted = (i) =>
    !smooth ||
    i === hover ||
    (series[i - 1]?.resolution == null && series[i + 1]?.resolution == null);
  const selection = series[hover];
  const cursor = selection ? hover : series.length - 1;
  const inspect = (event) => {
    const rect = event.currentTarget.getBoundingClientRect();
    const point = Math.floor(
      ((event.clientX - rect.left) * series.length) / rect.width,
    );
    if (Number.isFinite(point))
      setHover(Math.max(0, Math.min(series.length - 1, point)));
  };
  const marks = axis.marks;
  const lineLabel = rate
    ? title || "Resolution rate over time"
    : "Sessions over time";
  const legend = lineName || "Resolved";
  return (
    <Box sx={{ ...area, p: 2 }} component="section" aria-label={lineLabel}>
      <Stack
        direction="row"
        useFlexGap
        flexWrap="wrap"
        alignItems="center"
        gap={1.5}
        sx={{ mb: markers.length ? 4.5 : 3 }}
      >
        <Typography component="h3" variant="m3" sx={{ fontWeight: 600 }}>
          {lineLabel}
        </Typography>
        {/* The hovered day, with its release, reads in the card beside the
            crosshair (PointTip). */}
        {periodShown && rate ? (
          <Typography
            variant="s1"
            sx={numbers}
            title={period.tip || undefined}
            data-testid="detail-chart-period"
          >
            {formatPercent(period.from)} →{" "}
            <Box
              component="span"
              sx={{
                color: tone,
                fontWeight: period.worse == null ? 400 : 600,
              }}
            >
              {formatPercent(period.to)}
            </Box>
          </Typography>
        ) : (
          endpoints &&
          !comparable &&
          valid.length >= 2 && (
            <Typography variant="s1" sx={numbers}>
              {formatPercent(start)} → {formatPercent(last)}
            </Typography>
          )
        )}
        <Box sx={{ flexGrow: 1 }} />
        {pending && (
          <Typography variant="s1" color="text.secondary">
            Loading outcomes…
          </Typography>
        )}
        {retry && (
          <Button size="small" onClick={retry}>
            Retry outcomes
          </Button>
        )}
        {rate && (
          <Stack direction="row" alignItems="center" spacing={0.5}>
            <Box
              component="span"
              sx={{ width: 14, height: 2, bgcolor: stroke }}
            />
            <Typography variant="s1" color="text.secondary">
              {legend}
            </Typography>
          </Stack>
        )}
        <Stack direction="row" alignItems="center" spacing={0.5}>
          <Swatch size={8} color={theme.palette.status.neutral.border} />
          <Typography variant="s1" color="text.secondary">
            {volumeName}
          </Typography>
        </Stack>
      </Stack>
      <Box sx={{ position: "relative", height: plotHeight, mx: 4.5, mb: 3 }}>
        {markers.map(({ date, label, index: firstSeen, onOpen }, i) => (
          <Box
            key={date}
            sx={{
              position: "absolute",
              insetBlock: 0,
              left: `${x(firstSeen)}%`,
              borderLeft: "1px dashed",
              borderColor: "text.secondary",
              zIndex: 1,
              pointerEvents: "none",
            }}
          >
            {/* A release with an explanation to open: its label opens it. */}
            <Typography
              variant="s1"
              color="text.secondary"
              noWrap
              {...(onOpen && {
                component: "button",
                type: "button",
                onClick: onOpen,
                title: `See why this changed around ${label}`,
                "data-testid": "topic-release-why",
              })}
              sx={{
                position: "absolute",
                top: -23,
                left: 0,
                transform: (markers.length > 1 ? i === 0 : x(firstSeen) > 50)
                  ? "translateX(-100%)"
                  : "none",
                maxWidth: { xs: "25vw", sm: "20vw" },
                fontSize: 11,
                ...(onOpen && {
                  pointerEvents: "auto",
                  cursor: "pointer",
                  border: 0,
                  p: 0,
                  bgcolor: "transparent",
                  textDecoration: "underline dotted",
                  "&:hover": { color: "text.primary" },
                  "&:focus-visible": {
                    outline: "2px solid",
                    outlineColor: "border.focus",
                  },
                }),
              }}
            >
              {label} · first seen {dayLabel(date)}
            </Typography>
          </Box>
        ))}
        {line && rate && (
          <Box
            data-testid="detail-chart-threshold"
            sx={{
              position: "absolute",
              insetInline: 0,
              bottom: `${share(line.value) * 100}%`,
              borderTop: "1px dashed",
              borderColor: "error.main",
              zIndex: 1,
              pointerEvents: "none",
            }}
          >
            <Typography
              variant="s3"
              color="error.main"
              sx={{
                position: "absolute",
                right: 0,
                bottom: 2,
                bgcolor: "background.paper",
                px: 0.5,
              }}
            >
              {line.label}
            </Typography>
          </Box>
        )}
        {marks.map((mark) => (
          <Box
            key={mark}
            sx={{
              position: "absolute",
              insetInline: 0,
              bottom: `${share(mark) * 100}%`,
              borderTop: "1px dashed",
              borderColor: "divider",
            }}
          >
            {rate && (
              <Typography
                variant="s1"
                color="text.secondary"
                sx={{
                  ...numbers,
                  position: "absolute",
                  right: "calc(100% + 6px)",
                  transform: "translateY(-50%)",
                }}
              >
                {formatPercent(mark)}
              </Typography>
            )}
            {Number.isInteger(max * share(mark)) && (
              <Typography
                variant="s1"
                color="text.secondary"
                sx={{
                  ...numbers,
                  position: "absolute",
                  left: "calc(100% + 6px)",
                  transform: "translateY(-50%)",
                }}
              >
                {formatCount(max * share(mark))}
              </Typography>
            )}
          </Box>
        ))}
        <Stack
          direction="row"
          sx={{
            position: "absolute",
            inset: 0,
            alignItems: "flex-end",
            pointerEvents: "none",
          }}
        >
          {series.map(({ day, sessions }) => (
            <Box
              key={day}
              sx={{
                flex: 1,
                height: `${(100 * sessions) / max}%`,
                mx: `${12 / series.length}%`,
                bgcolor: "status.neutral.border",
                opacity: selection?.day === day ? 0.85 : 0.45,
                borderRadius: "3px 3px 0 0",
              }}
            />
          ))}
        </Stack>
        <Box
          component="svg"
          aria-hidden="true"
          width="100%"
          height="100%"
          viewBox="0 0 100 100"
          preserveAspectRatio="none"
          sx={{ position: "absolute", inset: 0, overflow: "visible" }}
        >
          {selection && (
            <line
              x1={x(hover)}
              x2={x(hover)}
              y1="0"
              y2="100"
              stroke={theme.palette.text.secondary}
              vectorEffect="non-scaling-stroke"
              strokeDasharray="3 3"
            />
          )}
          <path
            d={path}
            fill="none"
            stroke={stroke}
            strokeWidth={2}
            vectorEffect="non-scaling-stroke"
            strokeLinejoin="round"
          />
        </Box>
        {series.map((point, i) => (
          <React.Fragment key={point.day}>
            {point.resolution != null && dotted(i) && (
              <Box
                sx={{
                  position: "absolute",
                  top: `${y(point.resolution)}%`,
                  left: `${x(i)}%`,
                  transform: "translate(-50%, -50%)",
                  width: i === hover ? 8 : 5,
                  height: i === hover ? 8 : 5,
                  borderRadius: "50%",
                  bgcolor: stroke,
                }}
              />
            )}
            {(i === 0 ||
              i === series.length - 1 ||
              (series.length >= 5 && i === Math.floor(series.length / 2))) && (
              <Typography
                variant="s1"
                color="text.secondary"
                sx={{
                  position: "absolute",
                  top: "calc(100% + 6px)",
                  left: `${x(i)}%`,
                  transform: "translateX(-50%)",
                  whiteSpace: "nowrap",
                }}
              >
                {dayLabel(point.day)}
              </Typography>
            )}
          </React.Fragment>
        ))}
        <Box
          role="slider"
          aria-label="Inspect daily sessions"
          aria-valuemin={1}
          aria-valuemax={series.length}
          aria-valuenow={cursor + 1}
          aria-valuetext={pointLabel(
            series[cursor],
            series[cursor - 1],
            lineName,
          )}
          tabIndex={0}
          onPointerMove={inspect}
          onPointerDown={inspect}
          onPointerLeave={() => setHover(null)}
          onBlur={() => setHover(null)}
          onFocus={() => setHover(cursor)}
          onKeyDown={(event) => {
            const target = {
              ArrowLeft: cursor - 1,
              ArrowDown: cursor - 1,
              ArrowRight: cursor + 1,
              ArrowUp: cursor + 1,
              Home: 0,
              End: series.length - 1,
            }[event.key];
            if (target != null) {
              event.preventDefault();
              setHover(Math.max(0, Math.min(series.length - 1, target)));
            }
          }}
          sx={{
            position: "absolute",
            inset: 0,
            cursor: "crosshair",
            touchAction: "pan-y",
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "border.focus",
              outlineOffset: 4,
            },
          }}
        />
        {selection && (
          <PointTip
            point={selection}
            before={series[hover - 1]}
            marker={markers.find((group) => group.date === selection.day)}
            left={x(hover)}
            stroke={stroke}
            rate={rate}
            lineName={legend}
            volumeName={volumeName}
          />
        )}
      </Box>
      {comparable && (
        <Box sx={{ pt: 1.5 }}>
          <Box
            component="div"
            role="group"
            aria-label="Resolution by version"
            sx={{
              display: "grid",
              gap: 1,
              gridTemplateColumns: {
                xs: "1fr",
                sm: `repeat(${releases.length},minmax(0,1fr))`,
              },
            }}
          >
            {releases.map(({ label, date, resolution, sessions, index }, i) => {
              const delta =
                i > 0 && !overlapping
                  ? changeText(resolution, releases[i - 1].resolution, true)
                  : null;
              const tone = !delta
                ? "text.secondary"
                : resolution < releases[i - 1].resolution
                  ? "error.main"
                  : "success.main";
              return (
                <ButtonBase
                  key={date}
                  onClick={() => setHover(index)}
                  title={`Inspect ${dayLabel(date)} · first seen ${label}`}
                  sx={{
                    p: 1.25,
                    display: "block",
                    textAlign: "left",
                    minWidth: 0,
                    borderRadius: 1,
                    bgcolor: "background.neutral",
                    "&:hover, &.Mui-focusVisible": {
                      bgcolor: "action.selected",
                    },
                    "&.Mui-focusVisible": {
                      outline: "2px solid",
                      outlineColor: "border.focus",
                    },
                  }}
                >
                  <Stack
                    direction="row"
                    alignItems="center"
                    gap={1}
                    sx={{ mb: 0.5 }}
                  >
                    <Typography
                      variant="s1"
                      noWrap
                      title={label}
                      sx={{ fontWeight: 600, flex: 1 }}
                    >
                      {label}
                    </Typography>
                    <Typography variant="s1" color="text.secondary" noWrap>
                      {formatCount(sessions)}{" "}
                      {sessions === 1 ? "session" : "sessions"}
                    </Typography>
                  </Stack>
                  <Stack direction="row" alignItems="center" gap={1}>
                    <Typography variant="m3" sx={{ fontWeight: 600 }}>
                      {formatPercent(resolution)}
                    </Typography>
                    <Box
                      sx={{
                        height: 5,
                        borderRadius: 1,
                        bgcolor: "divider",
                        flex: 1,
                      }}
                    >
                      <Box
                        sx={{
                          height: "100%",
                          width: `${resolution * 100}%`,
                          borderRadius: 1,
                          bgcolor: stroke,
                        }}
                      />
                    </Box>
                    {delta && (
                      <Typography variant="s1" color={tone}>
                        {delta}
                      </Typography>
                    )}
                  </Stack>
                </ButtonBase>
              );
            })}
          </Box>
          {overlapping && (
            <Typography
              variant="s1"
              color="text.secondary"
              sx={{ mt: 1, display: "block" }}
            >
              Versions overlap. Each rate uses sessions on that version.
            </Typography>
          )}
        </Box>
      )}
    </Box>
  );
}

DetailChart.propTypes = {
  series: PropTypes.array.isRequired,
  marker: PropTypes.object,
  pending: PropTypes.bool,
  retry: PropTypes.func,
  period: PropTypes.shape({
    from: PropTypes.number,
    to: PropTypes.number,
    worse: PropTypes.bool,
    tip: PropTypes.string,
  }),
  fit: PropTypes.bool,
  smooth: PropTypes.bool,
  title: PropTypes.string,
  lineName: PropTypes.string,
  threshold: PropTypes.shape({
    value: PropTypes.number,
    label: PropTypes.string,
  }),
  // Without a period, show the first and last days' rates in its place.
  endpoints: PropTypes.bool,
  // The bars' name in the legend and the crosshair card: "Calls", "Runs".
  volumeName: PropTypes.string,
  plotHeight: PropTypes.number,
};

export default function TopicDetailSummary({ topic, run }) {
  const available = topic.stats?.count > 0;
  const hasOutcomes = Object.keys(topic.stats?.outcomes ?? {}).length > 0;
  const canTrend = Object.keys(topic.stats?.daily ?? {}).length > 0;
  const units = useRunUnits(run.id, {
    enabled: available && hasOutcomes && canTrend,
  });
  const series = useMemo(
    () => detailTrend(topic, run, units.isError ? [] : units.data),
    [topic, run, units.data, units.isError],
  );
  const marker = useMemo(
    () => (units.isError ? null : detailMarker(topic, run, units.data)),
    [topic, run, units.data, units.isError],
  );
  if (!available) return null;
  return (
    <Stack spacing={2.5} sx={{ px: 2, py: 2 }}>
      <TopicNumbers topic={topic} run={run} />
      <DetailChart
        series={series}
        marker={marker}
        pending={units.isLoading}
        retry={units.isError ? units.refetch : undefined}
      />
    </Stack>
  );
}

TopicDetailSummary.propTypes = {
  topic: PropTypes.object.isRequired,
  run: PropTypes.object.isRequired,
};
