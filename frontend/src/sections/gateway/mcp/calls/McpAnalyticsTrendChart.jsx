import React, { useMemo } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";
import Chart from "react-apexcharts";

export default function McpAnalyticsTrendChart({ buckets = [] }) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";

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
          (row) => (Number(row.errors) || 0) + (Number(row.guardrail_blocks) || 0),
        ),
      },
    ],
    [buckets],
  );

  const options = useMemo(
    () => ({
      chart: {
        type: "area",
        toolbar: { show: false },
        zoom: { enabled: false },
        animations: { enabled: false },
        fontFamily: theme.typography.fontFamily,
        background: "transparent",
      },
      theme: { mode: isDark ? "dark" : "light" },
      colors: [theme.palette.primary.main, theme.palette.error.main],
      stroke: { curve: "smooth", width: 2 },
      dataLabels: { enabled: false },
      fill: {
        type: "gradient",
        gradient: {
          shadeIntensity: 1,
          opacityFrom: isDark ? 0.28 : 0.2,
          opacityTo: 0.02,
          stops: [0, 95, 100],
        },
      },
      grid: {
        borderColor: alpha(theme.palette.text.primary, isDark ? 0.1 : 0.08),
        strokeDashArray: 3,
      },
      xaxis: {
        categories: labels,
        axisBorder: { show: false },
        axisTicks: { show: false },
        labels: {
          style: { colors: theme.palette.text.secondary, fontSize: "11px" },
        },
      },
      yaxis: {
        min: 0,
        forceNiceScale: true,
        tickAmount: 4,
        labels: {
          style: { colors: theme.palette.text.secondary, fontSize: "11px" },
          formatter: (val) => Math.round(val).toLocaleString(),
        },
      },
      legend: {
        position: "top",
        horizontalAlign: "right",
        labels: { colors: theme.palette.text.secondary },
      },
      tooltip: {
        theme: isDark ? "dark" : "light",
        shared: true,
        y: { formatter: (val) => `${Number(val).toLocaleString()} calls` },
      },
    }),
    [theme, isDark, labels],
  );

  return (
    <Box
      data-testid="mcp-analytics-trend-chart"
      sx={{
        p: 2,
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        minWidth: 0,
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "baseline",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1,
          mb: 1,
        }}
      >
        <Typography typography="s1" fontWeight={600} color="text.primary">
          Tool Call Volume &amp; Errors
        </Typography>
        <Typography typography="s3" color="text.secondary">
          Successful tool invocations vs. errors and guardrail blocks
        </Typography>
      </Box>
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
