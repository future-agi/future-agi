import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Skeleton from "@mui/material/Skeleton";
import Typography from "@mui/material/Typography";
import MetricStrip from "src/components/metric-strip";
import { EMPTY } from "../../utils/formatters";

/**
 * The guardrail totals as a Design System MetricStrip: a value and an
 * optional detail ("43 7.3%"), a skeleton while loading and a dash on error.
 * An item's `tooltip` explains how it is counted.
 */
export default function StatStrip({ label, items, loading, error }) {
  const metrics = items.map((item) => ({
    key: item.label,
    label: item.label,
    tooltip: item.tooltip,
    value: loading ? (
      <Skeleton width={56} />
    ) : error ? (
      EMPTY
    ) : (
      <>
        {item.value}
        {/* A space between them, so the text reads "43 7.3%", not "437.3%". */}
        {item.detail != null && item.detail !== "" && " "}
        {item.detail != null && item.detail !== "" && (
          <Typography component="span" typography="s2" color="text.secondary">
            {item.detail}
          </Typography>
        )}
      </>
    ),
  }));
  return (
    <Box role="group" aria-label={label} sx={{ flexShrink: 0 }}>
      <MetricStrip items={metrics} wrap />
    </Box>
  );
}

StatStrip.propTypes = {
  label: PropTypes.string.isRequired,
  items: PropTypes.arrayOf(
    PropTypes.shape({
      label: PropTypes.string.isRequired,
      value: PropTypes.node,
      detail: PropTypes.node,
      tooltip: PropTypes.node,
    }),
  ).isRequired,
  loading: PropTypes.bool,
  error: PropTypes.bool,
};
