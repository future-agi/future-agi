import { Box, Typography, useTheme } from "@mui/material";
import { chartAxisColors } from "src/theme/data-colors";
import PropTypes from "prop-types";
import React from "react";
import ReactApexChart from "react-apexcharts";
import Iconify from "src/components/iconify";
import { getUniqueColorPalette } from "src/utils/utils";
import { escapeHtml } from "src/sections/dashboards/widgetUtils";

const ExperimentEvaluationChart = ({ col, rows }) => {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";

  const data = rows?.map((row, idx) => ({
    x: row?.experiment_dataset_name ?? row?.experimentDatasetName,
    y: row?.[col?.name],
    fillColor: isDark
      ? getUniqueColorPalette(idx).tagForeground
      : getUniqueColorPalette(idx).solid,
  }));

  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        paddingX: "12px",
        paddingY: 2,
      }}
    >
      <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
        <Iconify
          icon="solar:check-circle-linear"
          sx={{ color: "text.secondary" }}
        />
        <Typography color="text.secondary" fontSize="11px" fontWeight={600}>
          {col?.name?.split("-")?.[0]}
        </Typography>
      </Box>
      <Box>
        <ReactApexChart
          options={{
            chart: {
              type: "bar",
              background: "transparent",
              toolbar: {
                show: false,
              },
              foreColor: chartAxisColors(theme).foreColor,
            },
            theme: {
              mode: isDark ? "dark" : "light",
            },
            plotOptions: {
              bar: {
                horizontal: true,
                columnWidth: "70%",
              },
            },
            xaxis: {
              type: "category",
            },
            yaxis: {
              min: 0,
              max: 100,
            },
            dataLabels: {
              enabled: false,
            },
            tooltip: {
              theme: isDark ? "dark" : "light",
              x: {
                formatter: (value) => escapeHtml(value),
              },
              y: {
                title: {
                  formatter: (value) =>
                    value ? `${escapeHtml(value)}: ` : "",
                },
              },
            },
            grid: {
              borderColor: chartAxisColors(theme).gridColor,
            },
          }}
          series={[
            {
              name: col?.name?.split("-")?.[0],
              data: data,
            },
          ]}
          type="bar"
          width="100%"
          height={120 * Math.log2((rows?.length || 0) + 1)}
        />
      </Box>
    </Box>
  );
};

ExperimentEvaluationChart.propTypes = {
  col: PropTypes.object,
  rows: PropTypes.array,
};

export default ExperimentEvaluationChart;
