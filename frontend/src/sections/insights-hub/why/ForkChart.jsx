import React from "react";
import PropTypes from "prop-types";
import ReactApexChart from "react-apexcharts";
import { Box, Stack, Tooltip, Typography, useTheme } from "@mui/material";
import { chartAxisColors } from "src/theme/data-colors";
import {
  changeOf,
  comparisonFor,
  eventById,
  formatAmount,
  formatValue,
  formatWhen,
  leadEventId,
  timeOf,
  unitOf,
} from "./whyApi";

// The hero chart. The metric over the window; from where it started to move,
// the change that leads forks off as two levels on the same days: the
// sessions that had it and the sessions that did not, each with a faint band
// for its likely range. A faint band under the plot marks the change's
// rollout, from its first hour to the hour it reached its peak share. With
// nothing that moved, the line sits in its normal range instead.
//
// The two levels are the two groups' averages over the comparison window
// (from 3 days before the change to 7 days after the onset): the snapshot
// holds no per-hour split, so they are drawn flat from the onset to the end
// of that window.
//
// The series names reach ApexCharts' tooltip, which can write them as HTML,
// so they are fixed words. The change's own label (text from ingested spans)
// is shown only in the React legend under the chart.

const isNumber = (value) => typeof value === "number" && Number.isFinite(value);

const HOUR_MS = 60 * 60 * 1000;
// How long after the onset the backend compares the two groups.
export const COMPARE_AFTER_MS = 7 * 24 * HOUR_MS;
// The backend keeps a change only once it reaches this share of an hour.
const MIN_SHARE = 0.05;
// The rollout is reached at the first hour this close to its peak share.
const REACHED = 0.9;

const LEAD_NAME = "This change";
const OTHERS = { prompt: "Other versions", model: "Other models" };

/**
 * The rollout band from the change's hourly ramp, or null: from its first
 * hour to the first hour at or near its peak share, labelled with the peak.
 * The ramp runs to the window's end with 0 for hours without the change, so
 * a rolled-back change ends at 0; the peak is read up to `until` only.
 */
export function rolloutOf(ramp, until, last) {
  const hours = (Array.isArray(ramp) ? ramp : [])
    .map((r) => ({ t: timeOf(r?.t), share: r?.share }))
    .filter((r) => r.t !== null && isNumber(r.share))
    .sort((a, b) => a.t - b.t);
  const compared = hours.filter((r) => r.t <= until);
  if (!compared.length) return null;
  const peak = Math.max(...compared.map((r) => r.share));
  if (peak < MIN_SHARE) return null;
  const reached = compared.find((r) => r.share >= peak * REACHED);
  const from = compared[0].t;
  // A change at its peak in its first hour still gets that hour's width.
  const to = Math.min(Math.max(reached.t, from + HOUR_MS), last);
  if (to <= from) return null;
  return { from, to, share: peak };
}

/**
 * What the chart draws, from the snapshot, or null with no points:
 * `{ series, forkLines, onset, rollout, band }`. Every series is
 * `{ name, type: "line" | "rangeArea", role, data }`; `role` names what it
 * is (overall, with, without, withRange, withoutRange, normal).
 */
export function forkChartModel(result) {
  const points = (Array.isArray(result?.series?.points)
    ? result.series.points
    : []
  )
    .map((p) => ({ x: timeOf(p?.t), y: p?.value }))
    .filter((p) => p.x !== null && isNumber(p.y))
    .sort((a, b) => a.x - b.x);
  if (!points.length) return null;
  const last = points[points.length - 1].x;
  // Ranges are drawn first, under the lines (ApexCharts' range combos also
  // expect them first).
  const ranges = [];
  const lines = [
    { name: "Overall", type: "line", role: "overall", data: points },
  ];
  const forkLines = [];
  const change = changeOf(result);
  const onset = change ? timeOf(result.change.onset.t) : null;
  const leadId = leadEventId(result);
  const event = eventById(result, leadId);
  const cmp = comparisonFor(result, leadId);
  // The levels end where the comparison ended, not at the series' end.
  const compareEnd =
    onset === null ? null : Math.min(last, onset + COMPARE_AFTER_MS);
  if (onset !== null && cmp && last > onset) {
    const span = (value) => [
      { x: onset, y: value },
      { x: compareEnd, y: value },
    ];
    const rangeOf = (value, ci) => [
      { x: onset, y: [value - ci, value + ci] },
      { x: compareEnd, y: [value - ci, value + ci] },
    ];
    // The legend's name; the chart's series take the fixed LEAD_NAME.
    const name = event?.label || LEAD_NAME;
    const other = OTHERS[event?.kind] ?? "The rest";
    lines.push({
      name: LEAD_NAME,
      type: "line",
      role: "with",
      data: span(cmp.withValue),
    });
    lines.push({
      name: other,
      type: "line",
      role: "without",
      data: span(cmp.withoutValue),
    });
    if (cmp.withCi !== null) {
      ranges.push({
        name: `${LEAD_NAME} range`,
        type: "rangeArea",
        role: "withRange",
        data: rangeOf(cmp.withValue, cmp.withCi),
      });
    }
    if (cmp.withoutCi !== null) {
      ranges.push({
        name: `${other} range`,
        type: "rangeArea",
        role: "withoutRange",
        data: rangeOf(cmp.withoutValue, cmp.withoutCi),
      });
    }
    forkLines.push(
      { role: "with", name, value: cmp.withValue, ci: cmp.withCi },
      {
        role: "without",
        name: other,
        value: cmp.withoutValue,
        ci: cmp.withoutCi,
      },
    );
  }
  let band = null;
  const normal = result?.change?.normal_band;
  if (!change && isNumber(normal?.lo) && isNumber(normal?.hi)) {
    band = { lo: normal.lo, hi: normal.hi };
    ranges.push({
      name: "Normal range",
      type: "rangeArea",
      role: "normal",
      data: points.map((p) => ({ x: p.x, y: [normal.lo, normal.hi] })),
    });
  }
  // The rollout: from the change's first hour to where it peaked.
  const rollout = forkLines.length
    ? rolloutOf(event?.ramp, compareEnd, last)
    : null;
  return { series: [...ranges, ...lines], forkLines, onset, rollout, band };
}

