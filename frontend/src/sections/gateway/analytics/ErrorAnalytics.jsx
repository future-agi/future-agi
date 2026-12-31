/* eslint-disable react/prop-types */
import React, { useState, useMemo, useCallback } from "react";
import { visuallyHidden } from "@mui/utils";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import Chart from "react-apexcharts";
import { useAnalyticsErrors } from "./hooks/useAnalyticsErrors";
import { REQUEST_DIMENSION_OPTIONS } from "../constants/requestTags";
import { GatewayGrid } from "../components/frame";
import StackedRowCards from "../components/StackedRowCards";
import useCardLayout from "../components/useCardLayout";
import EventTime from "../components/EventTime";
import ChartPanel, { AnalyticsQueryState } from "./ChartPanel";
import { buildLogsDrilldown } from "./logsDrilldown";
import { unstoredGroupNote } from "./unstoredNote";
import Link from "@mui/material/Link";
import GroupByToggle from "./GroupByToggle";
import { EMPTY, formatPercent } from "../utils/formatters";
import { isolatedPointMarkers } from "../utils/chartMarkers";
import { countAxisLabel } from "./axisLabels";
import {
  UTC_DAYS_NOTE,
  bucketTime,
  localTimeAxis,
  localTimeTooltip,
} from "../utils/timeZone";
import { monoSeriesColors } from "src/theme/data-colors";
import { TOP_SERIES, colorsForNames } from "./seriesColors";
import { barValueOptions } from "./barLabels";
import { categoryLabel } from "../logs/enforcement";
import { escapedTooltip } from "src/components/charts/chartTextOptions";

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const GROUP_BY_OPTIONS = [
  { value: "status_code", label: "Status code" },
  // Who stopped the request: your budget, your gateway's rate limit, the
  // provider, or a denied tool call (the logs' error_category).
  { value: "error_category", label: "Category" },
  ...REQUEST_DIMENSION_OPTIONS,
];

// Errors stored without a category (before it was recorded, or any other
// error) are their own bucket, never read as one of the four.
const NO_CATEGORY = "No category";

// The API's name for a bucket of errors stored without a category
// (agentcc analytics UNKNOWN_GROUP).
const API_UNKNOWN_GROUP = "unknown";

// A bucket's name on screen: a category in words, an unrecorded one as
// "No category" and any other value as recorded; other groupings as before.
function groupLabel(groupBy, name) {
  if (groupBy === "error_category") {
    if (name == null || name === "" || name === API_UNKNOWN_GROUP)
      return NO_CATEGORY;
    return categoryLabel(name) || String(name);
  }
  return name || "Unknown";
}

const TOP_N = TOP_SERIES;

const formatRate = (value) => (value == null ? "0%" : formatPercent(value));

function Clipped({ value }) {
  return (
    <Box
      component="span"
      title={value || undefined}
      sx={{
        display: "block",
        overflow: "hidden",
        textOverflow: "ellipsis",
        whiteSpace: "nowrap",
      }}
    >
      {value || EMPTY}
    </Box>
  );
}

// A group's name wraps and is never cut: "Budget limit" stays whole.
function GroupName({ value }) {
  return (
    <Box
      component="span"
      title={value || undefined}
      sx={{ display: "block", whiteSpace: "normal", overflowWrap: "anywhere" }}
    >
      {value || EMPTY}
    </Box>
  );
}

// Each minimum holds its header: the label, 32 px of padding, the 24 px menu
// button and, sortable, the 24 px sort arrow (analytics/__tests__).
const groupColumn = (groupBy) => ({
  field: "name",
  headerName: "Group",
  minWidth: 124,
  flex: 0.8,
  wrapText: true,
  autoHeight: true,
  cellRenderer: ({ value }) => <GroupName value={groupLabel(groupBy, value)} />,
});

