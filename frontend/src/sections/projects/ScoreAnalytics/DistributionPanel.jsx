import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import Section from "src/components/section";
import MetricStrip from "src/components/metric-strip";
import EmptyState from "src/components/empty-state";
import WidgetBarChart from "src/components/imagine/widgets/WidgetBarChart";
import { distributionChart, formatStat } from "./scoreAnalyticsCharts";

export default function DistributionPanel({ distribution }) {
  const { label, kind, n } = distribution;
  const numeric = kind === "numeric";
  const items = [{ key: "n", label: "Scores", value: n.toLocaleString() }];
  if (numeric && n) {
    items.push(
      { key: "mean", label: "Mean", value: formatStat(distribution.mean) },
      { key: "min", label: "Min", value: formatStat(distribution.min) },
      { key: "max", label: "Max", value: formatStat(distribution.max) },
    );
  }
  return (
    <Section
      variant="panel"
      title="Distribution"
      description={
        numeric
          ? `How ${label.name} scores spread across their range.`
          : `How often each ${label.name} value was given.`
      }
    >
      {n === 0 ? (
        <EmptyState
          variant="no-results"
          icon="solar:chart-2-linear"
          title={`No ${label.name} scores in this range`}
          description="Widen the date range or clear the source filter."
        />
      ) : (
        <>
          <MetricStrip items={items} sx={{ mb: 1.5 }} />
          {kind !== "text" && (
            <Box sx={{ height: 240 }}>
              <WidgetBarChart config={distributionChart(distribution)} />
            </Box>
          )}
        </>
      )}
    </Section>
  );
}

DistributionPanel.propTypes = {
  distribution: PropTypes.shape({
    label: PropTypes.object.isRequired,
    kind: PropTypes.string.isRequired,
    n: PropTypes.number.isRequired,
    mean: PropTypes.number,
    min: PropTypes.number,
    max: PropTypes.number,
    buckets: PropTypes.array,
    categories: PropTypes.array,
  }).isRequired,
};
