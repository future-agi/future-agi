import { LoadingButton } from "@mui/lab";
import {
  Alert,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import { ClosableDialog } from "src/components/custom-dialog";
import { useGatewayCreditSummary } from "src/sections/settings/BillingV2/gateway-credits/api";
import { formatBalance } from "src/sections/settings/BillingV2/gateway-credits/format";
import { otherChanges } from "src/sections/settings/PricingV3/planChange";
import { fCurrency } from "src/utils/format-number";

// Without a preview nobody knows here which kind of plan it is.
const HOW_PLANS_END =
  "The day your plan ends can't be shown here. Team, Business and the older add-ons stay active until the paid period ends. The older Pay-as-you-go plan ends at once.";

const ConfirmDowngrade = ({
  open,
  onClose,
  onExited,
  onConfirm,
  isLoading,
  preview = null,
  previewLoading = false,
  previewError = null,
  previewUnavailable = false,
  removedAddonsNotice = null,
}) => {
  const targetLabel = preview?.target_plan_display_name || "Developer";
  const { data: credits } = useGatewayCreditSummary({ enabled: Boolean(open) });
  const removedAddons = Array.isArray(preview?.removed_addons)
    ? preview.removed_addons
    : [];
  const lostFeatures = otherChanges(preview);
  const effectiveDate =
    preview?.effective_date || preview?.next_renewal_date || null;

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      TransitionProps={{ onExited }}
      fullWidth
      maxWidth="sm"
      aria-labelledby="confirm-dialog-title"
      aria-describedby="confirm-dialog-description"
    >
      <DialogTitle
        id="confirm-dialog-title"
        sx={{
          gap: "10px",
          display: "flex",
          flexDirection: "column",
          padding: 2,
        }}
      >
        <Typography variant="h6">Switch to {targetLabel} plan?</Typography>
      </DialogTitle>

      <DialogContent id="confirm-dialog-description">
        {previewLoading ? (
          <Stack spacing={1.5} py={1}>
            <Skeleton variant="rounded" height={40} />
            <Skeleton variant="rounded" height={32} />
          </Stack>
        ) : preview ? (
          <Stack spacing={1.5} data-testid="downgrade-preview-details">
            <Stack
              direction="row"
              justifyContent="space-between"
              alignItems="baseline"
            >
              <Typography variant="body2" color="text.secondary">
                Charged today
              </Typography>
              <Typography
                variant="subtitle1"
                fontWeight={600}
                sx={{ fontVariantNumeric: "tabular-nums" }}
              >
                {fCurrency(preview.estimated_charge_today_usd ?? 0)}
              </Typography>
            </Stack>
            {/* Developer has no next charge, only a day on which the paid
                plan ends. */}
            {effectiveDate && (
              <Stack
                direction="row"
                justifyContent="space-between"
                alignItems="baseline"
              >
                <Typography variant="caption" color="text.secondary">
                  {preview.next_renewal_date
                    ? "Next charge date"
                    : "Current plan ends"}
                </Typography>
                <Typography variant="caption" fontWeight={600}>
                  {preview.next_renewal_date
                    ? `${preview.next_renewal_date} (${fCurrency(preview.recurring_usd ?? 0)}/mo)`
                    : effectiveDate}
                </Typography>
              </Stack>
            )}
            {preview.proration_note && (
              <Typography variant="caption" color="text.secondary">
                {preview.proration_note}
              </Typography>
            )}
            {/* Credits belong to the organization, not to the plan. The usage
                of the running month is still paid from them. */}
            {Number(credits?.available_usd) > 0 && (
              <Typography
                variant="caption"
                color="text.secondary"
                data-testid="downgrade-credits-kept"
              >
                {`Credits left today: ${formatBalance(credits.available_usd)}. Usage until your plan ends can still use them. What is left then stays yours on ${targetLabel}.`}
              </Typography>
            )}
            {removedAddons.length > 0 && (
              <Alert severity="warning" data-testid="downgrade-removed-addons">
                <Typography variant="subtitle2" fontWeight={600} mb={0.5}>
                  Add-ons removed
                </Typography>
                {removedAddons.map((addon) => (
                  <Typography
                    key={addon.addon || addon.display_name}
                    variant="caption"
                    display="block"
                  >
                    {addon.display_name}
                    {addon.effective_date || effectiveDate
                      ? ` — ends ${addon.effective_date || effectiveDate}`
                      : ""}
                    {addon.reason ? ` (${addon.reason})` : ""}
                  </Typography>
                ))}
              </Alert>
            )}
            {removedAddonsNotice}
            {lostFeatures.length > 0 && (
              <Box data-testid="downgrade-lost-features">
                <Typography variant="caption" fontWeight={600} display="block">
                  Changes effective {effectiveDate || "at period end"}:
                </Typography>
                {lostFeatures.map((item) => (
                  <Typography
                    key={item}
                    variant="caption"
                    color="text.secondary"
                    display="block"
                  >
                    • {item}
                  </Typography>
                ))}
              </Box>
            )}
          </Stack>
        ) : previewError ? (
          <Alert severity="error" data-testid="downgrade-preview-error">
            {previewError}
          </Alert>
        ) : previewUnavailable ? (
          <Alert severity="info" data-testid="downgrade-preview-fallback">
            {HOW_PLANS_END}
          </Alert>
        ) : (
          <Typography variant="body2" color="text.secondary">
            {HOW_PLANS_END}
          </Typography>
        )}
      </DialogContent>

      <DialogActions sx={{ padding: 2 }}>
        <Button onClick={onClose} variant="outlined">
          Keep my current plan
        </Button>

        <LoadingButton
          loading={isLoading || previewLoading}
          disabled={
            isLoading ||
            previewLoading ||
            Boolean(previewError) ||
            (!preview && !previewUnavailable)
          }
          onClick={onConfirm}
          variant="outlined"
          autoFocus
          color="error"
        >
          Downgrade Plan
        </LoadingButton>
      </DialogActions>
    </ClosableDialog>
  );
};

ConfirmDowngrade.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  // The closing animation has ended.
  onExited: PropTypes.func,
  onConfirm: PropTypes.func,
  isLoading: PropTypes.bool,
  preview: PropTypes.object,
  previewLoading: PropTypes.bool,
  previewError: PropTypes.string,
  previewUnavailable: PropTypes.bool,
  removedAddonsNotice: PropTypes.node,
};

export default ConfirmDowngrade;
