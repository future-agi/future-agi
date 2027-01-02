import React, { useEffect, useRef } from "react";
import ApexCharts from "apexcharts";
import { format, parseISO } from "date-fns";
import {
  Box,
  Stack,
  Tooltip,
  Typography,
  alpha,
  useTheme,
} from "@mui/material";
import PropTypes from "prop-types";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state";
import { useErrorFeedTrends } from "src/api/errorFeed/error-feed";
import ProjectChangesLink from "src/sections/topics/why/ProjectChangesLink";
import { viewerTimeZone } from "src/sections/common/format/fmt";
import { useEndErrorFeedTabTimer } from "../errorFeedActionTimers";
import { useSharedIssue } from "../sharedIssueContext";
import { LoadingScreen } from "src/components/loading-screen";

const TRENDS_WINDOW_DAYS = 14;
// The API's value for a metric with nothing to measure in the window.
const NO_DATA = "—";

const MAX_COUNT_TICKS = 5;

const niceIntegerStep = (rawStep) => {
  const magnitude = 10 ** Math.floor(Math.log10(Math.max(1, rawStep)));
  const nice = [1, 2, 5, 10].find((m) => m * magnitude >= rawStep);
  return nice * magnitude;
};

// Labels from 1000 up print as `x.yk`, so a step below 100 would repeat them.
const K_RANGE_MIN_STEP = 100;

// Counts are whole numbers: an integer step keeps every tick label distinct.
// `fromZero` anchors the axis at 0, as bar lengths are read from zero.
const integerCountAxis = (values, { fromZero = false } = {}) => {
  const finite = values.filter(Number.isFinite);
  const low = finite.length && !fromZero ? Math.floor(Math.min(...finite)) : 0;
  const high = finite.length ? Math.ceil(Math.max(...finite)) : 0;
  const gridFor = (step) => {
    const min = Math.floor(low / step) * step;
    const steps = Math.max(1, Math.ceil((high - min) / step));
    if (step < K_RANGE_MIN_STEP && min + step * steps >= 1000) {
      return gridFor(K_RANGE_MIN_STEP);
    }
    return { min, step, steps };
  };
  let grid = gridFor(
    niceIntegerStep(Math.ceil((high - low) / MAX_COUNT_TICKS)),
  );
  // Flooring the min onto the grid can cost a step; widen until it fits.
  while (grid.steps > MAX_COUNT_TICKS) {
    grid = gridFor(niceIntegerStep(grid.step + 1));
  }
  const { min, step, steps: tickAmount } = grid;
  return { min, max: min + step * tickAmount, tickAmount, decimalsInFloat: 0 };
};

const formatCountTick = (v) =>
  v >= 1000 ? `${(v / 1000).toFixed(1)}k` : Math.round(v);