const TOP_ERROR_COLUMNS = [
  {
    field: "error_count",
    headerName: "Errors",
    minWidth: 122,
    flex: 0.5,
    sort: "desc",
    valueFormatter: ({ value }) => Number(value ?? 0).toLocaleString(),
  },
  {
    field: "percentage_of_errors",
    headerName: "Share",
    minWidth: 120,
    flex: 0.5,
    valueFormatter: ({ value }) => formatRate(value),
  },
  {
    field: "error_rate",
    headerName: "Error rate",
    minWidth: 144,
    flex: 0.5,
    valueFormatter: ({ value }) => formatRate(value),
  },
  {
    field: "last_seen",
    headerName: "Last seen",
    minWidth: 170,
    flex: 0.8,
    cellRenderer: ({ value }) => <EventTime value={value} />,
  },
  {
    field: "sample_error_message",
    headerName: "Sample message",
    minWidth: 240,
    flex: 2,
    sortable: false,
    cellRenderer: ({ value }) => <Clipped value={value} />,
  },
];

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Chart option builders
// ---------------------------------------------------------------------------

function buildErrorTrendOptions(theme, time, series) {
  const colors = [theme.palette.error.main];
  return {
    chart: {
      type: "area",
      toolbar: { show: false },
      zoom: { enabled: false },
      fontFamily: theme.typography.fontFamily,
    },
    colors,
    markers: isolatedPointMarkers(
      series,
      colors,
      theme.palette.background.paper,
    ),
    dataLabels: { enabled: false },
    stroke: { curve: "smooth", width: 2 },
    fill: { type: "solid", opacity: 0.15 },
    xaxis: localTimeAxis({
      color: theme.palette.text.secondary,
      fontSize: "11px",
      utc: time.utc,
    }),
    yaxis: {
      min: 0,
      labels: {
        style: { colors: theme.palette.text.secondary, fontSize: "11px" },
        formatter: (val) => formatPercent(val),
      },
      title: {
        text: "Error Rate (%)",
        style: {
          color: theme.palette.text.secondary,
          fontSize: "11px",
          fontWeight: 500,
        },
      },
    },
    tooltip: {
      theme: theme.palette.mode,
      x: localTimeTooltip(time),
      y: { formatter: (val) => formatPercent(val, 2) },
    },
    grid: {
      borderColor: theme.palette.divider,
      strokeDashArray: 3,
    },
    legend: { show: false },
    responsive: [
      {
        breakpoint: 600,
        options: { chart: { height: 260 } },
      },
    ],
  };
}

function buildBreakdownBarOptions(theme, categories) {
  // Each count past its bar's end (barLabels.js).
  const values = barValueOptions(
    theme,
    (val) => val?.toLocaleString("en-US") ?? "0",
  );
  // One gateway series hue per group (seriesColors.js), highest first.
  return {
    chart: {
      type: "bar",
      stacked: values.stacked,
      toolbar: { show: false },
      fontFamily: theme.typography.fontFamily,
    },
    colors: colorsForNames(theme, categories, monoSeriesColors(theme)),
    plotOptions: {
      bar: {
        horizontal: true,
        borderRadius: 4,
        barHeight: "55%",
        distributed: true,
        dataLabels: { total: values.total },
      },
    },
    dataLabels: values.dataLabels,
    xaxis: {
      categories,
      labels: {
        style: { colors: theme.palette.text.secondary, fontSize: "11px" },
        formatter: (val) => countAxisLabel(val),
      },
    },
    yaxis: {
      labels: {
        style: { colors: theme.palette.text.primary, fontSize: "11px" },
        // Wide enough for the longest category name, "Rate limited by your
        // gateway", so no axis label ends in an ellipsis.
        maxWidth: 220,
      },
    },
    tooltip: {
      theme: theme.palette.mode,
      x: escapedTooltip.x,
      y: { formatter: (val) => (val != null ? val.toLocaleString() : "0") },
    },
    grid: {
      borderColor: theme.palette.divider,
      strokeDashArray: 3,
      xaxis: { lines: { show: true } },
      yaxis: { lines: { show: false } },
      padding: values.gridPadding,
    },
    legend: { show: false },
    responsive: [
      {
        breakpoint: 600,
        options: { chart: { height: 280 } },
      },
    ],
  };
}

