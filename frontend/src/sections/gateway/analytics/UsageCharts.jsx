import React, { useState, useMemo } from "react";
import { visuallyHidden } from "@mui/utils";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import Chart from "react-apexcharts";
import { useAnalyticsUsage } from "./hooks/useAnalyticsUsage";
import { monoSeriesColors } from "src/theme/data-colors";
import { REQUEST_DIMENSION_OPTIONS } from "../constants/requestTags";
import ChartPanel, { AnalyticsQueryState } from "./ChartPanel";
import { countAxisLabel } from "./axisLabels";
import GroupByToggle from "./GroupByToggle";
import {
  UTC_DAYS_NOTE,
  bucketTime,
  localTimeAxis,
  localTimeTooltip,
} from "../utils/timeZone";
import { hasPositivePoint, isolatedPointMarkers } from "../utils/chartMarkers";
import { groupedColors, groupedSeries, topGroups } from "./seriesColors";
import {
  escapedLegendFormatter,
  escapedTooltip,
} from "src/components/charts/chartTextOptions";

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const GROUP_BY_OPTIONS = [
  { value: "", label: "None" },
  ...REQUEST_DIMENSION_OPTIONS,
];

// ---------------------------------------------------------------------------
// Chart option builders
// ---------------------------------------------------------------------------

function buildRequestChartOptions(theme, time, colors, series) {
  return {
    chart: {
      type: "area",
      animations: { enabled: false },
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
      tickAmount: 5,
      forceNiceScale: true,
      labels: {
        style: { colors: theme.palette.text.secondary, fontSize: "11px" },
        formatter: (val) => countAxisLabel(val),
      },
    },
    tooltip: {
      ...escapedTooltip,
      theme: theme.palette.mode,
      x: localTimeTooltip(time),
      y: {
        ...escapedTooltip.y,
        formatter: (val) => (val != null ? val.toLocaleString() : "0"),
      },
    },
    grid: {
      borderColor: theme.palette.divider,
      strokeDashArray: 3,
    },
    legend: {
      position: "top",
      horizontalAlign: "left",
      labels: { colors: theme.palette.text.secondary },
      formatter: escapedLegendFormatter,
    },
    responsive: [
      {
        breakpoint: 600,
        options: { chart: { height: 260 }, legend: { position: "bottom" } },
      },
    ],
  };
}

function buildTokenChartOptions(theme, time, groupColors, series) {
  // Grouped: the groups' shades. Else input and output tokens in the
  // analytics palette's first two shades.
  const colors = groupColors || monoSeriesColors(theme);
  return {
    chart: {
      type: "area",
      stacked: true,
      animations: { enabled: false },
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
      tickAmount: 5,
      forceNiceScale: true,
      labels: {
        style: { colors: theme.palette.text.secondary, fontSize: "11px" },
        formatter: (val) => countAxisLabel(val),
      },
    },
    tooltip: {
      ...escapedTooltip,
      theme: theme.palette.mode,
      x: localTimeTooltip(time),
      y: {
        ...escapedTooltip.y,
        formatter: (val) => (val != null ? val.toLocaleString() : "0"),
      },
    },
    grid: {
      borderColor: theme.palette.divider,
      strokeDashArray: 3,
    },
    legend: {
      position: "top",
      horizontalAlign: "left",
      labels: { colors: theme.palette.text.secondary },
      formatter: escapedLegendFormatter,
    },
    responsive: [
      {
        breakpoint: 600,
        options: { chart: { height: 260 }, legend: { position: "bottom" } },
      },
    ],
  };
}

// ---------------------------------------------------------------------------
// Series builders
// ---------------------------------------------------------------------------

function buildUngroupedRequestSeries(series) {
  if (!series?.length) return [];
  return [
    {
      name: "Requests",
      data: series.map((point) => ({
        x: new Date(point.bucket).getTime(),
        y: point.request_count ?? 0,
      })),
    },
  ];
}

function buildUngroupedTokenSeries(series) {
  if (!series?.length) return [];
  return [
    {
      name: "Input tokens",
      data: series.map((point) => ({
        x: new Date(point.bucket).getTime(),
        y: point.input_tokens ?? point.total_tokens ?? 0,
      })),
    },
    {
      name: "Output tokens",
      data: series.map((point) => ({
        x: new Date(point.bucket).getTime(),
        y: point.output_tokens ?? 0,
      })),
    },
  ];
}

// ---------------------------------------------------------------------------
// Main component
// ---------------------------------------------------------------------------

