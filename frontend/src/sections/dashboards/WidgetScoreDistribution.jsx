import React from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import ReactApexChart from "react-apexcharts";
import { seriesColors } from "src/theme/data-colors";
import { NO_DATA_FOR_RANGE_MESSAGE } from "./constants";
import {
  describeUnscoredEvaluations,
  formatDistributionCount,
} from "./widgetUtils";

const NO_NUMERIC_SCORES_MESSAGE = "No numeric scores in this period.";
const MAX_COUNT_TICKS = 5;

const formatEvaluationCount = (count) =>
  `${formatDistributionCount(count)} ${Number(count) === 1 ? "evaluation" : "evaluations"}`;

// The chart's text alternative: the series, then each score range with its
// number of evaluations, in the order the bars are drawn.
const describeDistribution = (name, points) =>
  `${name} score distribution: ${points
    .map((point) => `${point.x}, ${formatEvaluationCount(point.y)}`)
    .join("; ")}`;

// One eval's scores as an equal-width histogram: score range across, number
// of evaluations up. Shared by the editor preview and the saved widget so both
// draw the same buckets and say the same thing when there are none.
export default function WidgetScoreDistribution({
  series,
  unscoredCount,
  color,
}) {
  const theme = useTheme();
  const points = (series?.data || []).filter((point) => point?.y != null);
  const unscoredNote = describeUnscoredEvaluations(unscoredCount);

  if (!points.length) {
    return (
      <Stack
        alignItems="center"
        justifyContent="center"
        gap={0.5}
        sx={{ width: "100%", height: "100%", p: 2 }}
      >
        <Typography variant="body2" color="text.secondary" textAlign="center">
          {unscoredNote ? NO_NUMERIC_SCORES_MESSAGE : NO_DATA_FOR_RANGE_MESSAGE}
        </Typography>
        {unscoredNote && (
          <Typography
            variant="caption"
            color="text.secondary"
            textAlign="center"
          >
            {unscoredNote}
          </Typography>
        )}
      </Stack>
    );
  }

  const seriesName = series?.name || "Evaluations";
  const maxCount = points.reduce((max, point) => Math.max(max, point.y), 0);
  const axisLabelStyle = {
    colors: theme.palette.text.secondary,
    fontSize: "12px",
  };
  const axisTitleStyle = {
    fontSize: "12px",
    color: theme.palette.text.secondary,
  };
  const options = {
    chart: {
      type: "bar",
      toolbar: { show: false },
      zoom: { enabled: false },
      animations: { enabled: false },
    },
    plotOptions: {
      bar: {
        horizontal: false,
        // Adjacent buckets nearly touch, as in a histogram. A lone bar (every
        // score equal) stays narrow rather than filling the plot.
        columnWidth: points.length === 1 ? "30%" : "85%",
        borderRadius: 2,
        dataLabels: { position: "top" },
      },
    },
    dataLabels: {
      enabled: true,
      formatter: formatDistributionCount,
      offsetY: -18,
      style: { fontSize: "11px", colors: [theme.palette.text.secondary] },
    },
    xaxis: {
      type: "category",
      categories: points.map((point) => point.x),
      labels: {
        rotate: -45,
        hideOverlappingLabels: true,
        trim: true,
        style: axisLabelStyle,
      },
      axisBorder: { show: false },
      axisTicks: { show: false },
      tooltip: { enabled: false },
      title: { text: "Score range", style: axisTitleStyle },
    },
    yaxis: {
      min: 0,
      forceNiceScale: true,
      // Counts are whole numbers; never ask for more ticks than there are.
      tickAmount: Math.max(1, Math.min(MAX_COUNT_TICKS, maxCount)),
      labels: { style: axisLabelStyle, formatter: formatDistributionCount },
      title: { text: "Evaluations", style: axisTitleStyle },
    },
    tooltip: {
      theme: theme.palette.mode,
      style: { fontSize: "12px" },
      x: { formatter: (label) => `Score ${label}` },
      y: {
        formatter: formatDistributionCount,
        title: { formatter: () => "Evaluations" },
      },
    },
    colors: [color || seriesColors(theme)[0]],
    grid: {
      borderColor: theme.palette.divider,
      strokeDashArray: 3,
      xaxis: { lines: { show: false } },
      padding: { left: 8, right: 8 },
    },
    legend: { show: false },
    states: {
      hover: { filter: { type: "none" } },
      active: { filter: { type: "none" } },
    },
  };

  return (
    <Stack sx={{ width: "100%", height: "100%", minHeight: 0 }}>
      <Box sx={{ position: "relative", flex: 1, minHeight: 0 }}>
        {/* Out of flow so the chart's own size cannot feed back into the
            measured container. Screen readers get the buckets as one image
            label instead of the chart's drawing. */}
        <Box
          role="img"
          aria-label={describeDistribution(seriesName, points)}
          sx={{ position: "absolute", inset: 0 }}
        >
          <ReactApexChart
            options={options}
            series={[
              {
                name: seriesName,
                data: points.map((point) => point.y),
              },
            ]}
            type="bar"
            width="100%"
            height="100%"
          />
        </Box>
      </Box>
      {unscoredNote && (
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ textAlign: "center", pt: 0.5 }}
        >
          {unscoredNote}
        </Typography>
      )}
    </Stack>
  );
}

WidgetScoreDistribution.propTypes = {
  series: PropTypes.shape({
    name: PropTypes.string,
    data: PropTypes.arrayOf(
      PropTypes.shape({
        x: PropTypes.string,
        y: PropTypes.number,
      }),
    ),
  }),
  unscoredCount: PropTypes.number,
  color: PropTypes.string,
};