// ---------------------------------------------------------------------------
// Series builders
// ---------------------------------------------------------------------------

function buildErrorTrendSeries(errorTimeseries) {
  if (!errorTimeseries?.length) return [];
  return [
    {
      name: "Error Rate",
      data: errorTimeseries.map((point) => ({
        x: new Date(point.bucket).getTime(),
        y: point.error_rate ?? 0,
      })),
    },
  ];
}

// ---------------------------------------------------------------------------
// Main component
// ---------------------------------------------------------------------------

const ErrorAnalytics = ({
  start,
  end,
  granularity,
  gatewayId,
  groupBy: controlledGroupBy,
  onGroupByChange,
}) => {
  const theme = useTheme();
  const stacked = useCardLayout();
  const [localGroupBy, setLocalGroupBy] = useState("status_code");
  const groupBy = controlledGroupBy ?? localGroupBy;
  const setGroupBy = onGroupByChange || setLocalGroupBy;

  const { data, isLoading, error, refetch, isFetching, isPlaceholderData } =
    useAnalyticsErrors({
      start,
      end,
      granularity,
      groupBy,
      topN: TOP_N,
      gatewayId,
    });

  const breakdown = useMemo(() => data?.breakdown || [], [data?.breakdown]);
  const errorTimeseries = useMemo(
    () => data?.error_timeseries || [],
    [data?.error_timeseries],
  );

  // The API fills a range without errors with zero buckets. A few errors in
  // many requests can round to a rate of 0, so the counts decide.
  const hasErrors = errorTimeseries.some(
    (point) => Number(point.error_count) > 0 || Number(point.error_rate) > 0,
  );

  // Error trend series
  const trendSeries = useMemo(
    () => buildErrorTrendSeries(errorTimeseries),
    [errorTimeseries],
  );
  // Day buckets read in the zone the API cut them in.
  const { day, utc } = bucketTime(granularity, data);
  const trendOptions = useMemo(
    () => buildErrorTrendOptions(theme, { day, utc }, trendSeries),
    [theme, day, utc, trendSeries],
  );

  // Breakdown bar series
  const barCategories = useMemo(
    () => breakdown.map((item) => groupLabel(groupBy, item.name)),
    [breakdown, groupBy],
  );
  const barSeries = useMemo(
    () => [
      {
        name: "Errors",
        data: breakdown.map((item) => item.error_count ?? 0),
      },
    ],
    [breakdown],
  );
  const barOptions = useMemo(
    () => buildBreakdownBarOptions(theme, barCategories),
    [theme, barCategories],
  );

  const requestsLink = useCallback(
    (row) => {
      const link = buildLogsDrilldown({
        start,
        end,
        gatewayId,
        dimensions: { [groupBy]: row?.name },
        isError: true,
      });
      if (!link.href) return null;
      const label = link.scoped ? "View requests" : "View range";
      return (
        <Link
          color="text.link"
          href={link.href}
          aria-label={`${label} for ${groupLabel(groupBy, row?.name)}`}
          title={
            link.scoped
              ? "Open matching errors in Logs"
              : "This group cannot be filtered exactly. Open all errors in this time range."
          }
          underline="hover"
        >
          {label}
        </Link>
      );
    },
    [start, end, gatewayId, groupBy],
  );

  const columns = useMemo(
    () => [
      groupColumn(groupBy),
      ...TOP_ERROR_COLUMNS,
      {
        colId: "requests",
        headerName: "",
        minWidth: 180,
        width: 180,
        sortable: false,
        suppressHeaderMenuButton: true,
        cellRenderer: ({ data: row }) => requestsLink(row),
      },
    ],
    [requestsLink, groupBy],
  );

  const handleGroupByChange = (_event, newValue) => {
    if (newValue !== null) {
      setGroupBy(newValue);
    }
  };
  const note =
    isLoading || isPlaceholderData
      ? null
      : unstoredGroupNote({
          count: data?.unstored_errors,
          noun: "error",
          groupBy,
          // Only the groups with the most errors are listed.
          groupName: breakdown.some((item) => item.name === API_UNKNOWN_GROUP)
            ? groupLabel(groupBy, API_UNKNOWN_GROUP)
            : null,
        });

  return (
    <AnalyticsQueryState
      title="Errors"
      error={error}
      hasData={data != null && !isPlaceholderData}
      isFetching={isFetching}
      onRetry={() => refetch()}
    >
      {(isFetching || isPlaceholderData) && (
        // Read out, not shown: the panel's figures say it is loading.
        <Box role="status" sx={visuallyHidden}>
          Updating errors…
        </Box>
      )}
      <Box
        sx={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          gap: 2,
        }}
      >
        {data != null && !isPlaceholderData && (
          <Typography
            typography="s1"
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            {`${(data?.total_errors ?? 0).toLocaleString()} errors`}
            <Box component="span" sx={{ color: "text.secondary" }}>
              {` in ${(data?.total_requests ?? 0).toLocaleString()} requests (${formatRate(data?.overall_error_rate)})`}
            </Box>
          </Typography>
        )}
        <Box sx={{ ml: { sm: "auto" } }}>
          <GroupByToggle
            value={groupBy}
            options={GROUP_BY_OPTIONS}
            onChange={(next) => handleGroupByChange(null, next)}
          />
        </Box>
      </Box>

      {note && (
        <Typography typography="s2" color="text.secondary">
          {note}
        </Typography>
      )}

      <Box
        sx={{
          display: "grid",
          gap: 1.5,
          gridTemplateColumns: { xs: "1fr", md: "7fr 5fr" },
        }}
      >
        <ChartPanel
          title="Error rate over time"
          caption={utc ? UTC_DAYS_NOTE : undefined}
          loading={isLoading || isPlaceholderData}
          empty={!hasErrors}
          emptyText="No errors in this range."
        >
          <Chart
            type="area"
            height={280}
            options={trendOptions}
            series={trendSeries}
          />
        </ChartPanel>
        <ChartPanel
          title="Errors by group"
          loading={isLoading || isPlaceholderData}
          empty={breakdown.length === 0}
          emptyText="No errors in this range."
        >
          <Chart
            type="bar"
            height={Math.max(280, breakdown.length * 34)}
            options={barOptions}
            series={barSeries}
          />
        </ChartPanel>
      </Box>

      <ChartPanel
        title="Top errors"
        loading={isLoading || isPlaceholderData}
        height={200}
        bare
      >
        {stacked && breakdown.length > 0 ? (
          <StackedRowCards
            aria-label="Top errors"
            rows={breakdown}
            getId={(row) => String(row.name)}
            renderTitle={(row) => groupLabel(groupBy, row.name)}
            renderMeta={(row) => [
              `Errors ${Number(row.error_count ?? 0).toLocaleString()} · Share ${formatRate(row.percentage_of_errors)}`,
              `Error rate ${formatRate(row.error_rate)}`,
              <span key="seen">
                Last seen <EventTime value={row.last_seen} />
              </span>,
              row.sample_error_message,
              requestsLink(row),
            ]}
          />
        ) : (
          <GatewayGrid
            rowData={breakdown}
            columnDefs={columns}
            stateKey="gateway-analytics-errors"
            getRowId={(params) => String(params.data.name)}
            domLayout="autoHeight"
            height="auto"
            emptyState={{
              icon: "inbox",
              title: "No errors in this range",
              description: "Requests that failed or were blocked show up here.",
            }}
          />
        )}
      </ChartPanel>
    </AnalyticsQueryState>
  );
};

ErrorAnalytics.propTypes = {
  groupBy: PropTypes.string,
  onGroupByChange: PropTypes.func,
  granularity: PropTypes.oneOf(["minute", "hour", "day"]),
  start: PropTypes.string,
  end: PropTypes.string,
  gatewayId: PropTypes.string,
};

export default ErrorAnalytics;
