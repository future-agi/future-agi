import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Typography, useTheme } from "@mui/material";
import { seriesColor } from "src/theme/data-colors";
import { Swatch } from "src/sections/projects/Insights/parts";
import {
  formatCost,
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { categoryResolution } from "./topicsFromInsights";
import { detailTrend } from "./topicDetailData";
import { useRunUnits } from "./useRunUnits";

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

function TopicNumbers({ topic, run }) {
  const stats = topic.stats;
  const change = run.result?.changes?.categories?.find(
    (c) => c.category_id === topic.id,
  );
  const prev = change?.previous_count;
  const values = [
    [
      "Sessions",
      formatCount(stats.count),
      !change?.is_new && Number.isFinite(prev)
        ? `Previous run · ${formatCount(prev)}`
        : null,
    ],
    ["Resolution rate", formatPercent(categoryResolution(topic))],
    ["Users", formatCount(stats.users)],
    [
      "Escalated",
      Object.keys(stats.outcomes ?? {}).length
        ? formatCount(stats.outcomes.escalated ?? 0)
        : "–",
    ],
    // The Insights stats endpoint supplies the mean cost per analysed unit.
    ["Cost per session", formatCost(stats.cost)],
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
              sx={{ m: 0, mt: 0.25 }}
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

const pointLabel = ({ day, resolution, sessions }) =>
  [
    dayLabel(day),
    `${formatCount(sessions)} ${sessions === 1 ? "session" : "sessions"}`,
    resolution != null && `${formatPercent(resolution)} resolved`,
  ]
    .filter(Boolean)
    .join(" · ");

function DetailChart({ series, pending, retry }) {
  const theme = useTheme();
  const stroke = seriesColor(theme, 0);
  const [hover, setHover] = useState(null);
  if (series.length < 2) return null;
  const valid = series.filter((p) => p.resolution != null);
  const start = valid[0]?.resolution;
  const last = valid.at(-1)?.resolution;
  const max = Math.max(1, ...series.map((p) => p.sessions));
  const rate = valid.length > 0;
  const x = (i) => 100 * ((i + 0.5) / series.length);
  const y = (r) => 100 * (1 - r);
  const lines = series.flatMap((p, i) =>
    p.resolution == null
      ? []
      : [
          `${series[i - 1]?.resolution == null ? "M" : "L"}${x(i)},${y(p.resolution)}`,
        ],
  );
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
  const marks = [0, 0.25, 0.5, 0.75, 1];
  const lineLabel = rate ? "Resolution rate over time" : "Sessions over time";
  return (
    <Box sx={{ ...area, p: 2 }} component="section" aria-label={lineLabel}>
      <Stack
        direction="row"
        useFlexGap
        flexWrap="wrap"
        alignItems="center"
        gap={1.5}
        sx={{ mb: 3 }}
      >
        <Typography component="h3" variant="m3" sx={{ fontWeight: 600 }}>
          {lineLabel}
        </Typography>
        {selection ? (
          <Typography variant="s1" sx={numbers}>
            {pointLabel(selection)}
          </Typography>
        ) : (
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
              Resolved
            </Typography>
          </Stack>
        )}
        <Stack direction="row" alignItems="center" spacing={0.5}>
          <Swatch size={8} color={theme.palette.status.neutral.border} />
          <Typography variant="s1" color="text.secondary">
            Sessions
          </Typography>
        </Stack>
      </Stack>
      <Box sx={{ position: "relative", height: 190, mx: 4.5, mb: 3 }}>
        {marks.map((mark) => (
          <Box
            key={mark}
            sx={{
              position: "absolute",
              insetInline: 0,
              bottom: `${mark * 100}%`,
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
            {Number.isInteger(max * mark) && (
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
                {formatCount(max * mark)}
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
          <path
            d={lines.join(" ")}
            fill="none"
            stroke={stroke}
            strokeWidth={2}
            vectorEffect="non-scaling-stroke"
            strokeLinejoin="round"
          />
        </Box>
        {series.map((point, i) => (
          <React.Fragment key={point.day}>
            {point.resolution != null && (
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
          aria-valuetext={pointLabel(series[cursor])}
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
      </Box>
    </Box>
  );
}

DetailChart.propTypes = {
  series: PropTypes.array.isRequired,
  pending: PropTypes.bool,
  retry: PropTypes.func,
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
  if (!available) return null;
  return (
    <Stack spacing={2.5} sx={{ px: 2, py: 2 }}>
      <TopicNumbers topic={topic} run={run} />
      <DetailChart
        series={series}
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
