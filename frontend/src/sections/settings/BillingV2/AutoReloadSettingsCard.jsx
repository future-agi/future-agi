import { useEffect, useId, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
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
import { useGatewayAdmin } from "src/sections/gateway/hooks/useGatewayAdmin";
import { rangeError, rangeText } from "./amountRange";
import { creditKeys } from "./gateway-credits/api";
import { CARD_UNREADABLE_TEXT } from "./gateway-credits/autoReloadConsent";
import {
  agreementStands,
  reloadChargesFrom,
  reloadReasonText,
} from "./reloadReason";
import {
  cardsUnread,
  dailyLimitText,
  nextCard,
  nextLimitText,
  RELOAD_SETTINGS_KEY,
  reloadSettingsEndpoint,
  useReloadSettings,
} from "./reloadSettings";
import { getHttpStatus } from "./retentionConstants";

// The card and the daily limits of a reload that is on.
function runningReloadText(data) {
  const parts = [];
  // A reload from before these settings names no card here and has no daily
  // limits: what holds after a save is said below.
  if (!data.reload_payment_method) return "";
  if (data.reload_payment_method.last4) {
    parts.push(
      `Charges your card ending in ${data.reload_payment_method.last4}.`,
    );
  }
  const limits = dailyLimitText(
    data.daily_count_cap,
    data.daily_amount_cap_usd,
  );
  if (limits) parts.push(limits);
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

function agreedCardText(data) {
  const last4 = data.reload_payment_method?.last4;
  const card = last4 ? `your card ending in ${last4}` : "a card";
  return `Automatic reload was agreed for ${card}, which is not your default card.`;
}

const DEFAULT_CONSENT_VERSION = "auto-reload-v1";
const DEFAULT_CONSENT_TERMS =
  "I authorize Future AGI to charge my saved payment method for the selected auto-reload amount whenever my credit balance is at or below the selected threshold, subject to configured limits.";

const RELOAD_EDIT_REASON =
  "Only an organization Owner or Admin can change automatic credit reload.";

export default function AutoReloadSettingsCard() {
  const queryClient = useQueryClient();
  const { canEdit } = useGatewayAdmin();
  const reasonId = useId();
  const describedBy = canEdit ? undefined : reasonId;

  // Left out where there is nothing to explain: a field is then described by
  // its limits.
  const reasonProps = canEdit ? {} : { "aria-describedby": reasonId };

  const { data, isLoading, error, refetch, isRefetching } = useReloadSettings();

  const [enabled, setEnabled] = useState(false);
  const [thresholdUsd, setThresholdUsd] = useState("5");
  const [amountUsd, setAmountUsd] = useState("25");
  const [consentAccepted, setConsentAccepted] = useState(false);
  const [errorMessage, setErrorMessage] = useState("");

  // Only a change of what is saved replaces what somebody typed. The settings
  // are also read again when a card changes on the same page.
  const saved = data ? Boolean(data.enabled) : null;
  const savedThreshold = data?.threshold_usd;
  const savedAmount = data?.amount_usd;
  useEffect(() => {
    if (saved === null) return;
    setEnabled(saved);
    if (savedThreshold != null) setThresholdUsd(String(savedThreshold));
    if (savedAmount != null) setAmountUsd(String(savedAmount));
  }, [saved, savedThreshold, savedAmount]);

  useEffect(() => {
    if (!data) return;
    // Given before, for this card, by a person whose word still counts.
    setConsentAccepted(
      Boolean(data.enabled && data.reload_payment_method) &&
        agreementStands(data.idle_reason) &&
        !chargesOtherCard(data),
    );
  }, [data]);

  const saveMutation = useMutation({
    mutationFn: (payload) => axios.put(reloadSettingsEndpoint(), payload),
    onSuccess: (res) => {
      const updated = res?.data?.result;
      setErrorMessage("");
      queryClient.setQueryData(RELOAD_SETTINGS_KEY, res);
      queryClient.invalidateQueries({ queryKey: RELOAD_SETTINGS_KEY });
      // The form of the gateway credits shows the same reload.
      queryClient.invalidateQueries({ queryKey: creditKeys.all });
      enqueueSnackbar(
        updated?.enabled
          ? "Automatic credit reload enabled"
          : "Automatic credit reload disabled",
        { variant: "success" },
      );
    },
    onError: (err) => {
      // The shared client rejects with the response body itself.
      const msg =
        err?.result ||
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
  const amountRange = {
    min: data.min_amount_usd ?? 25,
    max: data.max_amount_usd,
  };
  // In whole cents, unlike in the credits form: this endpoint takes no more.
  const thresholdRange = {
    min: data.min_threshold_usd ?? 5,
    max: data.max_threshold_usd,
  };
  const amountError = rangeError(
    amountUsd,
    amountRange,
    "Reload amount must be",
  );
  const thresholdError = rangeError(
    thresholdUsd,
    thresholdRange,
    "Threshold must be",
  );
  const hasPaymentMethod = data.has_payment_method !== false;
  const isManagedModelsDisabled =
    data.gateway_warning === "managed_models_disabled";
  const isAutoReloadUnavailable =
    data.available === false ||
    data.auto_reload_available === false ||
    isManagedModelsDisabled;
  const reasonText = isAutoReloadUnavailable
    ? ""
    : reloadReasonText(
        data.enabled ? data.idle_reason : data.last_failure_reason,
        {
          enabled: data.enabled,
          canTurnOn: canEdit,
          hasCard: hasPaymentMethod,
        },
      );
  const runningText =
    isAutoReloadUnavailable || !data.enabled || !agreementStands(data.idle_reason)
      ? ""
      : runningReloadText(data);

  // Said before anybody agrees, unless the save changes neither the card nor the
  // limits that `runningText` names.
  const unread = cardsUnread(data);
  const last4 = nextCard(data)?.last4;
  const changesTerms =
    !runningText ||
    chargesOtherCard(data) ||
    Number(amountUsd) !== Number(data.amount_usd);
  const from = reloadChargesFrom(data.enabled ? data.idle_reason : null);
  const nextText =
    last4 && changesTerms && !amountError && !thresholdError
      ? `${from}, a reload charges your card ending in ${last4}. ${nextLimitText(data, amountUsd)}`.trim()
      : "";

  const handleSave = () => {
    setErrorMessage("");
    if (enabled) {
      if (!consentAccepted) {
        setErrorMessage(
          `Accept the automatic reload authorization (${consentVersion}) before saving.`,
        );
        return;
      }
      if (thresholdError || amountError) {
        setErrorMessage(thresholdError || amountError);
        return;
      }
      saveMutation.mutate({
        enabled: true,
        threshold_usd: Number(thresholdUsd),
        amount_usd: Number(amountUsd),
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
            or below your threshold. Your single credit wallet applies across
            all platform usage.
          </Typography>
          {!canEdit && (
            <Typography id={reasonId} variant="caption" color="text.secondary">
              {RELOAD_EDIT_REASON}
            </Typography>
          )}
        </Box>
        <FormControlLabel
          control={
            <Switch
              checked={enabled}
              disabled={!canEdit || isAutoReloadUnavailable}
              onChange={(e) => {
                setEnabled(e.target.checked);
                setErrorMessage("");
              }}
              inputProps={{
                "aria-label": isAutoReloadUnavailable
                  ? "Enable automatic credit reload (unavailable)"
                  : "Enable automatic credit reload",
                "aria-describedby": describedBy,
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

      {reasonText && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          {reasonText}
        </Alert>
      )}

      {errorMessage && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {errorMessage}
        </Alert>
      )}

      {runningText && (
        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
          {runningText}
        </Typography>
      )}

      {canEdit && !isAutoReloadUnavailable && enabled && chargesOtherCard(data) && (
        <Alert severity="info" sx={{ mb: 2 }}>
          {agreedCardText(data)} The next change you save moves automatic
          reload to your default card, so it needs the authorization below.
        </Alert>
      )}

      {enabled && unread && !isAutoReloadUnavailable && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          {CARD_UNREADABLE_TEXT}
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
              disabled={!canEdit}
              inputProps={{
                min: thresholdRange.min,
                max: thresholdRange.max,
                step: "1",
                ...reasonProps,
              }}
              error={!!thresholdError}
              helperText={rangeText(thresholdRange)}
            />
            <TextField
              label="Auto-reload amount (USD)"
              type="number"
              size="small"
              fullWidth
              value={amountUsd}
              onChange={(e) => setAmountUsd(e.target.value)}
              disabled={!canEdit}
              inputProps={{
                min: amountRange.min,
                max: amountRange.max,
                step: "5",
                ...reasonProps,
              }}
              error={!!amountError}
              helperText={rangeText(amountRange)}
            />
          </Stack>

          <FormControlLabel
            control={
              <Checkbox
                checked={consentAccepted}
                onChange={(e) => setConsentAccepted(e.target.checked)}
                disabled={!canEdit}
                inputProps={{
                  "aria-label": "Authorize automatic credit reload",
                  "aria-describedby": describedBy,
                }}
              />
            }
            label={
              <Typography variant="caption" color="text.secondary">
                {consentTerms}
              </Typography>
            }
          />
          {nextText && !isAutoReloadUnavailable && (
            <Typography variant="body2">{nextText}</Typography>
          )}
        </Stack>
      )}

      <Stack direction="row" justifyContent="flex-end">
        <Button
          variant="contained"
          size="small"
          onClick={handleSave}
          aria-describedby={describedBy}
          disabled={
            !canEdit ||
            isAutoReloadUnavailable ||
            saveMutation.isPending ||
            (enabled && (!hasPaymentMethod || unread))
          }
        >
          {saveMutation.isPending ? "Saving..." : "Save auto-reload settings"}
        </Button>
      </Stack>
    </Section>
  );
}
