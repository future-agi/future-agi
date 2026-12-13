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
  const partialPrice = summary?.cost_status === "partial";
  const unknownPrice =
    !partialPrice &&
    (summary?.cost_status === "unknown" ||
      summary?.price_known === false ||
      summary?.unpriced === true ||
      summary?.cost_is_unknown === true);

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
        <Typography
          variant="caption"
          title={
            partialPrice
              ? "Some spans use a model with an unknown price — total spend is partial."
              : unknownPrice
                ? "Price unknown for this model — usage is unpriced rather than free."
                : undefined
          }
        >
          {coverage && "Observed cost: "}
          {partialPrice
            ? `${formatCost(summary.total_cost)} (+ unknown)`
            : unknownPrice
              ? "Unknown price"
              : formatCost(summary.total_cost)}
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
    cost_status: PropTypes.string,
    price_known: PropTypes.bool,
    unpriced: PropTypes.bool,
    cost_is_explicit: PropTypes.bool,
    cost_is_unknown: PropTypes.bool,
  }).isRequired,
  coverage: PropTypes.shape({
    coverage_unknown: PropTypes.bool,
    request_count: PropTypes.number,
  }),
};
