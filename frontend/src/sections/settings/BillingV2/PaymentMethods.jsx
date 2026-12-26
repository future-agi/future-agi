/**
 * Payment Methods — list, add, set-default, delete cards via Stripe,
 * plus optional Billing Profile details & editor (when rendered inside the
 * Stripe-grade top row of BillingPage).
 *
 * Card collection uses Stripe Checkout in `setup` mode: POST returns a
 * checkout_url; we redirect the browser to it. Stripe attaches the card
 * to the customer automatically and redirects back to ?card=added, where
 * a mount-time effect confirms the session before reporting success.
 */

import EmptyState from "src/components/empty-state";
import React, { useState, useCallback, useEffect, useRef, useId } from "react";
import PropTypes from "prop-types";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Box,
  Typography,
  Stack,
  Button,
  Chip,
  DialogTitle,
  DialogContent,
  DialogActions,
  IconButton,
  Skeleton,
  Alert,
  TextField,
} from "@mui/material";
import Section from "src/components/section";
import { useGatewayAdmin } from "src/sections/gateway/hooks/useGatewayAdmin";
import Iconify from "src/components/iconify";
import LoadFailedState from "src/components/load-failed-state";
import { ClosableDialog, ConfirmDialog } from "src/components/custom-dialog";
import { LoadingButton } from "@mui/lab";
import axios, { endpoints } from "src/utils/axios";
import { enqueueSnackbar } from "notistack";
import { useUpdateBillingSettings } from "src/hooks/use-billing-settings";
import { hasBillingV2DetailsWriteSupport } from "./retentionConstants";
import BillingCard from "./BillingCard";
import { creditKeys } from "./gateway-credits/api";
import { RELOAD_SETTINGS_KEY } from "./reloadSettings";
import { useRawBillingSettings } from "./useRawBillingSettings";

const BRAND_ICONS = {
  visa: "logos:visa",
  mastercard: "logos:mastercard",
  amex: "fontisto:american-express",
};

// Stripe sends the brand as a lowercase code ("visa"); show its name.
const BRAND_NAMES = {
  visa: "Visa",
  mastercard: "Mastercard",
  amex: "American Express",
  discover: "Discover",
  diners: "Diners Club",
  jcb: "JCB",
  unionpay: "UnionPay",
};

function brandName(brand) {
  if (!brand) return "Card";
  const code = String(brand).toLowerCase();
  return BRAND_NAMES[code] || code.charAt(0).toUpperCase() + code.slice(1);
}

function formatExpiry(month, year) {
  if (!month && !year) return "";
  const mm = String(month ?? "").padStart(2, "0");
  return `${mm}/${year ?? ""}`;
}

// Every member sees the card controls; changing a payment method needs an
// organization Owner or Admin, so below that they show disabled with this.
// The billing profile as the server sent it; nothing here is a placeholder
// shown as if it were the org's own details.
const EMPTY_PROFILE = Object.freeze({});

const CARD_EDIT_REASON =
  "Only an organization Owner or Admin can change payment methods.";