// ── Events over time — dual-axis area + bars ────────────────────────────────
function EventsLineChart({ eventsData }) {
  const chartRef = useRef(null);
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";

  const axisLabelColor = theme.palette.text.tertiary;
  const gridColor = theme.palette.divider;
  const barColor = alpha(theme.palette.status.info.solid, isDark ? 0.2 : 0.35);
  const areaColor = theme.palette.status.info.solid;
  const legendColor = theme.palette.text.secondary;

  useEffect(() => {
    if (!eventsData?.length || !chartRef.current) return;

    // Buckets are calendar days: parse them as local midnight, not UTC.
    const areaData = eventsData.map((d) => ({
      x: parseISO(d.date).getTime(),
      y: d.errors,
    }));
    // "Traffic" = total attempted = errors + passing (scanner-wide context).
    const trafficData = eventsData.map((d) => ({
      x: parseISO(d.date).getTime(),
      y: (d.errors ?? 0) + (d.passing ?? 0),
    }));

    const options = {
      chart: {
        type: "line",
        height: 180,
        toolbar: { show: false },
        background: "transparent",
        animations: { enabled: false },
        zoom: { enabled: false },
      },
      series: [
        { name: "Errors", type: "area", data: areaData },
        { name: "Traffic", type: "bar", data: trafficData },
      ],
      stroke: { width: [2, 0], curve: "smooth" },
      colors: [areaColor, barColor],
      fill: {
        type: ["gradient", "solid"],
        gradient: {
          shade: "dark",
          type: "vertical",
          shadeIntensity: 0,
          gradientToColors: [areaColor],
          inverseColors: false,
          opacityFrom: isDark ? 0.28 : 0.22,
          opacityTo: 0.02,
          stops: [0, 100],
        },
        opacity: [1, 1],
      },
      plotOptions: { bar: { columnWidth: "90%", borderRadius: 0 } },
      dataLabels: { enabled: false },
      markers: { size: 0 },
      xaxis: {
        type: "datetime",
        axisBorder: { show: false },
        axisTicks: { show: false },
        labels: {
          style: { fontSize: "11px", colors: axisLabelColor },
          formatter: (val) => format(new Date(val), "MMM d"),
          datetimeUTC: false,
        },
        crosshairs: {
          show: true,
          stroke: { color: gridColor, width: 1, dashArray: 3 },
        },
      },
      yaxis: [
        {
          seriesName: "Errors",
          ...integerCountAxis(areaData.map((d) => d.y)),
          title: {
            text: "Errors",
            style: {
              fontSize: "11px",
              color: axisLabelColor,
              fontWeight: 400,
              cssClass: "",
            },
          },
          labels: {
            style: { fontSize: "11px", colors: axisLabelColor },
            formatter: formatCountTick,
          },
        },
        {
          seriesName: "Traffic",
          opposite: true,
          ...integerCountAxis(
            trafficData.map((d) => d.y),
            { fromZero: true },
          ),
          title: {
            text: "Traffic",
            style: {
              fontSize: "11px",
              color: axisLabelColor,
              fontWeight: 400,
              cssClass: "",
            },
          },
          labels: {
            style: { fontSize: "11px", colors: axisLabelColor },
            formatter: formatCountTick,
          },
        },
      ],
      grid: {
        borderColor: gridColor,
        strokeDashArray: 3,
        padding: { top: 0, right: 12, bottom: 0, left: 4 },
        xaxis: { lines: { show: false } },
        yaxis: { lines: { show: true } },
      },
      legend: {
        show: true,
        position: "top",
        horizontalAlign: "right",
        fontSize: "11px",
        labels: { colors: legendColor },
        markers: { width: 8, height: 8, radius: 2 },
        itemMargin: { horizontal: 8 },
      },
      tooltip: {
        shared: true,
        intersect: false,
        theme: isDark ? "dark" : "light",
        x: { formatter: (val) => format(new Date(val), "MMM d, yyyy") },
        y: { formatter: (v) => v?.toLocaleString() },
      },
      states: {
        hover: { filter: { type: "none" } },
        active: { filter: { type: "none" } },
      },
    };

    const chart = new ApexCharts(chartRef.current, options);
    chart.render();
    return () => {
      try {
        chart.destroy();
      } catch {
        /* ignore */
      }
    };
  }, [
    eventsData,
    isDark,
    axisLabelColor,
    gridColor,
    barColor,
    areaColor,
    legendColor,
  ]);

  return (
    <Box sx={{ px: 0.5, pb: 0.5 }}>
      <div ref={chartRef} />
    </Box>
  );
}
EventsLineChart.propTypes = {
  eventsData: PropTypes.array.isRequired,
};

// ── Score trends ─────────────────────────────────────────────────────────────
// Known eval labels get distinctive icons; everything else falls back to the
// generic chart-line icon. `invertDelta` flips the red/green logic for evals
// where a HIGHER score is BAD (hallucination, toxicity, etc).
const SCORE_META = {
  Faithfulness: { icon: "solar:flag-linear", invertDelta: false },
  Relevancy: { icon: "solar:target-linear", invertDelta: false },
  Precision: { icon: "solar:check-circle-linear", invertDelta: false },
  Hallucination: { icon: "solar:brain-linear", invertDelta: true },
};

