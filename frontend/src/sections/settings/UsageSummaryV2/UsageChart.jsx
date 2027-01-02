/**
 * Usage time-series chart — one bar of usage for a selected dimension per day,
 * or per month over a range. Free allowances are monthly, so no line is drawn
 * for them.
 */

import { useMemo } from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import { useTheme } from "@mui/material/styles";
import { Box, Typography, Skeleton, Stack } from "@mui/material";
import ApexChart from "react-apexcharts";

import LoadFailedState from "src/components/load-failed-state";
import { chartAxisColors, seriesColor } from "src/theme/data-colors";
import axios, { endpoints } from "src/utils/axios";
import { usageBars } from "./usage-chart-bars";
import { formatUsageUnit } from "./usage-units";

UsageChart.propTypes = {
  dimension: PropTypes.string.isRequired,
  period: PropTypes.string,
  periodEnd: PropTypes.string,
  displayUnit: PropTypes.string,
};

export default function UsageChart({
  dimension,
  period,
  periodEnd,
  displayUnit,
}) {
  const theme = useTheme();

  const {
    data: seriesData,
    isLoading,
    isError,
    refetch,
    isRefetching,
  } = useQuery({
    queryKey: ["v2-usage-time-series", dimension, period, periodEnd],
    queryFn: () =>
      axios.get(endpoints.settings.v2.usageTimeSeries, {
        params: {
          dimension,
          period,
          ...(periodEnd ? { period_end: periodEnd } : {}),
        },
      }),
    select: (res) => res.data?.result?.series || [],
    enabled: !!dimension,
    meta: { errorHandled: true },
  });

  const bars = useMemo(
    () => usageBars(seriesData, { period, periodEnd }),
    [seriesData, period, periodEnd],
  );
  const maxUsage = Math.max(0, ...bars.map((bar) => bar.usage));

  const yAxisFormatter = useMemo(() => {
    let divisor = 1;
    let suffix = "";
    if (maxUsage >= 1e6) {
      divisor = 1e6;
      suffix = "M";
    } else if (maxUsage >= 1e3) {
      divisor = 1e3;
      suffix = "K";
    }
    return (val) => {
      if (val == null) return "";
      if (val === 0) return "0";
      if (suffix) return `${(val / divisor).toFixed(1)}${suffix}`;
      const abs = Math.abs(val);
      if (abs < 0.001) return val.toFixed(4);
      if (abs < 0.01) return val.toFixed(3);
      if (abs < 0.1) return val.toFixed(2);
      return val.toFixed(1);
    };
  }, [maxUsage]);

  const barColor = seriesColor(theme, 0);
  const chartOptions = useMemo(() => {
    const axis = chartAxisColors(theme);
    return {
      chart: {
        type: "bar",
        toolbar: { show: false },
        zoom: { enabled: false },
        background: "transparent",
        fontFamily: theme.typography.fontFamily,
        foreColor: axis.foreColor,
      },
      colors: [barColor],
      plotOptions: {
        bar: {
          columnWidth: "64%",
          borderRadius: 2,
          borderRadiusApplication: "end",
        },
      },
      states: { hover: { filter: { type: "none" } } },
      stroke: { width: 0 },
      dataLabels: { enabled: false },
      xaxis: {
        type: "category",
        categories: bars.map((bar) => bar.label),
        // A month of days has no room for a label under each bar.
        tickAmount: 10,
        labels: { rotate: 0, style: { fontSize: "11px" } },
        axisBorder: { show: false },
        axisTicks: { show: false },
        tooltip: { enabled: false },
      },
      yaxis: {
        min: 0,
        forceNiceScale: true,
        labels: { style: { fontSize: "11px" }, formatter: yAxisFormatter },
      },
      grid: {
        borderColor: axis.gridColor,
        strokeDashArray: 3,
        xaxis: { lines: { show: false } },
      },
      tooltip: {
        theme: theme.palette.mode,
        y: {
          formatter: (val) =>
            `${val?.toLocaleString()} ${formatUsageUnit(displayUnit, val)}`,
        },
      },
    };
  }, [theme, barColor, bars, displayUnit, yAxisFormatter]);
  const chartSeries = useMemo(
    () => [{ name: "Usage", data: bars.map((bar) => bar.usage) }],
    [bars],
  );

  if (isLoading) {
    return <Skeleton variant="rounded" height={250} />;
  }

  if (isError && !seriesData) {
    return (
      <LoadFailedState
        title="The usage chart couldn't be loaded"
        onRetry={refetch}
        retrying={isRefetching}
      />
    );
  }

  if (maxUsage === 0) {
    return (
      <Box
        sx={{
          height: 250,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          border: "1px dashed",
          borderColor: "divider",
          borderRadius: 2,
        }}
      >
        <Typography variant="body2" color="text.disabled">
          No usage data for this period
        </Typography>
      </Box>
    );
  }

  /** @type {any} */
  const apexOptions = chartOptions;

  return (
    <Box>
      <ApexChart
        key={`${dimension}-${displayUnit}`}
        type="bar"
        series={chartSeries}
        options={apexOptions}
        height={250}
      />
      <Stack
        direction="row"
        spacing={2.5}
        alignItems="center"
        sx={{ mt: 1, pl: 1 }}
      >
        <Stack direction="row" spacing={0.75} alignItems="center">
          <Box
            sx={{
              width: 10,
              height: 10,
              borderRadius: 0.25,
              bgcolor: barColor,
            }}
          />
          <Typography variant="caption" color="text.secondary">
            {periodEnd && periodEnd !== period
              ? "Usage by month"
              : "Daily usage"}
          </Typography>
        </Stack>
      </Stack>
    </Box>
  );
}
