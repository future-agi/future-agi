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

export default function WidgetBarChart({ config }) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";

  const series = xySeries(config.series);
  const categories = config.categories || [];
  const horizontal = config.horizontal ?? false;
  const stacked = config.stacked ?? false;

  const options = {
    chart: {
      type: "bar",
      stacked,
      background: "transparent",
      foreColor: theme.palette.text.secondary,
      toolbar: { show: false },
    },
    theme: { mode: isDark ? "dark" : "light" },
    colors: config.colors || seriesColors(theme),
    plotOptions: {
      bar: {
        borderRadius: 3,
        horizontal,
        columnWidth: "60%",
        barHeight: "60%",
      },
    },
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
      type="bar"
      height="100%"
    />
  );
}

WidgetBarChart.propTypes = { config: PropTypes.object.isRequired };