function ScoreTrends({ scoreTrends }) {
  if (!scoreTrends?.length) {
    return (
      <Typography fontSize="11px" color="text.disabled" sx={{ py: 1 }}>
        No eval scores in the last {TRENDS_WINDOW_DAYS} days.
      </Typography>
    );
  }

  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: `repeat(${Math.min(scoreTrends.length, 4)}, 1fr)`,
        gap: 1.25,
      }}
    >
      {scoreTrends.map((s) => {
        const meta = SCORE_META[s.label] || {
          icon: "solar:graph-up-linear",
          invertDelta: false,
        };
        const hasCurrent = typeof s.current === "number";
        const hasDelta = hasCurrent && typeof s.prev === "number";
        const delta = hasDelta ? s.current - s.prev : 0;
        const isPos = delta > 0;
        const isBad = meta.invertDelta ? isPos : !isPos;
        const deltaColor =
          delta === 0
            ? "text.tertiary"
            : isBad
              ? "status.danger.fg"
              : "status.success.fg";
        const trendIcon = isPos
          ? "solar:graph-up-linear"
          : "solar:graph-down-linear";

        return (
          <Box
            key={s.label}
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "8px",
              p: 1.75,
              bgcolor: "transparent",
              position: "relative",
            }}
          >
            <Stack
              direction="row"
              alignItems="flex-start"
              justifyContent="space-between"
              mb={1.5}
            >
              <Typography
                fontSize="11px"
                color="text.disabled"
                fontWeight={400}
                sx={{ lineHeight: 1.3 }}
                noWrap
                title={s.label}
              >
                {s.label}
              </Typography>
              <Box
                sx={{
                  width: 28,
                  height: 28,
                  borderRadius: "6px",
                  bgcolor: "action.hover",
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  flexShrink: 0,
                }}
              >
                <Iconify
                  icon={meta.icon}
                  width={14}
                  sx={{ color: "text.disabled" }}
                />
              </Box>
            </Stack>

            <Typography
              fontSize="22px"
              fontWeight={600}
              sx={{
                color: "text.primary",
                lineHeight: 1,
                mb: 1.25,
                fontFeatureSettings: "'tnum'",
              }}
            >
              {hasCurrent ? s.current.toFixed(2) : NO_DATA}
            </Typography>

            {hasDelta && (
              <Stack direction="row" alignItems="center" gap={0.4}>
                <Iconify
                  icon={trendIcon}
                  width={11}
                  sx={{ color: deltaColor }}
                />
                <Typography
                  fontSize="11px"
                  fontWeight={600}
                  sx={{ color: deltaColor }}
                >
                  {isPos ? "+" : ""}
                  {Math.abs(delta).toFixed(2)}
                </Typography>
                <Typography
                  fontSize="11px"
                  color="text.disabled"
                  sx={{ ml: 0.25 }}
                >
                  vs prev
                </Typography>
              </Stack>
            )}
          </Box>
        );
      })}
    </Box>
  );
}
ScoreTrends.propTypes = { scoreTrends: PropTypes.array.isRequired };

