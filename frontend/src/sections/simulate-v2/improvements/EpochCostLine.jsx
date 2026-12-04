import PropTypes from "prop-types";
import { Tooltip, Typography } from "@mui/material";
import { creditsForUsd } from "../_mock/metering";
import {
  RANGE_HIGH as HIGH,
  RANGE_LOW as LOW,
  RATE_PLAN,
} from "../_mock/rates";

/* The range shown is at most 20% wide (Chintan, 25 Nov) - the same rule a
   run's estimate uses (_mock/rates). Credits everywhere; dollars only in
   the tooltip. */
const round10 = (n) => Math.round(n / 10) * 10;
const usd = (n) => `$${Math.round(n).toLocaleString()}`;

/**
 * The estimate before an Epoch starts, and a warning when the budget is
 * below it: "Estimated 1,660–1,980 credits · about 10 min" (never more than 20%
 * wide), then "Below the estimate: it may stop after 3 of 4 candidates." Shown where SHOW_EPOCH_COST
 * is on (costFlags).
 */
export default function EpochCostLine({ estimate, spend, candidates }) {
  if (!estimate?.likely) return null;
  const lowUsd = estimate.likely * LOW;
  const highUsd = estimate.likely * HIGH;
  const low = round10(creditsForUsd(lowUsd));
  const high = round10(creditsForUsd(highUsd));
  /* Below the top of the range, it may stop before every candidate runs. */
  const over = spend < highUsd;
  const n = candidates || estimate.runs || 0;
  const k =
    n > 1 ? Math.max(1, Math.min(n - 1, Math.floor(spend / (highUsd / n)))) : 0;
  const num = { fontVariantNumeric: "tabular-nums" };
  return (
    <>
      <Tooltip
        arrow
        placement="bottom-start"
        title={`≈ ${usd(low * RATE_PLAN.creditUsd)}–${usd(high * RATE_PLAN.creditUsd)} · 1 credit = $${RATE_PLAN.creditUsd.toFixed(2)}`}
      >
        <Typography
          sx={{ typography: "s3", color: "text.secondary", mt: 0.5, ...num }}
        >
          {`Estimated ${low.toLocaleString()}–${high.toLocaleString()} credits${estimate.minutes ? ` · about ${estimate.minutes} min` : ""}`}
        </Typography>
      </Tooltip>
      {over && (
        <Typography
          sx={{
            typography: "s3",
            color: "status.warning.fg",
            mt: 0.25,
            ...num,
          }}
        >
          {n > 1 && k < n
            ? `Below estimate · may stop after ${k} of ${n} candidates`
            : `Below estimate · may stop early. Raise to ${high.toLocaleString()}`}
        </Typography>
      )}
    </>
  );
}

EpochCostLine.propTypes = {
  /* { likely (USD, the unit the search prices in), minutes, runs } */
  estimate: PropTypes.object,
  /* The budget, in USD; people see it in credits. */
  spend: PropTypes.number,
  candidates: PropTypes.number,
};
