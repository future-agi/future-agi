import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import Section from "src/components/section";
import EmptyState from "src/components/empty-state";
import WidgetLineChart from "src/components/imagine/widgets/WidgetLineChart";
import { trendChart } from "./scoreAnalyticsCharts";

const DESCRIPTIONS = {
  numeric: "The daily mean of the score.",
  categorical: "Each value's daily share of scores, in percent.",
  text: "How many answers were given each day.",
};

export default function TrendPanel({ trend, kind }) {
  return (
    <Section
      variant="panel"
      title="Trend"
      description={DESCRIPTIONS[kind] ?? DESCRIPTIONS.text}
    >
      {trend.length === 0 ? (
        <EmptyState
          variant="no-results"
          icon="solar:graph-up-linear"
          title="No scores to plot in this range"
        />
      ) : (
        <Box sx={{ height: 240 }}>
          <WidgetLineChart
            config={{ ...trendChart(trend, kind), showMarkers: true }}
          />
        </Box>
      )}
    </Section>
  );
}

TrendPanel.propTypes = {
  trend: PropTypes.array.isRequired,
  kind: PropTypes.string.isRequired,
};
