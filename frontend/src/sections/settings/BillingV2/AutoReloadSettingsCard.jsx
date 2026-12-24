import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  FormControlLabel,
  Link,
  Skeleton,
  Stack,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import LoadFailedState from "src/components/load-failed-state";
import Section from "src/components/section";
import axios from "src/utils/axios";
import { fCurrency } from "src/utils/format-number";
import { getBillingV2Endpoint, getHttpStatus } from "./retentionConstants";

const AUTO_RELOAD_ENDPOINT = () => getBillingV2Endpoint("autoReload");

// Reasons the server stores when a reload charge fails and turns it off.
// Stripe card codes (card_declined, insufficient_funds, ...) mean a decline.
const GENERIC_FAILURE_REASON =
  /^(settings_changed|payment_intent_|stripe_refused_)/;

function reloadFailureMessage(reason) {
  if (reason === "payment_method_removed") {
    return "Automatic reload was turned off because the card it charged was removed. Turn it back on to use your default card.";
  }
  if (reason === "authentication_required") {
    return "Automatic reload was turned off because your bank asked to confirm the last automatic charge. Add credits manually or use another card, then turn automatic reload back on.";
  }
  if (GENERIC_FAILURE_REASON.test(reason)) {
    return "Automatic reload was turned off because the last automatic charge did not go through. Check your payment method, then turn automatic reload back on.";
  }
  return "Automatic reload was turned off because your card was declined. Update your payment method, then turn automatic reload back on.";
}

// The card and the daily limits of a reload that is on.
function runningReloadText(data) {
  const parts = [];
  if (data.reload_payment_method?.last4) {
    parts.push(
      `Charges your card ending in ${data.reload_payment_method.last4}.`,
    );
  }
  if (data.daily_count_cap && data.daily_amount_cap_usd != null) {
    const count = data.daily_count_cap;
    parts.push(
      `At most ${count} ${count === 1 ? "reload" : "reloads"} and ${fCurrency(data.daily_amount_cap_usd)} a day.`,
    );
  }
  return parts.join(" ");
}

// Reload keeps charging the card it was agreed for, not a newer default card.
const chargesOtherCard = (data) =>
  Boolean(
    data.enabled &&
      data.reload_payment_method?.id &&
      data.default_payment_method_id &&
      data.reload_payment_method.id !== data.default_payment_method_id,
  );

const DEFAULT_CONSENT_VERSION = "auto-reload-v1";
const DEFAULT_CONSENT_TERMS =
  "I authorize Future AGI to charge my saved payment method for the selected auto-reload amount whenever my credit balance is at or below the selected threshold, subject to configured limits.";

