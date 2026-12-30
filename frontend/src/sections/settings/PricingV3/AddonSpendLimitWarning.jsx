import React from "react";
import PropTypes from "prop-types";
import { Alert, Button, Stack, Typography } from "@mui/material";
import { fCurrency } from "src/utils/format-number";

/**
 * Computes whether adding an add-on pushes projected monthly fixed fees above
 * the customer-configured spend limit (hard_cap_usd).
 */
export function computeAddonSpendLimitExcess({
  hardCapUsd,
  currentFixedFeesUsd = 0,
  addonMonthlyUsd = 0,
  currentAddonFeesUsd = 0,
  planDefaultCapUsd = 0,
}) {
  const cap = Number(hardCapUsd);
  const current = Number(currentFixedFeesUsd) || 0;
  const addon = Number(addonMonthlyUsd) || 0;
  if (!Number.isFinite(cap) || cap <= 0) {
    return { exceeds: false, projectedFixedUsd: current + addon, suggestedLimitUsd: null };
  }
  const projectedFixedUsd = Math.round((current + addon) * 100) / 100;
  if (projectedFixedUsd <= cap) {
    return { exceeds: false, projectedFixedUsd, suggestedLimitUsd: null };
  }
  const planDefault = Number(planDefaultCapUsd) || 0;
  const addonFees = Number(currentAddonFeesUsd) || 0;
  // The server raises a limit that nobody changed by the add-on's price itself.
  if (
    planDefault > 0 &&
    Math.round(cap * 100) === Math.round((planDefault + addonFees) * 100)
  ) {
    return { exceeds: false, projectedFixedUsd, suggestedLimitUsd: null };
  }
  // A limit that only just holds the fixed fees leaves nothing for usage.
  const suggestedLimitUsd = Math.ceil(
    Math.max(projectedFixedUsd, planDefault + addonFees + addon),
  );
  return { exceeds: true, projectedFixedUsd, suggestedLimitUsd };
}

export default function AddonSpendLimitWarning({
  hardCapUsd,
  currentFixedFeesUsd = 0,
  addonMonthlyUsd = 0,
  currentAddonFeesUsd = 0,
  planDefaultCapUsd = 0,
  onRaiseLimit,
}) {
  const { exceeds, projectedFixedUsd, suggestedLimitUsd } =
    computeAddonSpendLimitExcess({
      hardCapUsd,
      currentFixedFeesUsd,
      addonMonthlyUsd,
      currentAddonFeesUsd,
      planDefaultCapUsd,
    });

  if (!exceeds) {
    return null;
  }

  return (
    <Alert
      severity="warning"
      sx={{ my: 2 }}
      data-testid="addon-spend-limit-warning"
      action={
        onRaiseLimit ? (
          <Button
            size="small"
            color="inherit"
            variant="outlined"
            onClick={() => onRaiseLimit(suggestedLimitUsd)}
            data-testid="addon-raise-limit-button"
          >
            Raise limit to ${suggestedLimitUsd}
          </Button>
        ) : null
      }
    >
      <Stack spacing={0.5}>
        <Typography variant="body2" fontWeight={600}>
          Projected fixed fees exceed your spend limit
        </Typography>
        <Typography variant="caption">
          With this add-on, monthly fixed fees ({fCurrency(projectedFixedUsd)})
          will exceed your current spend limit of {fCurrency(hardCapUsd)}. Raise
          limit to ${suggestedLimitUsd} to avoid an automatic pause.
        </Typography>
      </Stack>
    </Alert>
  );
}

AddonSpendLimitWarning.propTypes = {
  hardCapUsd: PropTypes.number,
  currentFixedFeesUsd: PropTypes.number,
  addonMonthlyUsd: PropTypes.number,
  currentAddonFeesUsd: PropTypes.number,
  planDefaultCapUsd: PropTypes.number,
  onRaiseLimit: PropTypes.func,
};
