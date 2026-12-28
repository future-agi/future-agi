import React from "react";
import PropTypes from "prop-types";
import { Alert, AlertTitle, Button, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { useCanManageBilling } from "src/hooks/use-can-manage-billing";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";

/**
 * Inline banner shown when an API action is blocked due to credit exhaustion.
 * Renders contextually where the action was attempted (not a global modal).
 *
 * Hidden entirely in OSS mode — there's no credit/billing system, and any
 * 402 in OSS is an EE-feature gate whose message is already surfaced by
 * the axios interceptor as a snackbar.
 *
 * Usage:
 *   <CreditExhaustionBanner
 *     error={exhaustionError}
 *     onUpgrade={handleUpgradeClick}
 *     onDismiss={handleDismiss}
 *   />
 */
export const CreditExhaustionBanner = ({
  error,
  onUpgrade,
  onDismiss,
  sx = {},
}) => {
  const { isCloud } = useDeploymentMode();
  const canManageBilling = useCanManageBilling();
  if (!error || !isCloud) return null;

  // A higher plan does not lift a budget. The message says who can raise it, so
  // whoever may not open Billing gets no button that ends there.
  const isBudget = error.errorCode === "BUDGET_PAUSED";
  const ctaText = isBudget
    ? "Manage budgets"
    : error.upgradeCta?.text || "Upgrade your plan";
  const title = isBudget
    ? "Usage paused by budget"
    : error.errorCode === "PAYMENT_REQUIRED"
      ? "Payment required"
      : error.dimension === "ai_credits"
        ? "Credits exhausted"
        : "Usage limit reached";

  return (
    <Alert
      severity="warning"
      icon={
        <Iconify
          icon="solar:wallet-money-bold"
          sx={{ width: 18, height: 18 }}
        />
      }
      onClose={onDismiss}
      action={
        (!isBudget || canManageBilling) && (
          <Button
            size="small"
            variant="outlined"
            color="warning"
            onClick={onUpgrade}
            sx={{ whiteSpace: "nowrap" }}
          >
            {ctaText}
          </Button>
        )
      }
      sx={{
        "& .MuiAlert-action": {
          pt: 0,
          alignItems: "center",
        },
        ...sx,
      }}
    >
      <AlertTitle>{title}</AlertTitle>
      <Typography variant="body2" color="text.secondary">
        {error.result || "This action exceeds your current usage allowance."}
      </Typography>
    </Alert>
  );
};

CreditExhaustionBanner.propTypes = {
  error: PropTypes.object,
  onUpgrade: PropTypes.func.isRequired,
  onDismiss: PropTypes.func.isRequired,
  sx: PropTypes.object,
};