/** The tooltip's time, "Nov 24, 22:00 UTC", or "" for one that is not. */
export function tooltipWhen(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : formatWhen(date.toISOString());
}

// One colour per role: the change that leads is the only coloured line.
function roleColor(theme, role, worse) {
  const hot =
    worse === false
      ? theme.palette.status.success.solid
      : worse === true
        ? theme.palette.status.danger.solid
        : theme.palette.text.primary;
  if (role === "with" || role === "withRange") return hot;
  if (role === "without" || role === "withoutRange") {
    return theme.palette.text.secondary;
  }
  if (role === "normal") return theme.palette.text.tertiary;
  return theme.palette.text.disabled;
}

export default function ForkChart({ result, worse = null, height = 220 }) {
  const theme = useTheme();
  const model = forkChartModel(result);
  if (!model) return null;
  const unit = unitOf(result);
  const axis = chartAxisColors(theme);
  const ranges = model.series.some((s) => s.type === "rangeArea");
  const options = {
    chart: {
      type: ranges ? "rangeArea" : "line",
      fontFamily: theme.typography.fontFamily,
      foreColor: axis.foreColor,
      animations: { enabled: false },
      toolbar: { show: false },
      zoom: { enabled: false },
      background: "transparent",
    },
    theme: { mode: theme.palette.mode },
    colors: model.series.map((s) => roleColor(theme, s.role, worse)),
    stroke: {
      curve: "straight",
      width: model.series.map((s) =>
        s.type === "rangeArea" ? 0 : s.role === "overall" ? 1.5 : 2,
      ),
      dashArray: model.series.map((s) => (s.role === "without" ? 4 : 0)),
    },
    // The ranges are the line's colour at 8%; the normal range a little more.
    fill: {
      opacity: model.series.map((s) =>
        s.role === "normal" ? 0.14 : s.type === "rangeArea" ? 0.08 : 1,
      ),
    },
    markers: { size: 0 },
    dataLabels: { enabled: false },
    legend: { show: false },
    grid: { borderColor: axis.gridColor, strokeDashArray: 3 },
    xaxis: {
      type: "datetime",
      labels: { datetimeUTC: true },
      axisBorder: { show: false },
      axisTicks: { show: false },
      tooltip: { enabled: false },
    },
    yaxis: {
      tickAmount: 4,
      labels: { formatter: (value) => formatValue(value, unit) },
    },
    tooltip: {
      shared: true,
      intersect: false,
      // The page's own UTC format: ApexCharts' date tokens have no escape
      // for the "UTC" suffix.
      x: { formatter: tooltipWhen },
      y: { formatter: (value) => formatValue(value, unit) },
    },
    annotations: {
      xaxis: [
        ...(model.onset !== null
          ? [
              {
                x: model.onset,
                borderColor: theme.palette.text.secondary,
                strokeDashArray: 3,
              },
            ]
          : []),
        ...(model.rollout
          ? [
              {
                x: model.rollout.from,
                x2: model.rollout.to,
                fillColor: theme.palette.text.disabled,
                opacity: 0.08,
                borderColor: "transparent",
                label: {
                  text: `${Math.round(model.rollout.share * 100)}% rolled out`,
                  position: "bottom",
                  orientation: "horizontal",
                  borderWidth: 0,
                  style: {
                    color: theme.palette.text.tertiary,
                    background: "transparent",
                    fontSize: "11px",
                  },
                },
              },
            ]
          : []),
      ],
    },
  };
  return (
    <Box>
      <Box
        role="img"
        aria-label="The number over time, with the change that leads"
        sx={{ mx: -1, minWidth: 0 }}
      >
        <ReactApexChart
          type={options.chart.type}
          height={height}
          options={options}
          series={model.series.map(({ name, type, data }) => ({
            name,
            type,
            data,
          }))}
        />
      </Box>
      {model.forkLines.length > 0 && (
        <Stack
          direction="row"
          flexWrap="wrap"
          sx={{ columnGap: 2, rowGap: 0.5, pl: 5 }}
          data-testid="why-fork-legend"
        >
          {model.forkLines.map((line) => (
            <Stack
              key={line.role}
              direction="row"
              alignItems="center"
              gap={0.75}
            >
              <Box
                aria-hidden
                sx={{
                  width: 12,
                  height: 2,
                  bgcolor: roleColor(theme, line.role, worse),
                }}
              />
              <Typography variant="s1" sx={{ color: "text.secondary" }}>
                {line.name}
              </Typography>
              <Tooltip
                title={
                  line.ci !== null
                    ? `${formatValue(line.value, unit)} ± ${formatAmount(line.ci, unit)}`
                    : ""
                }
                disableHoverListener={line.ci === null}
                arrow
              >
                <Typography
                  variant="s1"
                  sx={{
                    fontWeight: 600,
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {formatValue(line.value, unit)}
                </Typography>
              </Tooltip>
            </Stack>
          ))}
        </Stack>
      )}
    </Box>
  );
}

ForkChart.propTypes = {
  /** The explanation's snapshot (`result`). */
  result: PropTypes.object,
  /** true for a change for the worse, false for the better, null if neither. */
  worse: PropTypes.bool,
  height: PropTypes.number,
};