export default function AutoReloadSettingsCard() {
  const queryClient = useQueryClient();

  const { data, isLoading, error, refetch, isRefetching } = useQuery({
    queryKey: ["v2-auto-reload"],
    queryFn: () => axios.get(AUTO_RELOAD_ENDPOINT()),
    select: (res) => res?.data?.result ?? null,
    retry: false,
    meta: { errorHandled: true },
  });

  const [enabled, setEnabled] = useState(false);
  const [thresholdUsd, setThresholdUsd] = useState("5");
  const [amountUsd, setAmountUsd] = useState("25");
  const [consentAccepted, setConsentAccepted] = useState(false);
  const [errorMessage, setErrorMessage] = useState("");

  useEffect(() => {
    if (!data) return;
    setEnabled(Boolean(data.enabled));
    if (data.threshold_usd != null) {
      setThresholdUsd(String(data.threshold_usd));
    }
    if (data.amount_usd != null) {
      setAmountUsd(String(data.amount_usd));
    }
    setConsentAccepted(Boolean(data.enabled) && !chargesOtherCard(data));
  }, [data]);

  const saveMutation = useMutation({
    mutationFn: (payload) => axios.put(AUTO_RELOAD_ENDPOINT(), payload),
    onSuccess: (res) => {
      const updated = res?.data?.result;
      setErrorMessage("");
      queryClient.setQueryData(["v2-auto-reload"], res);
      queryClient.invalidateQueries({ queryKey: ["v2-auto-reload"] });
      enqueueSnackbar(
        updated?.enabled
          ? "Automatic credit reload enabled"
          : "Automatic credit reload disabled",
        { variant: "success" },
      );
    },
    onError: (err) => {
      const msg =
        err?.response?.data?.result ||
        err?.response?.data?.message ||
        err?.message ||
        "Could not update automatic credit reload settings.";
      setErrorMessage(typeof msg === "string" ? msg : "Validation failed.");
    },
  });

  if (isLoading) {
    return <Skeleton variant="rounded" height={160} />;
  }

  if (!data) {
    // Not served here, or not for this person: no card. Any other failure has
    // to say so, or it reads as "nothing is set".
    if (!error || [403, 404, 501].includes(getHttpStatus(error))) return null;
    return (
      <LoadFailedState
        title="Automatic credit reload couldn't be loaded"
        onRetry={refetch}
        retrying={isRefetching}
      />
    );
  }

  const consentVersion = data.consent_version || DEFAULT_CONSENT_VERSION;
  const consentTerms = data.consent_terms || DEFAULT_CONSENT_TERMS;
  const minAmount = data.min_amount_usd ?? 25;
  const minThreshold = data.min_threshold_usd ?? 5;
  const hasPaymentMethod = data.has_payment_method !== false;
  const isManagedModelsDisabled =
    data.gateway_warning === "managed_models_disabled";
  const isAutoReloadUnavailable =
    data.available === false ||
    data.auto_reload_available === false ||
    isManagedModelsDisabled;
  const lastFailureReason =
    !isAutoReloadUnavailable && !data.enabled ? data.last_failure_reason : null;

  const handleSave = () => {
    setErrorMessage("");
    if (enabled) {
      if (!consentAccepted) {
        setErrorMessage(
          `Accept the automatic reload authorization (${consentVersion}) before saving.`,
        );
        return;
      }
      const parsedThreshold = Number(thresholdUsd);
      const parsedAmount = Number(amountUsd);
      if (!Number.isFinite(parsedThreshold) || parsedThreshold < minThreshold) {
        setErrorMessage(
          `Threshold must be at least ${fCurrency(minThreshold)}.`,
        );
        return;
      }
      if (!Number.isFinite(parsedAmount) || parsedAmount < minAmount) {
        setErrorMessage(
          `Reload amount must be at least ${fCurrency(minAmount)}.`,
        );
        return;
      }
      saveMutation.mutate({
        enabled: true,
        threshold_usd: parsedThreshold,
        amount_usd: parsedAmount,
        consent_version: consentVersion,
        ...(data.default_payment_method_id
          ? { payment_method_id: data.default_payment_method_id }
          : {}),
      });
      return;
    }

    saveMutation.mutate({
      enabled: false,
      threshold_usd: null,
      amount_usd: null,
    });
  };

  return (
    <Section variant="panel" data-testid="auto-reload-card">
      <Stack
        direction={{ xs: "column", sm: "row" }}
        justifyContent="space-between"
        alignItems={{ xs: "flex-start", sm: "center" }}
        spacing={1.5}
        mb={2}
      >
        <Box>
          <Stack direction="row" spacing={1} alignItems="center">
            <Typography variant="subtitle1" fontWeight={600}>
              Automatic Credit Reload
            </Typography>
            <Chip
              label={data.enabled ? "Enabled" : "Off"}
              size="small"
              color={data.enabled ? "success" : "default"}
              variant="outlined"
            />
          </Stack>
          <Typography variant="body2" color="text.secondary">
            Automatically top up your credit wallet when your balance drops to
            or below your threshold. Your single credit wallet (including $10
            sign-up + $10 card-verified credits on your first organization)
            applies across all platform usage.
          </Typography>
        </Box>
        <FormControlLabel
          control={
            <Switch
              checked={enabled}
              disabled={isAutoReloadUnavailable}
              onChange={(e) => {
                setEnabled(e.target.checked);
                setErrorMessage("");
              }}
              inputProps={{
                "aria-label": isAutoReloadUnavailable
                  ? "Enable automatic credit reload (unavailable)"
                  : "Enable automatic credit reload",
              }}
            />
          }
          label={
            isAutoReloadUnavailable
              ? "Unavailable"
              : enabled
                ? "On"
                : "Off"
          }
        />
      </Stack>

      {isAutoReloadUnavailable && (
        <Alert severity="info" sx={{ mb: 2 }}>
          {isManagedModelsDisabled
            ? "Automatic credit reload is unavailable while no Future AGI models are served."
            : "Automatic credit reload is unavailable in this deployment."}
        </Alert>
      )}

      {lastFailureReason && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          {reloadFailureMessage(lastFailureReason)}
        </Alert>
      )}

      {errorMessage && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {errorMessage}
        </Alert>
      )}

      {!isAutoReloadUnavailable && data.enabled && runningReloadText(data) && (
        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
          {runningReloadText(data)}
        </Typography>
      )}

      {!isAutoReloadUnavailable && enabled && chargesOtherCard(data) && (
        <Alert severity="info" sx={{ mb: 2 }}>
          This is not your default card. To charge your default card instead,
          accept the authorization below and save.
        </Alert>
      )}

      {enabled && !hasPaymentMethod && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          <Link
            component="button"
            type="button"
            underline="always"
            color="inherit"
            onClick={() => {
              document
                .getElementById("billing-payment-methods")
                ?.scrollIntoView({ behavior: "smooth", block: "start" });
            }}
            sx={{
              fontWeight: 600,
              verticalAlign: "baseline",
              textAlign: "left",
            }}
          >
            Add a default payment method below
          </Link>{" "}
          before enabling automatic credit reload.
        </Alert>
      )}

      {enabled && (
        <Stack spacing={2} mb={2}>
          <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
            <TextField
              label="Reload when balance is at or below (USD)"
              type="number"
              size="small"
              fullWidth
              value={thresholdUsd}
              onChange={(e) => setThresholdUsd(e.target.value)}
              inputProps={{ min: minThreshold, step: "1" }}
            />
            <TextField
              label="Auto-reload amount (USD)"
              type="number"
              size="small"
              fullWidth
              value={amountUsd}
              onChange={(e) => setAmountUsd(e.target.value)}
              inputProps={{ min: minAmount, step: "5" }}
            />
          </Stack>

          <FormControlLabel
            control={
              <Checkbox
                checked={consentAccepted}
                onChange={(e) => setConsentAccepted(e.target.checked)}
                inputProps={{ "aria-label": "Authorize automatic credit reload" }}
              />
            }
            label={
              <Typography variant="caption" color="text.secondary">
                {consentTerms}
              </Typography>
            }
          />
        </Stack>
      )}

      <Stack direction="row" justifyContent="flex-end">
        <Button
          variant="contained"
          size="small"
          onClick={handleSave}
          disabled={
            isAutoReloadUnavailable ||
            saveMutation.isPending ||
            (enabled && !hasPaymentMethod)
          }
        >
          {saveMutation.isPending ? "Saving..." : "Save auto-reload settings"}
        </Button>
      </Stack>
    </Section>
  );
}