// ── Activity heatmap ────────────────────────────────────────────────────────
function ActivityHeatmap({ data }) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const days = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  const allValues = data.flat().map((d) => d.value);
  const maxVal = Math.max(...allValues) || 1;

  const getColor = (val) => {
    const norm = val / maxVal;
    if (norm === 0) return theme.palette.action.hover;
    const hot = theme.palette.status.danger.solid;
    if (norm < 0.25) return alpha(hot, isDark ? 0.2 : 0.15);
    if (norm < 0.5) return alpha(hot, isDark ? 0.4 : 0.3);
    if (norm < 0.75) return alpha(hot, isDark ? 0.65 : 0.55);
    return alpha(hot, isDark ? 0.85 : 0.75);
  };

  const hourLabels = Array.from({ length: 24 }, (_, i) =>
    i % 3 === 0 ? `${String(i).padStart(2, "0")}:00` : "",
  );

  return (
    <Box sx={{ overflowX: "auto" }}>
      <Box sx={{ minWidth: 600 }}>
        <Stack direction="row" sx={{ ml: "36px", mb: 0.25 }}>
          {hourLabels.map((label, i) => (
            <Box key={i} sx={{ flex: 1, minWidth: 0 }}>
              {label && (
                <Typography fontSize="11px" color="text.disabled" noWrap>
                  {label}
                </Typography>
              )}
            </Box>
          ))}
        </Stack>

        {data.map((row, dayIdx) => (
          <Stack
            key={dayIdx}
            direction="row"
            alignItems="center"
            gap={0}
            sx={{ mb: 0.25 }}
          >
            <Typography
              fontSize="11px"
              color="text.disabled"
              sx={{ width: 32, flexShrink: 0, textAlign: "right", pr: 0.75 }}
            >
              {days[dayIdx]}
            </Typography>
            {row.map((cell) => (
              <Tooltip
                key={cell.hour}
                title={`${days[cell.day]} ${String(cell.hour).padStart(2, "0")}:00 — ${cell.value} errors`}
                arrow
              >
                <Box
                  sx={{
                    flex: 1,
                    height: 14,
                    bgcolor: getColor(cell.value),
                    borderRadius: "2px",
                    mx: "1px",
                    cursor: "default",
                    transition: "opacity 0.12s",
                    "&:hover": { opacity: 0.75 },
                  }}
                />
              </Tooltip>
            ))}
          </Stack>
        ))}

        <Stack
          direction="row"
          alignItems="center"
          gap={1}
          mt={1}
          sx={{ ml: "36px" }}
        >
          <Typography fontSize="11px" color="text.disabled">
            Low
          </Typography>
          {[0.1, 0.25, 0.5, 0.75, 1.0].map((n) => (
            <Box
              key={n}
              sx={{
                width: 12,
                height: 12,
                borderRadius: "2px",
                bgcolor: getColor(n * maxVal),
              }}
            />
          ))}
          <Typography fontSize="11px" color="text.disabled">
            High
          </Typography>
        </Stack>
      </Box>
    </Box>
  );
}
ActivityHeatmap.propTypes = { data: PropTypes.array.isRequired };

// ── Section card ────────────────────────────────────────────────────────────
function SectionCard({ title, icon, children }) {
  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        overflow: "hidden",
        bgcolor: "background.paper",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        gap={0.75}
        sx={{
          px: 1.75,
          py: 1.25,
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "action.hover",
        }}
      >
        {icon && (
          <Iconify icon={icon} width={14} sx={{ color: "text.disabled" }} />
        )}
        <Typography
          fontSize="11px"
          fontWeight={600}
          color="text.secondary"
          sx={{ textTransform: "none", letterSpacing: 0 }}
        >
          {title}
        </Typography>
      </Stack>
      <Box sx={{ p: 1.75 }}>{children}</Box>
    </Box>
  );
}
SectionCard.propTypes = {
  title: PropTypes.string,
  icon: PropTypes.string,
  children: PropTypes.node,
};

// ── Top metric cards ────────────────────────────────────────────────────────
function MetricCards({ metrics }) {
  return (
    <Box
      sx={{ display: "grid", gridTemplateColumns: "repeat(3, 1fr)", gap: 1 }}
    >
      {metrics.map((m, i) => {
        // "Affected users" treats a drop as good, but for error-rate and
        // eval-score the direction is the same sign convention as for errors:
        // positive delta = red. Eval score is the exception — higher is
        // better. Keep it simple: let backend signs speak, frontend colors.
        const isErrorMetric = m.label !== "Avg eval score";
        const isNeg = isErrorMetric ? m.delta > 0 : m.delta < 0;
        const badgeColor = isNeg ? "status.danger.fg" : "status.success.fg";
        const badgeIcon =
          m.delta > 0 ? "solar:graph-up-linear" : "solar:graph-down-linear";
        return (
          <Box
            key={m.label}
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "8px",
              p: 1.5,
              bgcolor: "transparent",
            }}
          >
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              mb={0.5}
            >
              <Typography fontSize="11px" color="text.disabled">
                {m.label}
              </Typography>
              <Box
                sx={{
                  width: 24,
                  height: 24,
                  borderRadius: "4px",
                  bgcolor: "action.selected",
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                }}
              >
                <Iconify
                  icon={
                    i === 0
                      ? "solar:danger-circle-linear"
                      : i === 1
                        ? "solar:speedometer-middle-linear"
                        : "solar:users-group-rounded-linear"
                  }
                  width={13}
                  sx={{ color: "text.secondary" }}
                />
              </Box>
            </Stack>
            <Typography
              fontSize="18px"
              fontWeight={600}
              sx={{ color: "text.primary", lineHeight: 1.1 }}
            >
              {m.value}
            </Typography>
            {/* "—" means nothing to measure in the window, so there is no delta. */}
            {m.value !== NO_DATA && (
              <Stack direction="row" alignItems="center" gap={0.4} mt={0.5}>
                <Iconify
                  icon={badgeIcon}
                  width={11}
                  sx={{ color: badgeColor }}
                />
                <Typography
                  fontSize="11px"
                  fontWeight={600}
                  sx={{ color: badgeColor }}
                >
                  {m.delta > 0 ? "+" : ""}
                  {typeof m.delta === "number"
                    ? Math.abs(m.delta) < 1
                      ? m.delta.toFixed(2)
                      : m.delta
                    : m.delta}
                  {m.unit}
                </Typography>
                <Typography fontSize="11px" color="text.disabled">
                  vs prev period
                </Typography>
              </Stack>
            )}
          </Box>
        );
      })}
    </Box>
  );
}
MetricCards.propTypes = { metrics: PropTypes.array.isRequired };

