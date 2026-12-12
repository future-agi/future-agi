import React from "react";
import PropTypes from "prop-types";
import {
  Box,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import ReactApexChart from "react-apexcharts";
import Section from "src/components/section";
import MetricStrip from "src/components/metric-strip";
import EmptyState from "src/components/empty-state";
import WidgetHeatmap from "src/components/imagine/widgets/WidgetHeatmap";
import { seriesColor } from "src/theme/data-colors";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import {
  confusionHeatmap,
  formatPercent,
  formatStat,
  scatterSeries,
} from "./scoreAnalyticsCharts";

function Scatter({ points, xName, yName }) {
  const theme = useTheme();
  const options = {
    chart: {
      type: "scatter",
      background: "transparent",
      foreColor: theme.palette.text.secondary,
      toolbar: { show: false },
      zoom: { enabled: false },
    },
    theme: { mode: theme.palette.mode },
    colors: [seriesColor(theme, 0)],
    markers: { size: 4 },
    grid: { borderColor: theme.palette.divider, strokeDashArray: 3 },
    xaxis: { type: "numeric", title: { text: xName } },
    yaxis: { title: { text: yName } },
    tooltip: { theme: theme.palette.mode },
    legend: { show: false },
  };
  return (
    <ReactApexChart
      type="scatter"
      height="100%"
      options={options}
      series={scatterSeries(points)}
    />
  );
}

Scatter.propTypes = {
  points: PropTypes.array.isRequired,
  xName: PropTypes.string.isRequired,
  yName: PropTypes.string.isRequired,
};

function ConfusionMatrix({ labels, matrix, rowName, columnName }) {
  return (
    <Table size="small" aria-label="Confusion matrix">
      <TableHead>
        <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
          <TableCell>
            {rowName} ↓ / {columnName} →
          </TableCell>
          {labels.map((label) => (
            <TableCell key={label} align="right">
              {label}
            </TableCell>
          ))}
        </TableRow>
      </TableHead>
      <TableBody>
        {labels.map((label, i) => (
          <TableRow key={label} hover sx={{ height: ROW_HEIGHT.default }}>
            <TableCell component="th" scope="row">
              {label}
            </TableCell>
            {matrix[i].map((count, j) => (
              <TableCell key={labels[j]} align="right">
                {count}
              </TableCell>
            ))}
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

ConfusionMatrix.propTypes = {
  labels: PropTypes.array.isRequired,
  matrix: PropTypes.array.isRequired,
  rowName: PropTypes.string.isRequired,
  columnName: PropTypes.string.isRequired,
};

function Body({ label, agreement }) {
  if (!agreement) {
    return (
      <EmptyState
        variant="no-results"
        icon="solar:chart-square-linear"
        title="Pick a second score to compare"
        description="Agreement is measured on the traces scored with both."
      />
    );
  }
  const other = agreement.label;
  if (agreement.status === "incompatible") {
    return (
      <EmptyState
        variant="no-results"
        icon="solar:chart-square-linear"
        title={`${label.name} and ${other.name} can't be compared`}
        description="Compare two numeric scores, or two categorical ones."
      />
    );
  }
  if (agreement.status === "insufficient_overlap") {
    return (
      <EmptyState
        variant="no-results"
        icon="solar:chart-square-linear"
        title={`Only ${agreement.n} traces have both scores`}
        description={`Agreement needs at least ${agreement.min_overlap} traces scored with ${label.name} and ${other.name}.`}
      />
    );
  }
  const traces = {
    key: "n",
    label: "Traces with both",
    value: agreement.n.toLocaleString(),
  };
  if (agreement.kind === "numeric") {
    return (
      <>
        <MetricStrip
          sx={{ mb: 1.5 }}
          items={[
            traces,
            {
              key: "pearson",
              label: "Pearson",
              value: formatStat(agreement.pearson),
            },
            {
              key: "spearman",
              label: "Spearman",
              value: formatStat(agreement.spearman),
            },
          ]}
        />
        <Box sx={{ height: 280 }}>
          <Scatter
            points={agreement.points}
            xName={label.name}
            yName={other.name}
          />
        </Box>
        {agreement.points_truncated && (
          <Typography variant="s3" color="text.secondary">
            The chart shows {agreement.points.length.toLocaleString()} of{" "}
            {agreement.n.toLocaleString()} traces; the statistics use all of
            them.
          </Typography>
        )}
      </>
    );
  }
  return (
    <>
      <MetricStrip
        sx={{ mb: 1.5 }}
        items={[
          traces,
          {
            key: "kappa",
            label: "Cohen's kappa",
            value: formatStat(agreement.kappa),
          },
          {
            key: "accuracy",
            label: "Same value",
            value: formatPercent(agreement.accuracy),
          },
        ]}
      />
      <Box sx={{ height: 240, mb: 1.5 }}>
        <WidgetHeatmap
          config={{ ...confusionHeatmap(agreement), showValues: true }}
        />
      </Box>
      <ConfusionMatrix
        labels={agreement.labels}
        matrix={agreement.matrix}
        rowName={label.name}
        columnName={other.name}
      />
    </>
  );
}

Body.propTypes = {
  label: PropTypes.object.isRequired,
  agreement: PropTypes.object,
};

export default function AgreementPanel({ label, agreement }) {
  return (
    <Section
      variant="panel"
      title="Agreement"
      description="How two scores agree on the traces that have both."
    >
      <Body label={label} agreement={agreement} />
    </Section>
  );
}

AgreementPanel.propTypes = {
  label: PropTypes.object.isRequired,
  agreement: PropTypes.object,
};
