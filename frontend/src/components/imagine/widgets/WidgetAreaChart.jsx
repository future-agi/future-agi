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

export default function WidgetAreaChart({ config }) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";

  const series = xySeries(config.series);
  const categories = config.categories || [];
  const stacked = config.stacked ?? false;

  const options = {
    chart: {
      type: "area",
      stacked,
      background: "transparent",
      foreColor: theme.palette.text.secondary,
      toolbar: { show: false },
    },
    theme: { mode: isDark ? "dark" : "light" },
    colors: config.colors || seriesColors(theme),
    stroke: { width: 2, curve: "smooth" },
    fill: { type: "gradient", gradient: { opacityFrom: 0.4, opacityTo: 0.05 } },
    dataLabels: { enabled: false },
    xaxis: { categories },
    grid: {
      borderColor: theme.palette.divider,
      strokeDashArray: 3,
    },
    tooltip: { ...escapedTooltip, theme: isDark ? "dark" : "light" },
    legend: {
      show: series.length > 1,
      position: "top",
      horizontalAlign: "left",
      fontSize: "11px",
      formatter: escapedLegendFormatter,
    },
  };

  return (
    <ReactApexChart
      options={options}
      series={series}
      type="area"
      height="100%"
    />
  );
}

WidgetAreaChart.propTypes = { config: PropTypes.object.isRequired };