export default function PaymentMethods({ showBillingProfile = false }) {
  const { canEdit } = useGatewayAdmin();
  const reasonId = useId();
  const describedBy = canEdit ? undefined : reasonId;
  const [addDialogOpen, setAddDialogOpen] = useState(false);
  const [profileDialogOpen, setProfileDialogOpen] = useState(false);
  // The Remove dialog keeps naming its card while it fades out; the card is
  // let go only once the dialog has gone (see its onExited).
  const [deleteTarget, setDeleteTarget] = useState(null);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [cardError, setCardError] = useState("");
  const [cardLoading, setCardLoading] = useState(false);
  const [confirmationError, setConfirmationError] = useState("");
  const [confirmationLoading, setConfirmationLoading] = useState(false);
  const confirmationSession = useRef(null);
  const returnHandled = useRef(false);
  const queryClient = useQueryClient();

  const profileSupported =
    showBillingProfile && hasBillingV2DetailsWriteSupport();
  const hasProfileEndpoint =
    profileSupported && Boolean(endpoints?.stripe?.getBillingDetails);
  const { data: rawProfile } = useRawBillingSettings({
    enabled: hasProfileEndpoint,
  });
  const billingSettings = rawProfile || EMPTY_PROFILE;
  const headingId = useId();

  const [profileForm, setProfileForm] = useState({
    billing_email: billingSettings.billing_email || "",
    company_name: billingSettings.company_name || "",
    tax_id: billingSettings.tax_id || "",
    address: billingSettings.address || "",
  });

  useEffect(() => {
    if (!profileDialogOpen) {
      setProfileForm({
        billing_email: billingSettings.billing_email || "",
        company_name: billingSettings.company_name || "",
        tax_id: billingSettings.tax_id || "",
        address: billingSettings.address || "",
      });
    }
  }, [billingSettings, profileDialogOpen]);

  const updateProfileMutation = useUpdateBillingSettings({
    onSuccess: () => {
      setProfileDialogOpen(false);
      enqueueSnackbar("Billing details updated", { variant: "success" });
    },
    onError: (err) => {
      enqueueSnackbar(
        err?.result || err?.message || "Could not save billing details",
        { variant: "error" },
      );
    },
  });

  const {
    data: methods,
    isLoading,
    isError,
    refetch,
    isRefetching,
  } = useQuery({
    queryKey: ["v2-payment-methods"],
    queryFn: () => axios.get(endpoints.settings.v2.paymentMethods),
    select: (res) => (Array.isArray(res.data?.result) ? res.data.result : []),
  });

  // Automatic reload is agreed for one card, so both its forms on this page
  // show something else once the cards change.
  const refreshCards = useCallback(() => {
    for (const queryKey of [
      ["v2-payment-methods"],
      RELOAD_SETTINGS_KEY,
      creditKeys.all,
    ]) {
      queryClient.invalidateQueries({ queryKey });
    }
  }, [queryClient]);

  const setDefaultMutation = useMutation({
    mutationFn: (pmId) => {
      if (!canEdit) throw new Error("Organization Owner or Admin required");
      return axios.post(endpoints.settings.v2.paymentMethodDefault(pmId));
    },
    meta: { errorHandled: true },
    onSuccess: () => {
      refreshCards();
      enqueueSnackbar("Default payment method updated", { variant: "success" });
    },
    onError: (err) =>
      enqueueSnackbar(err?.result || "Failed to set default", {
        variant: "error",
      }),
  });

  const deleteMutation = useMutation({
    mutationFn: (pmId) => {
      if (!canEdit) throw new Error("Organization Owner or Admin required");
      return axios.delete(endpoints.settings.v2.paymentMethodDelete(pmId));
    },
    meta: { errorHandled: true },
    onSuccess: () => {
      refreshCards();
      setDeleteOpen(false);
      enqueueSnackbar("Payment method removed", { variant: "success" });
    },
    onError: (err) => {
      setDeleteOpen(false);
      enqueueSnackbar(err?.result || "Cannot remove this card", {
        variant: "error",
      });
    },
  });

  const handleAddCard = useCallback(async () => {
    if (!canEdit) return;
    setCardError("");
    setCardLoading(true);
    try {
      const res = await axios.post(
        endpoints.settings.v2.paymentMethodSetupIntent,
      );
      const checkoutUrl = res.data?.result?.checkout_url;
      if (!checkoutUrl) throw new Error("No checkout URL returned");
      window.location.href = checkoutUrl;
    } catch (err) {
      setCardError(err?.message || "Failed to start card setup");
      setCardLoading(false);
    }
  }, [canEdit]);

  const clearReturnParams = useCallback(() => {
    const params = new URLSearchParams(window.location.search);
    params.delete("card");
    params.delete("session_id");
    const qs = params.toString();
    const newUrl = `${window.location.pathname}${qs ? `?${qs}` : ""}${window.location.hash}`;
    window.history.replaceState(window.history.state, "", newUrl);
  }, []);

  const confirmCard = useCallback(async () => {
    if (!canEdit) return;
    setConfirmationError("");
    setConfirmationLoading(true);
    try {
      const res = await axios.put(endpoints.settings.v2.paymentMethods, {
        session_id: confirmationSession.current,
      });
      if (res.data?.status !== true || !res.data?.result?.payment_method_id) {
        throw new Error("Card confirmation was not accepted");
      }
      clearReturnParams();
      refreshCards();
      enqueueSnackbar(
        res.data.result.set_as_default
          ? "Card added. It is now your default card."
          : 'Card added. Your default card has not changed. To pay with the new card, press "Set default".',
        { variant: "success" },
      );
    } catch {
      setConfirmationError(
        "We couldn't confirm your card. Retry confirmation before using it for billing.",
      );
    } finally {
      setConfirmationLoading(false);
    }
  }, [canEdit, clearReturnParams, refreshCards]);

  // Keep return parameters until confirmation succeeds so reload can retry.
  // The ref prevents duplicate requests if the mount effect runs again.
  useEffect(() => {
    // A checkout return is a write too. Wait for selected-org authority;
    // workspace_admin and a home-org role do not grant billing access.
    if (!canEdit) return;
    const params = new URLSearchParams(window.location.search);
    const cardStatus = params.get("card");
    if (!cardStatus || returnHandled.current) return;
    returnHandled.current = true;

    if (cardStatus === "added") {
      confirmationSession.current = params.get("session_id");
      if (confirmationSession.current) {
        confirmCard();
      } else {
        setConfirmationError(
          "Missing card setup session. Please add your card again.",
        );
      }
    } else if (cardStatus === "cancelled") {
      clearReturnParams();
      enqueueSnackbar("Card setup cancelled", { variant: "info" });
    }
  }, [canEdit, clearReturnParams, confirmCard]);

  const cardHeading = (
    <Typography
      id={headingId}
      component="h2"
      variant="subtitle1"
      fontWeight={600}
      mb={2.5}
    >
      Payment method &amp; billing details
    </Typography>
  );

  // On Billing the loading and failed states sit inside the section's own
  // card, under its heading, never as a bare block in the page.
  if (isLoading) {
    const skeleton = <Skeleton variant="rounded" height={profileSupported ? 96 : 180} />;
    return profileSupported ? (
      <BillingCard aria-labelledby={headingId} aria-busy="true">
        {cardHeading}
        {skeleton}
      </BillingCard>
    ) : (
      skeleton
    );
  }

  if (isError && !methods) {
    const failed = (
      <LoadFailedState
        title="Payment methods couldn't be loaded"
        onRetry={refetch}
        retrying={isRefetching}
      />
    );
    return profileSupported ? (
      <BillingCard aria-labelledby={headingId}>
        {cardHeading}
        {failed}
      </BillingCard>
    ) : (
      failed
    );
  }

  const handleSaveProfile = () => {
    if (!canEdit || !hasBillingV2DetailsWriteSupport()) return;
    updateProfileMutation.mutate({
      billing_email: profileForm.billing_email.trim(),
      company_name: profileForm.company_name.trim(),
      tax_id: profileForm.tax_id.trim(),
      address: profileForm.address.trim(),
    });
  };

  const methodsBlock = (
    <Box minWidth={0}>
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        spacing={1}
        mb={2}
      >
        <Typography
          variant={profileSupported ? "subtitle2" : "subtitle1"}
          fontWeight={600}
        >
          Payment methods
        </Typography>
        <Stack direction="row" alignItems="center" spacing={1.5}>
          {!canEdit && (
            <Typography id={reasonId} variant="caption" color="text.secondary">
              {CARD_EDIT_REASON}
            </Typography>
          )}
          <Button
            variant="outlined"
            size="small"
            startIcon={<Iconify icon="solar:add-linear" />}
            onClick={() => setAddDialogOpen(true)}
            disabled={!canEdit}
            aria-describedby={describedBy}
            sx={{ flexShrink: 0 }}
          >
            Add Card
          </Button>
        </Stack>
      </Stack>

      {(confirmationError || confirmationLoading) && (
        <Alert
          severity={confirmationError ? "error" : "info"}
          sx={{ mb: 2 }}
          action={
            canEdit && confirmationError && confirmationSession.current ? (
              <Button size="small" onClick={confirmCard}>
                Retry confirmation
              </Button>
            ) : undefined
          }
        >
          {confirmationError || "Confirming your card…"}
        </Alert>
      )}

      {!methods || methods.length === 0 ? (
        <Section variant="panel" sx={{ p: 0 }}>
          <EmptyState
            icon="solar:card-linear"
            title="No payment methods yet"
            description="No payment methods on file. Add a card to enable paid features."
            action={
              <Button
                variant="contained"
                color="primary"
                size="small"
                onClick={() => setAddDialogOpen(true)}
                disabled={!canEdit}
                aria-describedby={describedBy}
              >
                Add card
              </Button>
            }
            sx={{ pt: 4, pb: 4 }}
          />
        </Section>
      ) : (
        <Stack spacing={1.5}>
          {!methods.some((pm) => pm.is_default) && (
            <Alert severity="warning" data-testid="no-default-card-notice">
              No default card. Choose one to use for payments.
            </Alert>
          )}
          {methods.map((pm) => {
            const brandIcon =
              BRAND_ICONS[pm.brand?.toLowerCase()] || "solar:card-linear";
            // Multicolour brand logos are drawn for a light ground; single-
            // colour icons draw in the text colour and need no plate.
            const onPlate = brandIcon.startsWith("logos:");
            return (
              <Section
                variant="panel"
                key={pm.id}
                data-testid="payment-method-row"
                sx={{ p: 2, borderRadius: 2 }}
              >
                <Stack
                  direction="row"
                  justifyContent="space-between"
                  alignItems="center"
                  spacing={1}
                >
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={1.5}
                    minWidth={0}
                  >
                    {onPlate ? (
                      <Box
                        data-testid="card-brand-plate"
                        sx={{
                          display: "inline-flex",
                          px: 0.5,
                          py: 0.25,
                          borderRadius: 0.5,
                          bgcolor: "common.white",
                          flexShrink: 0,
                        }}
                      >
                        <Iconify icon={brandIcon} width={25} />
                      </Box>
                    ) : (
                      <Iconify icon={brandIcon} width={25} />
                    )}
                    <Box minWidth={0}>
                      <Typography
                        sx={{
                          fontSize: 12,
                          fontWeight: 600,
                          fontVariantNumeric: "tabular-nums",
                        }}
                        noWrap
                      >
                        {brandName(pm.brand)} •••• {pm.last4}
                      </Typography>
                      <Typography
                        variant="caption"
                        color="text.secondary"
                        sx={{ fontVariantNumeric: "tabular-nums" }}
                      >
                        Exp {formatExpiry(pm.exp_month, pm.exp_year)}
                      </Typography>
                    </Box>
                    {pm.is_default && (
                      <Chip
                        label="Default"
                        size="small"
                        color="primary"
                        variant="outlined"
                      />
                    )}
                  </Stack>
                  <Stack direction="row" spacing={0.5} flexShrink={0}>
                    {!pm.is_default && (
                      <Button
                        size="small"
                        variant="text"
                        onClick={() => setDefaultMutation.mutate(pm.id)}
                        disabled={!canEdit || setDefaultMutation.isPending}
                        aria-describedby={describedBy}
                      >
                        Set default
                      </Button>
                    )}
                    <IconButton
                      size="small"
                      onClick={() => {
                        setDeleteTarget(pm);
                        setDeleteOpen(true);
                      }}
                      title="Remove card"
                      disabled={!canEdit}
                      aria-describedby={describedBy}
                    >
                      <Iconify icon="solar:trash-bin-trash-linear" width={18} />
                    </IconButton>
                  </Stack>
                </Stack>
              </Section>
            );
          })}
        </Stack>
      )}

    </Box>
  );

  const profileRow = (label, value, muted = false) => (
    <Stack
      direction="row"
      justifyContent="space-between"
      alignItems="baseline"
      spacing={2}
    >
      <Typography variant="caption" color="text.secondary" flexShrink={0}>
        {label}
      </Typography>
      <Typography
        variant="body2"
        fontWeight={500}
        color={muted ? "text.secondary" : "text.primary"}
        noWrap
        title={muted ? undefined : value}
      >
        {value}
      </Typography>
    </Stack>
  );

  const profileBlock = profileSupported ? (
    <Box data-testid="billing-profile-summary" minWidth={0}>
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        spacing={1}
        mb={2}
      >
        <Typography variant="subtitle2" fontWeight={600}>
          Billing details
        </Typography>
        <Button
          variant="outlined"
          size="small"
          onClick={() => setProfileDialogOpen(true)}
          disabled={!canEdit}
          aria-describedby={describedBy}
          data-testid="edit-billing-details-btn"
          sx={{ flexShrink: 0 }}
        >
          Edit billing details
        </Button>
      </Stack>
      <Stack spacing={1}>
        {profileRow(
          "Billing email",
          billingSettings.billing_email || "Not set",
          !billingSettings.billing_email,
        )}
        {profileRow(
          "Company",
          billingSettings.company_name || "Not set",
          !billingSettings.company_name,
        )}
        {profileRow(
          "Tax ID",
          billingSettings.tax_id || "Not set",
          !billingSettings.tax_id,
        )}
        {profileRow(
          "Address",
          billingSettings.address || "Not set",
          !billingSettings.address,
        )}
      </Stack>
    </Box>
  ) : null;

  const dialogs = (
    <>
      {/* Edit Billing Profile Dialog */}
      {profileSupported && (
        <ClosableDialog
          open={canEdit && profileDialogOpen}
          onClose={() => {
            if (updateProfileMutation.isPending) return;
            setProfileDialogOpen(false);
          }}
          maxWidth="xs"
          fullWidth
        >
          <DialogTitle>Edit billing details</DialogTitle>
          <DialogContent>
            <Stack spacing={2} mt={1}>
              <TextField
                label="Billing email"
                type="email"
                size="small"
                fullWidth
                value={profileForm.billing_email}
                onChange={(e) =>
                  setProfileForm((prev) => ({
                    ...prev,
                    billing_email: e.target.value,
                  }))
                }
                placeholder="billing@company.com"
              />
              <TextField
                label="Company name"
                size="small"
                fullWidth
                value={profileForm.company_name}
                onChange={(e) =>
                  setProfileForm((prev) => ({
                    ...prev,
                    company_name: e.target.value,
                  }))
                }
                placeholder="Acme, Inc."
              />
              <TextField
                label="Tax ID (VAT / EIN)"
                size="small"
                fullWidth
                value={profileForm.tax_id}
                onChange={(e) =>
                  setProfileForm((prev) => ({
                    ...prev,
                    tax_id: e.target.value,
                  }))
                }
                placeholder="Optional"
              />
              <TextField
                label="Billing address"
                size="small"
                fullWidth
                multiline
                minRows={2}
                value={profileForm.address}
                onChange={(e) =>
                  setProfileForm((prev) => ({
                    ...prev,
                    address: e.target.value,
                  }))
                }
                placeholder="Optional"
              />
            </Stack>
          </DialogContent>
          <DialogActions>
            <Button
              onClick={() => setProfileDialogOpen(false)}
              disabled={updateProfileMutation.isPending}
            >
              Cancel
            </Button>
            <LoadingButton
              variant="contained"
              size="small"
              loading={updateProfileMutation.isPending}
              onClick={handleSaveProfile}
              data-testid="save-billing-details-btn"
            >
              Save details
            </LoadingButton>
          </DialogActions>
        </ClosableDialog>
      )}

      {/* Add Card Dialog */}
      <ConfirmDialog
        open={canEdit && addDialogOpen}
        onClose={() => {
          // The redirect to Stripe is under way; stay until it leaves.
          if (cardLoading) return;
          setAddDialogOpen(false);
          setCardError("");
        }}
        closeDisabled={cardLoading}
        title="Add Payment Method"
        content={
          <>
            You&apos;ll be redirected to Stripe to securely enter your card
            details.
            {cardError && (
              <Alert severity="error" sx={{ mt: 2 }}>
                {cardError}
              </Alert>
            )}
          </>
        }
        action={
          <LoadingButton
            size="small"
            variant="contained"
            color="primary"
            loading={cardLoading}
            onClick={handleAddCard}
          >
            Add Card
          </LoadingButton>
        }
      />

      {/* Delete Confirmation Dialog */}
      <ConfirmDialog
        open={canEdit && deleteOpen}
        onClose={() => {
          if (deleteMutation.isPending) return;
          setDeleteOpen(false);
        }}
        // Once it has gone, however it closed (a role change included), the
        // dialog forgets its card and stays shut.
        TransitionProps={{
          onExited: () => {
            setDeleteTarget(null);
            setDeleteOpen(false);
          },
        }}
        closeDisabled={deleteMutation.isPending}
        title="Remove Payment Method?"
        content={
          deleteTarget?.is_default
            ? `Remove ${brandName(deleteTarget?.brand)} •••• ${deleteTarget?.last4 ?? ""}? This is your default card. Choose another default, or future payments may fail. This cannot be undone.`
            : `Remove ${brandName(deleteTarget?.brand)} •••• ${deleteTarget?.last4 ?? ""}? This cannot be undone.`
        }
        action={
          <LoadingButton
            size="small"
            variant="contained"
            color="error"
            loading={deleteMutation.isPending}
            onClick={() => {
              if (canEdit && deleteOpen && deleteTarget)
                deleteMutation.mutate(deleteTarget.id);
            }}
          >
            Remove
          </LoadingButton>
        }
      />
    </>
  );

  if (profileSupported) {
    return (
      <BillingCard
        aria-labelledby={headingId}
        data-testid="payment-and-billing-card"
      >
        {cardHeading}
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "1fr",
              md: "minmax(0, 1fr) minmax(0, 1fr)",
            },
            gap: { xs: 3, md: 4 },
            alignItems: "start",
          }}
        >
          {methodsBlock}
          {profileBlock}
        </Box>
        {dialogs}
      </BillingCard>
    );
  }

  return (
    <Box>
      {methodsBlock}
      {dialogs}
    </Box>
  );
}

PaymentMethods.propTypes = {
  showBillingProfile: PropTypes.bool,
};