const UsageCharts = ({
  start,
  end,
  granularity,
  gatewayId,
  groupBy: controlledGroupBy,
  onGroupByChange,
}) => {
  const theme = useTheme();
  const [localGroupBy, setLocalGroupBy] = useState("");
  const groupBy = controlledGroupBy ?? localGroupBy;
  const setGroupBy = onGroupByChange || setLocalGroupBy;

  const { data, isLoading, error, refetch, isFetching, isPlaceholderData } =
    useAnalyticsUsage({
      start,
      end,
      granularity,
      groupBy: groupBy || undefined,
      gatewayId,
    });

  const isGrouped = Boolean(groupBy) && Boolean(data?.groups);

  // Both charts draw the same groups (the top 8 by requests, then Other), so
  // a group keeps one colour across them: the analytics palette's purple
  // shades (theme/data-colors.js), Other in grey.
  const groups = useMemo(
    () =>
      isGrouped ? topGroups(data.groups, (point) => point.request_count) : null,
    [data, isGrouped],
  );
  const groupColors = useMemo(
    () =>
      groups ? groupedColors(theme, groups, monoSeriesColors(theme)) : null,
    [theme, groups],
  );

  const requestSeries = useMemo(() => {
    if (!data) return [];
    return groups
      ? groupedSeries(data.groups, groups, (point) => point.request_count)
      : buildUngroupedRequestSeries(data.series);
  }, [data, groups]);

  const tokenSeries = useMemo(() => {
    if (!data) return [];
    // A group's total tokens; ungrouped, input and output.
    return groups
      ? groupedSeries(data.groups, groups, (point) => point.total_tokens)
      : buildUngroupedTokenSeries(data.series);
  }, [data, groups]);

  // Day buckets read in the zone the API cut them in.
  const { day, utc } = bucketTime(granularity, data);
  const time = useMemo(() => ({ day, utc }), [day, utc]);
  const caption = utc ? UTC_DAYS_NOTE : undefined;

  const requestChartOptions = useMemo(
    () =>
      buildRequestChartOptions(
        theme,
        time,
        groupColors || monoSeriesColors(theme),
        requestSeries,
      ),
    [theme, time, groupColors, requestSeries],
  );

  const tokenChartOptions = useMemo(
    () => buildTokenChartOptions(theme, time, groupColors, tokenSeries),
    [theme, time, groupColors, tokenSeries],
  );

  // The API fills a range without traffic with zero buckets.
  const hasRequests = hasPositivePoint(requestSeries);
  const hasTokens = hasPositivePoint(tokenSeries);

  const handleGroupByChange = (_event, newValue) => {
    if (newValue !== null) {
      setGroupBy(newValue);
    }
  };

  return (
    <AnalyticsQueryState
      title="Usage"
      error={error}
      hasData={data != null && !isPlaceholderData}
      isFetching={isFetching}
      onRetry={() => refetch()}
    >
      {(isFetching || isPlaceholderData) && (
        // Read out, not shown: the panel's figures say it is loading.
        <Box role="status" sx={visuallyHidden}>
          Updating usage…
        </Box>
      )}
      <GroupByToggle
        value={groupBy}
        options={GROUP_BY_OPTIONS}
        onChange={(next) => handleGroupByChange(null, next)}
      />
      <Box
        sx={{
          display: "grid",
          gap: 1.5,
          gridTemplateColumns: { xs: "1fr", md: "1fr 1fr" },
        }}
      >
        <ChartPanel
          title="Requests over time"
          caption={caption}
          loading={isLoading || isPlaceholderData}
          empty={!hasRequests}
        >
          <Chart
            type="area"
            height={280}
            options={requestChartOptions}
            series={requestSeries}
          />
        </ChartPanel>
        <ChartPanel
          title="Tokens over time"
          caption={caption}
          loading={isLoading || isPlaceholderData}
          empty={!hasTokens}
          emptyText={hasRequests ? "No tokens in this range." : undefined}
        >
          <Chart
            type="area"
            height={280}
            options={tokenChartOptions}
            series={tokenSeries}
          />
        </ChartPanel>
      </Box>
    </AnalyticsQueryState>
  );
};

UsageCharts.propTypes = {
  groupBy: PropTypes.string,
  onGroupByChange: PropTypes.func,
  granularity: PropTypes.oneOf(["minute", "hour", "day"]),
  start: PropTypes.string,
  end: PropTypes.string,
  gatewayId: PropTypes.string,
};

export default UsageCharts;
