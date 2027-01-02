import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import ReactApexChart from "react-apexcharts";
import { useQuery } from "@tanstack/react-query";
import {
  Box,
  Checkbox,
  ListItemText,
  MenuItem,
  Stack,
  TextField,
  Typography,
  useTheme,
} from "@mui/material";
import axios, { endpoints } from "src/utils/axios";
import { readEnvelope } from "src/api/develop/runs";
import { seriesColor } from "src/theme/data-colors";
import {
  defaultSelection,
  formatTrendValue,
  tooltipLine,
  trendChartModel,
} from "./scoreTrendModel";

export const useExperimentTrend = (datasetId) =>
  useQuery({
    queryKey: ["dataset-experiment-trend", datasetId],
    queryFn: ({ signal }) =>
      axios.get(endpoints.develop?.datasetRuns?.trend?.(datasetId), { signal }),
    select: readEnvelope,
    enabled:
      Boolean(datasetId) && typeof endpoints?.develop?.datasetRuns?.trend === "function",
    refetchOnWindowFocus: false,
  });

/**
 * Each evaluator's score across the dataset's finished runs, oldest to
 * newest: the mean for a numeric evaluator, the pass rate for a pass/fail
 * one. The baseline run is marked; a point's tooltip names the run, the
 * value and the row count; clicking a point opens the run.
 */
const ExperimentScoreTrend = ({ datasetId, onOpenRun }) => {
  const theme = useTheme();
  const { data: trend } = useExperimentTrend(datasetId);
  const [picked, setPicked] = useState(null);
  const all = useMemo(() => defaultSelection(trend), [trend]);
  const selected = picked ?? all;
  const model = useMemo(
    () => trendChartModel(trend, selected),
    [trend, selected],
  );

  // Nothing to trend with fewer than two finished runs.
  if (!trend || model.runs.length < 2 || !trend.evaluators.length) return null;

  const options = {
    chart: {
      type: "line",
      background: "transparent",
      foreColor: theme.palette.text.secondary,
      toolbar: { show: false },
      zoom: { enabled: false },
      animations: { enabled: false },
      fontFamily: theme.typography.fontFamily,
      events: {
        markerClick: (event, ctx, cfg) => {
          const run = model.runs[cfg?.dataPointIndex];
          if (run) onOpenRun?.(run.run_id);
        },
      },
    },
    theme: { mode: theme.palette.mode },
    colors: model.series.map((_, i) => seriesColor(theme, i)),
    stroke: { width: 2, curve: "straight" },
    markers: { size: 4, hover: { size: 6 } },
    dataLabels: { enabled: false },
    legend: { show: true, position: "bottom" },
    grid: { borderColor: theme.palette.divider, strokeDashArray: 3 },
    xaxis: { categories: model.categories },
    yaxis: {
      labels: { formatter: (v) => (v == null ? "" : String(v)) },
    },
    tooltip: {
      shared: false,
      y: {
        formatter: (v, { seriesIndex, dataPointIndex }) =>
          tooltipLine(
            model.runs[dataPointIndex],
            model.series[seriesIndex],
            dataPointIndex,
          ),
      },
    },
    annotations:
      model.baselineIndex >= 0
        ? {
            xaxis: [
              {
                x: model.categories[model.baselineIndex],
                borderColor: theme.palette.text.secondary,
                strokeDashArray: 4,
                label: { text: "Baseline" },
              },
            ],
          }
        : {},
  };

  return (
    <Box data-testid="experiment-score-trend" sx={{ pt: 1 }}>
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 0.5 }}>
        <Typography typography="m3" sx={{ flex: 1 }}>
          Score trend
        </Typography>
        <TextField
          select
          size="small"
          label="Evaluators"
          value={selected}
          onChange={(event) => setPicked(event.target.value)}
          SelectProps={{
            multiple: true,
            renderValue: (keys) =>
              keys.length === all.length
                ? "All evaluators"
                : `${keys.length} of ${all.length}`,
          }}
          sx={{ minWidth: 180 }}
        >
          {trend.evaluators.map((evaluator) => (
            <MenuItem key={evaluator.key} value={evaluator.key}>
              <Checkbox checked={selected.includes(evaluator.key)} />
              <ListItemText
                primary={evaluator.name}
                secondary={
                  evaluator.kind === "pass_rate" ? "Pass rate" : "Mean"
                }
              />
            </MenuItem>
          ))}
        </TextField>
      </Stack>
      <ReactApexChart
        type="line"
        height={180}
        options={options}
        series={model.series.map((s) => ({
          name: s.name,
          data: s.data,
          kind: s.kind,
        }))}
      />
      {trend.truncated ? (
        <Typography typography="s3" color="text.secondary">
          Showing the newest {model.runs.length} runs.
        </Typography>
      ) : null}
    </Box>
  );
};

ExperimentScoreTrend.propTypes = {
  datasetId: PropTypes.string,
  onOpenRun: PropTypes.func,
};

export { formatTrendValue };
export default ExperimentScoreTrend;
