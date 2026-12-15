import React from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { moneySign } from "src/sections/common/format/money";
import {
  formatCost,
  formatTokenCount,
} from "src/sections/projects/LLMTracing/formatters";

const OBSERVED_ZERO_TITLE =
  "The calls received were priced at $0. Calls not received are not in this figure.";

export default function TraceSummaryUsage({ summary, coverage }) {
  const observedZero =
    coverage?.coverage_unknown &&
    coverage.request_count > 0 &&
    moneySign(summary.total_cost) === 0;

  return (
    <>
      <Typography variant="caption">
        {formatTokenCount(summary.total_tokens)}{" "}
        {coverage ? "observed tokens" : "tokens"}
      </Typography>
      {/* The strip may wrap between groups, but not between a price and its note. */}
      <Box
        component="span"
        data-testid="trace-summary-price"
        sx={{
          display: "inline-flex",
          alignItems: "baseline",
          columnGap: 0.75,
          whiteSpace: "nowrap",
        }}
      >
        <Typography variant="caption">
          {coverage && "Observed cost: "}
          {formatCost(summary.total_cost)}
        </Typography>
        {observedZero && (
          <Typography
            variant="caption"
            color="text.secondary"
            title={OBSERVED_ZERO_TITLE}
            data-testid="trace-summary-observed-zero"
          >
            received calls priced at $0
          </Typography>
        )}
      </Box>
    </>
  );
}

TraceSummaryUsage.propTypes = {
  summary: PropTypes.shape({
    total_tokens: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
    total_cost: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  }).isRequired,
  coverage: PropTypes.shape({
    coverage_unknown: PropTypes.bool,
    request_count: PropTypes.number,
  }),
};