// ── Main TrendsTab ──────────────────────────────────────────────────────────
export default function TrendsTab({ error }) {
  const clusterId = error?.cluster_id;
  const shared = useSharedIssue();
  const zoned = useErrorFeedTrends(shared ? null : clusterId, {
    days: TRENDS_WINDOW_DAYS,
    tz: viewerTimeZone(),
  });
  // A browser zone the server refuses must not take the tab down: ask again
  // without it. The response's time_zone then names UTC in the titles.
  const utc = useErrorFeedTrends(shared || !zoned.isError ? null : clusterId, {
    days: TRENDS_WINDOW_DAYS,
  });
  const fetched = zoned.isError ? utc : zoned;
  const data = shared ? shared.trends : fetched.data;
  const isLoading = shared ? false : fetched.isLoading;
  const loadFailed = !shared && fetched.isError && !data;
  useEndErrorFeedTabTimer(isLoading, fetched.isError);

  if (shared && !data) {
    return (
      <Stack alignItems="center" justifyContent="center" sx={{ py: 6 }}>
        <Typography fontSize="11px" color="text.disabled">
          No trend data for this issue.
        </Typography>
      </Stack>
    );
  }

  // A failed request has no data; without this it would spin forever.
  if (loadFailed) {
    return (
      <ErrorState
        role="alert"
        title="Couldn't load trends for this issue"
        onRetry={() => fetched.refetch()}
        sx={{ height: "auto", flexGrow: 0, py: 6 }}
      />
    );
  }

  if (isLoading || !data) {
    return <LoadingScreen compact />;
  }

  const hasHeatmapData = (data.activity_heatmap ?? []).some((row) =>
    row.some((cell) => cell.value > 0),
  );

  return (
    <Stack gap={2}>
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        flexWrap="wrap"
      >
        <Typography fontSize="11px" color="text.disabled">
          Last {TRENDS_WINDOW_DAYS} days
        </Typography>
        {!shared && error?.project_id && (
          <ProjectChangesLink
            projectId={error.project_id}
            origin="error-feed"
          />
        )}
      </Stack>

      {/* Top metrics */}
      {data.metrics?.length > 0 && <MetricCards metrics={data.metrics} />}

      {/* Events over time */}
      {data.events_over_time?.length > 0 && (
        <SectionCard
          title={`Events Over Time (${data.time_zone})`}
          icon="solar:chart-2-linear"
        >
          <EventsLineChart eventsData={data.events_over_time} />
        </SectionCard>
      )}

      {/* Score trends */}
      <SectionCard
        title={`Score Trends (${data.time_zone})`}
        icon="solar:graph-up-linear"
      >
        <ScoreTrends scoreTrends={data.score_trends ?? []} />
      </SectionCard>

      {/* Activity heatmap */}
      {hasHeatmapData && (
        <SectionCard
          title={`Activity Heatmap (errors by hour, last 30 days, ${data.time_zone})`}
          icon="solar:widget-4-linear"
        >
          <ActivityHeatmap data={data.activity_heatmap} />
        </SectionCard>
      )}
    </Stack>
  );
}

TrendsTab.propTypes = {
  error: PropTypes.object,
};
