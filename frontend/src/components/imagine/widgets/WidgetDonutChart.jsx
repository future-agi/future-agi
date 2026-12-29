import React from "react";
import PropTypes from "prop-types";
import ReactApexChart from "react-apexcharts";
import { useTheme } from "@mui/material/styles";
import { seriesColors } from "src/theme/data-colors";
import {
  escapedLegendFormatter,
  escapedTooltip,
  numericSeries,
} from "./chartTextOptions";

export default function WidgetDonutChart({ config }) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";

  const series = numericSeries(config.series);
  const labels = config.labels || [];

  const options = {
    chart: {
      type: "donut",
      background: "transparent",
      foreColor: theme.palette.text.secondary,
    },
    theme: { mode: isDark ? "dark" : "light" },
    colors: config.colors || seriesColors(theme),
    labels,
    plotOptions: {
      pie: {
        donut: {
          size: "60%",
          labels: {
            show: !!config.centerLabel,
            total: config.centerLabel
              ? {
                  show: true,
                  label: config.centerLabel,
                  fontSize: "11px",
                  fontWeight: 600,
                }
              : { show: false },
          },
        },
      },
    },
    dataLabels: { enabled: false },
    legend: {
      position: "bottom",
      fontSize: "11px",
      formatter: escapedLegendFormatter,
    },
    tooltip: { ...escapedTooltip, theme: isDark ? "dark" : "light" },
    stroke: { width: isDark ? 1 : 2, colors: [theme.palette.background.paper] },
  };

  return (
    <ReactApexChart
      options={options}
      series={series}
      type="donut"
      height="100%"
    />
  );
}

WidgetDonutChart.propTypes = { config: PropTypes.object.isRequired };
