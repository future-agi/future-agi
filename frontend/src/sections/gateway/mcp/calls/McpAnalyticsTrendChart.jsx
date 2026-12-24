import React, { useMemo } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import { useTheme } from "@mui/material/styles";
import Chart from "react-apexcharts";

import { chartAxisColors, seriesColorList } from "src/theme/data-colors";
import SectionTitle from "../components/SectionTitle";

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
        data: buckets.map(
          (row) =>
            (Number(row.errors) || 0) + (Number(row.guardrail_blocks) || 0),
        ),
      },
    ],
    [buckets],
  );

  const axis = useMemo(() => chartAxisColors(theme), [theme]);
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
      colors: seriesColorList(theme, 2),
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
        forceNiceScale: true,
        tickAmount: 4,
        labels: {
          style: { colors: axis.foreColor },
          formatter: (val) => Math.round(val).toLocaleString(),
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
        y: { formatter: (val) => `${Number(val).toLocaleString()} calls` },
      },
    }),
    [theme, axis, labels],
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
      success_calls: PropTypes.number,
      errors: PropTypes.number,
      guardrail_blocks: PropTypes.number,
    }),
  ),
};
