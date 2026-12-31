import React, { useEffect, useId, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import FormControl from "@mui/material/FormControl";
import FormControlLabel from "@mui/material/FormControlLabel";
import FormLabel from "@mui/material/FormLabel";
import Radio from "@mui/material/Radio";
import RadioGroup from "@mui/material/RadioGroup";
import Stack from "@mui/material/Stack";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { enqueueSnackbar } from "notistack";

import Section from "src/components/section";

import { rangeError, rangeText } from "../amountRange";
import { reloadReasonText } from "../reloadReason";
import {
  cardsUnread,
  chargedCardGone,
  earlierReloadOn,
  nextCard,
  nextLimitText,
  useReloadSettings,
} from "../reloadSettings";
import { hasVisibleWallet } from "../useCentralBilling";
import { useSaveCreditSettings, useSummaryInStep } from "./api";
import {
  AUTO_RELOAD_CONSENT_TERMS,
  AUTO_RELOAD_CONSENT_VERSION,
  AUTO_RELOAD_NOT_RUNNING_TEXT,
  AUTO_RELOAD_TURN_OFF_TO_SAVE,
  AUTO_RELOAD_UNAVAILABLE_TEXT,
  autoReloadUnavailable,
  CARD_MISSING_TEXT,
  CARD_READING_TEXT,
  CARD_UNREADABLE_TEXT,
  CONSENT_CHECKBOX_LABEL,
  CONSENT_EVERY_SAVE_NOTE,
  CONSENT_INCOMPLETE_TEXT,
  CONSENT_NOT_ACKNOWLEDGED_ERROR,
  CONSENT_TITLE,
  CONSENT_VERSION_LABEL,
  USD_NOT_A_NUMBER_ERROR,
  BILLING_UNAVAILABLE_NOTE,
  chosenChargeText,
  creditSettingsBody,
  EARLIER_RELOAD_CHECKING_TEXT,
  EARLIER_RELOAD_TEXT,
  EARLIER_RELOAD_UNREAD_TEXT,
  movedCardText,
  settingsErrorText,
} from "./autoReloadConsent";
import {
  DEFAULT_LEVEL_TEXT,
  DEFAULT_PAUSED_TEXT,
  defaultLevelLabel,
  LEVEL_REQUIRED_ERROR,
  lowBalanceChoice,
} from "./lowBalanceAlert";

const asText = (value) =>
  value === null || value === undefined ? "" : String(value);

// A form value the server takes as a USD amount: set, finite, not negative.
const isUsd = (text) =>
  String(text).trim() !== "" &&
  Number.isFinite(Number(text)) &&
  Number(text) >= 0;

// The low-balance alert threshold and auto-reload preference
// (managed-credits/settings/). An auto-reload amount is at least the
// minimum top-up, as the server requires. With auto-reload on, the form shows
// the versioned authorization terms with the chosen threshold and amount, and
// sends consent_version only once the person agrees to them. The server
// refuses every save with auto-reload on that lacks it, so each such save
// needs a fresh agreement (an agreement covers one save of the values and the
// card shown, and the save names that card);
// turning auto-reload off needs none and never sends one. Where the summary
// says no automatic reload runs, the switch stays visible with that sentence
// beside it and can only be turned off: no terms, charge or agreement.
export default function AutoReloadForm({ summary, canBuy }) {
  const titleId = useId();
  const termsId = useId();
  const chargeId = useId();
  const unavailableId = useId();
  const alertLabelId = useId();
  const defaultTextId = useId();
  const save = useSaveCreditSettings();
  const [alertChoice, setAlertChoice] = useState("default");
  const [lowBalance, setLowBalance] = useState("");
  const [enabled, setEnabled] = useState(false);
  const [threshold, setThreshold] = useState("");
  const [amount, setAmount] = useState("");
  const [error, setError] = useState("");
  const [savedTooEarly, setSavedTooEarly] = useState(false);
  // The [threshold, amount, card] the person agreed to, or null before.
  const [ackKey, setAckKey] = useState(null);

  const savedChoice = lowBalanceChoice(summary);
  useEffect(() => {
    setAlertChoice(savedChoice);
    setLowBalance(asText(summary.low_balance_threshold_usd));
    setThreshold(asText(summary.auto_reload?.threshold_usd));
    setAmount(asText(summary.auto_reload?.amount_usd));
  }, [
    savedChoice,
    summary.low_balance_threshold_usd,
    summary.auto_reload?.threshold_usd,
    summary.auto_reload?.amount_usd,
  ]);

  // A summary refresh or availability change invalidates an opt-in. Only
  // changed server settings above replace the draft: billing restoration
  // must not undo an unsaved revocation from a still-enabled summary.
  useEffect(() => {
    setAckKey(null);
  }, [summary, canBuy]);

  const unavailable = autoReloadUnavailable(summary);
  const canTurnOn = canBuy && !unavailable;
  const {
    data: reload,
    isError: reloadUnread,
    isLoading: reloadReading,
  } = useReloadSettings({ enabled: canTurnOn });
  useSummaryInStep(summary, reload);

  // The summary says whether reload is on and does not ask for the card, the
  // reload answer does. The switch follows both together, whichever is read
  // first, and only when they change: what somebody typed stays.
  const runs = !!summary.auto_reload?.enabled && !chargedCardGone(reload);
  useEffect(() => {
    setEnabled(runs);
  }, [runs]);

  if (!hasVisibleWallet(summary)) return null;

  const minTopup = Number(summary.min_topup_usd);
  const savedOn = !!summary.auto_reload?.enabled;
  const card = nextCard(reload);
  let cardProblem = "";
  if (canTurnOn && !card) {
    if (reloadUnread || cardsUnread(reload)) cardProblem = CARD_UNREADABLE_TEXT;
    else cardProblem = reload ? CARD_MISSING_TEXT : CARD_READING_TEXT;
  }
  // Cloud billing also asks for the card itself, so its answer comes first. It
  // can be on without this account: then an earlier reload runs, not this one.
  const reason = reload
    ? {
        code: reload.enabled
          ? savedOn && reload.idle_reason
          : reload.last_failure_reason,
        enabled: !!reload.enabled,
      }
    : { code: summary.auto_reload?.disabled_reason, enabled: savedOn };
  // The unavailable reason has its own sentence below.
  const reasonText = unavailable
    ? ""
    : reloadReasonText(reason.code, {
        enabled: reason.enabled,
        canTurnOn: canBuy,
        hasCard: !reload || !!card || cardsUnread(reload),
      });
  // A save with the switch off ends an earlier reload too, so it is not sent
  // before the answer that names one. Turning this reload off never waits.
  const mayEndEarlier = canTurnOn && !savedOn && !enabled && !reload;
  const checkingEarlier = mayEndEarlier && !!reloadReading;
  // Turning off an existing preference is independent of buying credits.
  // Keep the switch visible after an unsaved revocation, but never offer
  // re-enabling while purchases or automatic reloads are unavailable.
  const showAutoReload = unavailable || canBuy || savedOn || enabled;
  const thresholdRange = {
    min: reload?.min_threshold_usd,
    max: reload?.max_threshold_usd,
    partCents: true,
  };
  const amountRange = { min: minTopup, max: reload?.max_amount_usd };
  const thresholdError = rangeError(
    threshold,
    thresholdRange,
    "The threshold must be",
  );
  const amountError = rangeError(
    amount,
    amountRange,
    "The reload amount must be",
  );
  // No charge is named, and none can be agreed to, that the server refuses.
  const valuesReady = !thresholdError && !amountError;
  const chargeKey = JSON.stringify([threshold, amount, card?.id]);
  const limitText =
    card && valuesReady ? nextLimitText(reload, amount) : "";
  const movedText = movedCardText(reload, card);
  const acknowledged = enabled && ackKey === chargeKey;

  const submit = (event) => {
    event.preventDefault();
    if (save.isPending) return;
    if (checkingEarlier) {
      setError("");
      setSavedTooEarly(true);
      return;
    }
    if (enabled && unavailable) {
      setError(AUTO_RELOAD_TURN_OFF_TO_SAVE);
      return;
    }
    if (enabled && !canBuy) {
      setError(BILLING_UNAVAILABLE_NOTE);
      return;
    }
    if (alertChoice === "own" && !isUsd(lowBalance)) {
      setError(
        lowBalance === "" ? LEVEL_REQUIRED_ERROR : USD_NOT_A_NUMBER_ERROR,
      );
      return;
    }
    if (enabled) {
      if (threshold === "" || amount === "") {
        setError("Set both the reload threshold and the reload amount.");
        return;
      }
      if (!isUsd(threshold) || !isUsd(amount)) {
        setError(USD_NOT_A_NUMBER_ERROR);
        return;
      }
      if (!valuesReady) {
        setError(thresholdError || amountError);
        return;
      }
      if (!card) {
        setError(cardProblem);
        return;
      }
      if (!acknowledged) {
        setError(CONSENT_NOT_ACKNOWLEDGED_ERROR);
        return;
      }
    }
    setError("");
    // Consume the agreement on dispatch as well as settlement: it covers
    // this one save, never a second click before the request settles.
    setAckKey(null);
    save.mutate(
      creditSettingsBody({
        lowBalanceChoice: alertChoice,
        lowBalance,
        enabled,
        threshold,
        amount,
        consentVersion:
          enabled && acknowledged ? AUTO_RELOAD_CONSENT_VERSION : undefined,
        paymentMethodId: enabled ? card?.id : undefined,
      }),
      {
        // An agreement covers one save: whatever the outcome, the next save
        // with auto-reload on asks again.
        onSuccess: () => {
          setAckKey(null);
          enqueueSnackbar("Credit settings saved.", { variant: "success" });
        },
        onError: (err) => {
          setAckKey(null);
          setError(settingsErrorText(err));
        },
      },
    );
  };

  return (
    <Box
      component="section"
      aria-labelledby={titleId}
      sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
    >
      {/* The heading also names revocation when buying is unavailable. */}
      <Typography id={titleId} typography="s1" fontWeight="fontWeightMedium">
        {showAutoReload ? "Low balance and auto-reload" : "Low balance alert"}
      </Typography>
      {reasonText && <Alert severity="info">{reasonText}</Alert>}
      {earlierReloadOn(reload, savedOn) && (
        <Alert severity="info">{EARLIER_RELOAD_TEXT}</Alert>
      )}
      {mayEndEarlier && reloadUnread && (
        <Alert severity="info">{EARLIER_RELOAD_UNREAD_TEXT}</Alert>
      )}
      <Box component="form" noValidate onSubmit={submit}>
        <Stack spacing={1.5} sx={{ maxWidth: 520 }}>
          <FormControl disabled={save.isPending}>
            <FormLabel id={alertLabelId}>
              Email organization owners and admins
            </FormLabel>
            <Typography typography="s2" color="text.secondary">
              Sent when the balance falls below the level. Self-hosted
              deployments need email delivery set up.
            </Typography>
            <RadioGroup
              aria-labelledby={alertLabelId}
              value={alertChoice}
              onChange={(event) => setAlertChoice(event.target.value)}
            >
              <FormControlLabel
                value="default"
                control={
                  <Radio
                    size="small"
                    inputProps={{ "aria-describedby": defaultTextId }}
                  />
                }
                label={defaultLevelLabel(summary)}
              />
              <Typography
                id={defaultTextId}
                typography="s2"
                color="text.secondary"
                sx={{ pl: 2.75 }}
              >
                {DEFAULT_LEVEL_TEXT}
                {enabled && !unavailable && ` ${DEFAULT_PAUSED_TEXT}`}
              </Typography>
              <FormControlLabel
                value="own"
                control={<Radio size="small" />}
                label="Your own level"
              />
              {alertChoice === "own" && (
                <TextField
                  size="small"
                  type="number"
                  label="Alert when balance falls below (USD)"
                  value={lowBalance}
                  onChange={(event) => setLowBalance(event.target.value)}
                  inputProps={{ min: 0, step: "0.01" }}
                  sx={{ ml: 2.75, my: 0.5 }}
                />
              )}
              <FormControlLabel
                value="off"
                control={<Radio size="small" />}
                label="Off"
              />
            </RadioGroup>
          </FormControl>
          {showAutoReload && (
            <FormControlLabel
              control={
                <Switch
                  checked={enabled}
                  disabled={save.isPending || (!canTurnOn && !enabled)}
                  onChange={(event) => {
                    setEnabled(event.target.checked);
                    setAckKey(null);
                  }}
                  inputProps={
                    unavailable
                      ? { "aria-describedby": unavailableId }
                      : undefined
                  }
                />
              }
              label="Auto-reload"
            />
          )}
          {unavailable && (
            <Typography
              id={unavailableId}
              typography="s2"
              color="text.secondary"
            >
              {savedOn
                ? AUTO_RELOAD_NOT_RUNNING_TEXT
                : AUTO_RELOAD_UNAVAILABLE_TEXT}
            </Typography>
          )}
          {enabled && !canBuy && !unavailable && (
            <Typography typography="s2" color="text.secondary">
              {BILLING_UNAVAILABLE_NOTE}
            </Typography>
          )}
          {enabled && !unavailable && (
            <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5}>
              <TextField
                size="small"
                type="number"
                label="Reload when balance is at or below (USD)"
                value={threshold}
                disabled={!canBuy || save.isPending}
                onChange={(event) => {
                  setThreshold(event.target.value);
                  setAckKey(null);
                }}
                inputProps={{
                  min: thresholdRange.min ?? 0,
                  max: thresholdRange.max,
                  step: "0.01",
                }}
                error={threshold !== "" && !!thresholdError}
                helperText={rangeText(thresholdRange)}
                fullWidth
              />
              <TextField
                size="small"
                type="number"
                label="Reload amount (USD)"
                value={amount}
                disabled={!canBuy || save.isPending}
                onChange={(event) => {
                  setAmount(event.target.value);
                  setAckKey(null);
                }}
                inputProps={{
                  min: amountRange.min,
                  max: amountRange.max,
                  step: "0.01",
                }}
                error={amount !== "" && !!amountError}
                helperText={rangeText(amountRange)}
                fullWidth
              />
            </Stack>
          )}
          {/* Keep the saved terms visible during an outage. New opt-in waits
              for purchasing to return; revocation above never needs it.
              Where no automatic reload runs there is nothing to agree to. */}
          {enabled && !unavailable && (
            <Section variant="panel">
              <Stack spacing={1}>
                <Typography typography="s2" fontWeight="fontWeightMedium">
                  {CONSENT_TITLE}
                </Typography>
                <Typography typography="s2" color="text.secondary">
                  {CONSENT_VERSION_LABEL}
                </Typography>
                <Typography id={termsId} typography="s2">
                  {AUTO_RELOAD_CONSENT_TERMS}
                </Typography>
                <Typography id={chargeId} typography="s2">
                  {valuesReady
                    ? `${chosenChargeText(threshold, amount, card)} ${limitText}`.trim()
                    : CONSENT_INCOMPLETE_TEXT}
                </Typography>
                {movedText && <Alert severity="info">{movedText}</Alert>}
                {cardProblem && (
                  <Typography typography="s2" role="status">
                    {cardProblem}
                  </Typography>
                )}
                <Typography typography="s2" color="text.secondary">
                  {CONSENT_EVERY_SAVE_NOTE}
                </Typography>
                <FormControlLabel
                  control={
                    <Checkbox
                      checked={acknowledged}
                      disabled={
                        !canBuy || !card || !valuesReady || save.isPending
                      }
                      onChange={(event) =>
                        setAckKey(event.target.checked ? chargeKey : null)
                      }
                      inputProps={{
                        "aria-describedby": `${termsId} ${chargeId}`,
                      }}
                    />
                  }
                  label={CONSENT_CHECKBOX_LABEL}
                />
              </Stack>
            </Section>
          )}
          {savedTooEarly && checkingEarlier && (
            <Typography typography="s2" role="alert">
              {EARLIER_RELOAD_CHECKING_TEXT}
            </Typography>
          )}
          {error && (
            <Typography typography="s2" color="error.main" role="alert">
              {error}
            </Typography>
          )}
          <Box>
            <Button
              type="submit"
              variant="outlined"
              size="small"
              disabled={save.isPending}
            >
              Save
            </Button>
          </Box>
        </Stack>
      </Box>
    </Box>
  );
}

AutoReloadForm.propTypes = {
  summary: PropTypes.object.isRequired,
  canBuy: PropTypes.bool,
};
