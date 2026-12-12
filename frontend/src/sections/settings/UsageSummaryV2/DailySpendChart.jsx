/**
 * DailySpendChart — one chart for the Usage page: daily spend as bars
 * stacked by product group. Each dimension's daily usage series is priced
 * so it sums to that dimension's estimated cost for the period.
 */

import { useMemo } from "react";
import PropTypes from "prop-types";
import { useQueries } from "@tanstack/react-query";
import { Box, Skeleton, Typography, useTheme } from "@mui/material";
import ApexChart from "react-apexcharts";

import Section from "src/components/section";
import axios, { endpoints } from "src/utils/axios";
import { chartAxisColors, seriesColor } from "src/theme/data-colors";

import { buildGroupSpendSeries, fMoney } from "./usage-pricing";

// Axis ticks are round numbers, so whole dollars drop the ".00": "$0",
// "$2.50", "$40", "$1,250". Every tick still states its exact gridline
// value. The tooltip keeps exact cents.
function axisMoney(value) {
  const n = Number(value) || 0;
  if (Number.isInteger(n)) return `$${n.toLocaleString("en-US")}`;
  return fMoney(n);
}

const CHART_HEIGHT = 240;

export default function DailySpendChart({ dimensions, period, periodEnd }) {
  const theme = useTheme();
  const tsUrl = endpoints?.settings?.v2?.usageTimeSeries;

  const activeDims = useMemo(
    () => (dimensions || []).filter((d) => Number(d.estimated_cost || 0) > 0),
    [dimensions],
  );

  const queries = useQueries({
    queries: activeDims.map((dim) => ({
      queryKey: ["v2-usage-time-series", dim.key, period, periodEnd],
      queryFn: () =>
        axios.get(tsUrl, {
          params: {
            dimension: dim.key,
            period,
            ...(periodEnd ? { period_end: periodEnd } : {}),
          },
        }),
      select: (res) => res?.data?.result?.series || [],
      enabled: Boolean(tsUrl && dim.key && period),
      staleTime: 60000,
    })),
  });

  const isLoading = queries.some((q) => q.isLoading);

  const { dates, series: groupSeries } = useMemo(() => {
    const byKey = {};
    activeDims.forEach((dim, idx) => {
      const data = queries[idx]?.data;
      if (Array.isArray(data) && data.length > 0) byKey[dim.key] = data;
    });
    return buildGroupSpendSeries(activeDims, byKey);
  }, [activeDims, queries]);

  const series = useMemo(
    () =>
      groupSeries.map((group) => ({
        name: group.label,
        data: group.data.map((value, i) => ({
          x: new Date(`${dates[i]}T00:00:00Z`).getTime(),
          y: Number(value.toFixed(2)),
        })),
      })),
    [groupSeries, dates],
  );

  const options = useMemo(() => {
    const axis = chartAxisColors(theme);
    return {
      chart: {
        type: "bar",
        stacked: true,
        toolbar: { show: false },
        zoom: { enabled: false },
        background: "transparent",
        foreColor: axis.foreColor,
        fontFamily: theme.typography.fontFamily,
        animations: { enabled: false },
      },
      colors: groupSeries.map((group) => seriesColor(theme, group.colorIndex)),
      plotOptions: {
        bar: { columnWidth: "60%", borderRadius: 0 },
      },
      dataLabels: { enabled: false },
      states: { hover: { filter: { type: "none" } } },
      stroke: { width: 0 },
      legend: {
        show: groupSeries.length > 1,
        position: "bottom",
        horizontalAlign: "left",
        fontSize: "12px",
        markers: { size: 5, shape: "square" },
        itemMargin: { horizontal: 8, vertical: 0 },
      },
      xaxis: {
        type: "datetime",
        labels: { datetimeUTC: true, style: { fontSize: "11px" } },
        axisBorder: { show: false },
        axisTicks: { show: false },
      },
      yaxis: {
        min: 0,
        forceNiceScale: true,
        tickAmount: 4,
        labels: {
          style: { fontSize: "11px" },
          formatter: axisMoney,
        },
      },
      grid: {
        borderColor: axis.gridColor,
        strokeDashArray: 0,
        xaxis: { lines: { show: false } },
        padding: { left: 4, right: 8 },
      },
      tooltip: {
        theme: theme.palette.mode,
        shared: true,
        intersect: false,
        x: { format: "MMM d" },
        y: { formatter: (val) => fMoney(val) },
      },
    };
  }, [theme, groupSeries]);

  let body;
  if (isLoading) {
    body = <Skeleton variant="rounded" height={CHART_HEIGHT} />;
  } else if (series.length === 0) {
    body = (
      <Box
        sx={{
          height: CHART_HEIGHT,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        <Typography variant="s1" color="text.secondary">
          No spend recorded for this period yet.
        </Typography>
      </Box>
    );
  } else {
    body = (
      <Box sx={{ width: "100%", overflow: "hidden" }}>
        <ApexChart
          key={theme.palette.mode}
          type="bar"
          series={series}
          options={options}
          height={CHART_HEIGHT}
        />
      </Box>
    );
  }

  return (
    <Section
      variant="panel"
      title="Daily spend"
      description="By product, for the selected period."
      data-testid="daily-spend-chart"
    >
      {body}
    </Section>
  );
}

DailySpendChart.propTypes = {
  dimensions: PropTypes.arrayOf(PropTypes.object),
  period: PropTypes.string,
  periodEnd: PropTypes.string,
};
