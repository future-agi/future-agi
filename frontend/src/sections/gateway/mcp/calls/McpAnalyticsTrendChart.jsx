import React, { useMemo } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import { useTheme } from "@mui/material/styles";
import Chart from "react-apexcharts";

import { chartAxisColors, seriesColorList } from "src/theme/data-colors";
import { escapedTooltip } from "src/components/charts/chartTextOptions";
import { formatCount } from "../../utils/formatters";
import { isolatedPointMarkers } from "../../utils/chartMarkers";
import SectionTitle from "../components/SectionTitle";

const NICE_STEPS = [1, 2, 5, 10];

function wholeNumberScale(peak) {
  const roughStep = Math.max(1, peak / 4);
  const magnitude = 10 ** Math.floor(Math.log10(roughStep));
  const step =
    magnitude * NICE_STEPS.find((nice) => nice * magnitude >= roughStep);
  const tickAmount = Math.max(1, Math.ceil(peak / step));
  return { max: step * tickAmount, tickAmount };
}

export default function McpAnalyticsTrendChart({ buckets = [] }) {
  const theme = useTheme();

  const labels = useMemo(
    () => buckets.map((row) => row.label || ""),
    [buckets],
  );
  const series = useMemo(
    () => [
      {
        name: "Successful calls",
        data: buckets.map((row) => Number(row.success_calls) || 0),
      },
      {
        name: "Errors & blocks",
        data: buckets.map((row) =>
          Math.max(
            0,
            (Number(row.total_calls) || 0) - (Number(row.success_calls) || 0),
          ),
        ),
      },
    ],
    [buckets],
  );

  const scale = useMemo(
    () => wholeNumberScale(Math.max(0, ...series.flatMap(({ data }) => data))),
    [series],
  );

  const axis = useMemo(() => chartAxisColors(theme), [theme]);
  const colors = useMemo(() => seriesColorList(theme, 2), [theme]);
  const options = useMemo(
    () => ({
      chart: {
        type: "area",
        toolbar: { show: false },
        zoom: { enabled: false },
        animations: { enabled: false },
        fontFamily: theme.typography.fontFamily,
        background: "transparent",
        foreColor: axis.foreColor,
      },
      theme: { mode: theme.palette.mode },
      colors,
      markers: isolatedPointMarkers(
        series,
        colors,
        theme.palette.background.paper,
      ),
      stroke: { curve: "smooth", width: 2 },
      dataLabels: { enabled: false },
      fill: { type: "solid", opacity: 0.12 },
      grid: {
        borderColor: axis.gridColor,
        strokeDashArray: 3,
      },
      xaxis: {
        categories: labels,
        axisBorder: { show: false },
        axisTicks: { show: false },
        labels: {
          style: { colors: axis.foreColor },
        },
      },
      yaxis: {
        min: 0,
        ...scale,
        labels: {
          style: { colors: axis.foreColor },
          formatter: (val) => formatCount(Math.round(val)),
        },
      },
      legend: {
        position: "top",
        horizontalAlign: "right",
        labels: { colors: axis.foreColor },
      },
      tooltip: {
        theme: theme.palette.mode,
        shared: true,
        x: escapedTooltip.x,
        y: { formatter: (val) => `${formatCount(val ?? 0)} calls` },
      },
    }),
    [theme, axis, labels, scale, colors, series],
  );

  return (
    <Box data-testid="mcp-analytics-trend-chart" sx={{ minWidth: 0 }}>
      <SectionTitle
        title="Tool call volume and errors"
        note="Successful tool invocations vs. errors and guardrail blocks"
      />
      <Box sx={{ width: "100%", minWidth: 0 }}>
        <Chart type="area" height={250} options={options} series={series} />
      </Box>
    </Box>
  );
}

McpAnalyticsTrendChart.propTypes = {
  buckets: PropTypes.arrayOf(
    PropTypes.shape({
      label: PropTypes.string,
      total_calls: PropTypes.number,
      success_calls: PropTypes.number,
    }),
  ),
};
