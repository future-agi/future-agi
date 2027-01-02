import React from "react";
import PropTypes from "prop-types";
import ReactApexChart from "react-apexcharts";
import { useTheme } from "@mui/material/styles";
import { seriesColors } from "src/theme/data-colors";
import {
  escapedLegendFormatter,
  escapedTooltip,
  xySeries,
} from "./chartTextOptions";

export default function WidgetRadarChart({ config }) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";

  const series = xySeries(config.series);
  const categories = config.categories || [];

  const options = {
    chart: {
      type: "radar",
      background: "transparent",
      foreColor: theme.palette.text.secondary,
      toolbar: { show: false },
    },
    theme: { mode: isDark ? "dark" : "light" },
    colors: config.colors || seriesColors(theme),
    xaxis: { categories },
    yaxis: { show: false },
    stroke: { width: 2 },
    fill: { opacity: 0.15 },
    markers: { size: 3 },
    tooltip: { ...escapedTooltip, theme: isDark ? "dark" : "light" },
    legend: {
      show: series.length > 1,
      position: "bottom",
      fontSize: "11px",
      formatter: escapedLegendFormatter,
    },
  };

  return (
    <ReactApexChart
      options={options}
      series={series}
      type="radar"
      height="100%"
    />
  );
}

WidgetRadarChart.propTypes = { config: PropTypes.object.isRequired };
