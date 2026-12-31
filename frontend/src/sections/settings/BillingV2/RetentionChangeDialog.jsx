/**
 * Settings › Billing › Data retention & log storage — Change dialog.
 *
 * Calls POST retentionPreview for a live monthly cost estimate and
 * POST retentionUpdate on save or scheduled-shortening cancellation.
 * Keeps all money arithmetic in exact decimal helpers (formatUsdCents,
 * sumMoneyValues) and displays retention and gateway-log costs on separate lines.
 */

import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  FormControlLabel,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { enqueueSnackbar } from "notistack";
import ContentSkeleton from "src/components/content-skeleton";
import { ClosableDialog } from "src/components/custom-dialog";
import axios from "src/utils/axios";
import {
  formatUsdCents,
  moneySign,
  sumMoneyValues,
} from "src/sections/common/format/money";
import { GATEWAY_CONFIG_QUERY_KEY } from "src/sections/gateway/providers/hooks/gatewayConfigCache";
import {
  PLAN_ALLOWED_WINDOWS,
  PLAN_UPGRADE_WINDOW_HINTS,
  canonicalDataType,
  getBillingV2Endpoint,
  normalizeLogStorageMode,
  leavesLogModeForGood,
  offeredLogStorageOptions,
  resolveGatewayLogStorageOptions,
} from "./retentionConstants";
import { formatUtcDate } from "./contractDates";
import { useRetentionReadAgain, wasRefused } from "./useRetentionReadAgain";

const TABULAR = { fontVariantNumeric: "tabular-nums" };

const usd = (value) => formatUsdCents(value, { grouping: true });

function finiteNumber(value) {
  if (value == null || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function absoluteMoneyValue(value) {
  if (value == null || value === "") return null;
  return String(value).trim().replace(/^[+-]/, "");
}

function formatGraceDeletionDate(serverDate) {
  const date = serverDate
    ? new Date(
        /^\d{4}-\d{2}-\d{2}$/.test(serverDate)
          ? `${serverDate}T00:00:00Z`
          : serverDate,
      )
    : new Date(Date.now() + 7 * 86400000);
  if (Number.isNaN(date.getTime())) return "7 days from today";
  return date.toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  });
}

function buildWindowOptions(plan, allowedFromServer) {
  const serverAllowed =
    Array.isArray(allowedFromServer) && allowedFromServer.length > 0
      ? allowedFromServer.map(Number).filter(Number.isFinite)
      : PLAN_ALLOWED_WINDOWS[plan] || PLAN_ALLOWED_WINDOWS.team;
  const allowedSet = new Set(serverAllowed);
  const upgradeHints = PLAN_UPGRADE_WINDOW_HINTS[plan] || [];
  const hintByDays = new Map(upgradeHints.map((h) => [h.days, h.hint]));

  const mergedDays = [
    ...new Set([...allowedSet, ...upgradeHints.map((h) => h.days)]),
  ].sort((a, b) => a - b);

  return mergedDays.map((days) => {
    const enabled = allowedSet.has(days);
    return {
      days,
      label: `${days}d`,
      enabled,
      hint: !enabled ? hintByDays.get(days) || "Higher plan" : undefined,
    };
  });
}

export default function RetentionChangeDialog({
  open,
  row,
  plan = "team",
  gatewayLogStorageModes,
  onClose,
  onSaved,
}) {
  const queryClient = useQueryClient();
  const { readAgain, readWhatIsSaved } = useRetentionReadAgain();
  const isGatewayLogs = row?.data_type === "gateway_logs";
  const currentDays =
    finiteNumber(row?.days) ?? finiteNumber(row?.included_days) ?? 30;
  const includedDays = finiteNumber(row?.included_days) ?? currentDays;
  const currentLogMode = normalizeLogStorageMode(
    row?.gateway_log_storage_mode ?? row?.log_storage_mode,
  );
  // The mode of the gateway config, and the one that an organization has from before
  // storage had a price, are stored nowhere in Billing, so the server's list can lack
  // them.
  const modeFromBefore = row?.mode_from_before;
  const modeNotSavedHere = row?.mode_of_gateway_config || modeFromBefore;
  const serverLogOptions = resolveGatewayLogStorageOptions(
    gatewayLogStorageModes,
  );
  const logStorageOptions = offeredLogStorageOptions(
    modeNotSavedHere &&
      !serverLogOptions.some(({ key }) => key === modeNotSavedHere)
      ? [
          ...serverLogOptions,
          ...resolveGatewayLogStorageOptions([modeNotSavedHere]),
        ]
      : serverLogOptions,
    currentLogMode,
  );
  const allowCustomDays = Boolean(row?.allow_custom_days);
  const pendingChange =
    row?.pending_change?.days != null ? row.pending_change : null;
  // Cancelling keeps the window in force. The server refuses that once the plan
  // no longer offers it (365 days after a move from Business to Team).
  const canCancelShortening = (
    row?.options ??
    row?.allowed_windows ??
    []
  ).includes(currentDays);

  const [selectedDays, setSelectedDays] = useState(currentDays);
  const [selectedLogMode, setSelectedLogMode] = useState(currentLogMode);
  const [syncedRow, setSyncedRow] = useState(null);
  const [confirmText, setConfirmText] = useState("");
  const [preview, setPreview] = useState(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState(false);
  const [previewedDays, setPreviewedDays] = useState(null);
  const [previewRetryNonce, setPreviewRetryNonce] = useState(0);
  const previewSeqRef = useRef(0);

  const windowOptions = buildWindowOptions(
    plan,
    row?.options ?? row?.allowed_windows,
  );
  const isDeveloper = plan === "developer";
  const rowSynced = Boolean(open && row && syncedRow === row);
  const effectiveSelectedDays = rowSynced ? selectedDays : currentDays;
  const effectiveSelectedLogMode = rowSynced ? selectedLogMode : currentLogMode;
  const daysChanged = effectiveSelectedDays !== currentDays;
  const logModeChanged =
    isGatewayLogs && effectiveSelectedLogMode !== currentLogMode;
  const hasChanges = daysChanged || logModeChanged;
  // The first window an organization chooses can expire data that is kept today,
  // even when it is longer than the plan's days shown here. The server knows.
  const serverAsksToConfirm =
    daysChanged &&
    preview?.retention?.requires_confirmation === true &&
    finiteNumber(preview.retention.days) === effectiveSelectedDays;
  const isShortening =
    effectiveSelectedDays < currentDays || serverAsksToConfirm;
  const isExtending = effectiveSelectedDays > currentDays && !isShortening;
  const confirmRequired = isShortening;
  const confirmValid = !confirmRequired || confirmText.trim() === "CONFIRM";
  const waitingForDayPreview =
    daysChanged &&
    (previewLoading || previewError || previewedDays !== effectiveSelectedDays);
  const selectedLogOption = logStorageOptions.find(
    (opt) => opt.key === effectiveSelectedLogMode,
  );

  const resetFromRow = () => {
    setSelectedDays(currentDays);
    setSelectedLogMode(currentLogMode);
    setSyncedRow(open && row ? row : null);
    setConfirmText("");
    setPreview(null);
    setPreviewLoading(false);
    setPreviewError(false);
    setPreviewedDays(null);
  };

  useEffect(() => {
    if (!open || !row) {
      setSyncedRow(null);
      return;
    }
    setSelectedDays(currentDays);
    setSelectedLogMode(currentLogMode);
    setSyncedRow(row);
    setConfirmText("");
    setPreview(null);
    setPreviewLoading(false);
    setPreviewError(false);
    setPreviewedDays(null);
  }, [open, row, currentDays, currentLogMode]);

  useEffect(() => {
    if (!open || !row || !rowSynced || !hasChanges) {
      setPreview(null);
      setPreviewLoading(false);
      setPreviewError(false);
      setPreviewedDays(null);
      return;
    }
    if (daysChanged && !allowCustomDays) {
      const allowedOptions = buildWindowOptions(
        plan,
        row?.options ?? row?.allowed_windows,
      );
      const selectedOption = allowedOptions.find(
        (opt) => opt.days === effectiveSelectedDays,
      );
      if (!selectedOption || !selectedOption.enabled) {
        setPreview(null);
        setPreviewLoading(false);
        setPreviewError(false);
        setPreviewedDays(null);
        return;
      }
    }

    const seq = ++previewSeqRef.current;
    setPreviewLoading(true);
    setPreviewError(false);
    if (daysChanged) {
      setPreviewedDays(null);
    }

    const previewUrl = getBillingV2Endpoint("retentionPreview");
    const now = new Date();
    const currentPeriod = `${now.getUTCFullYear()}-${String(now.getUTCMonth() + 1).padStart(2, "0")}`;
    const payload = {
      period: currentPeriod,
      ...(daysChanged
        ? {
            data_type: canonicalDataType(row.data_type),
            days: effectiveSelectedDays,
          }
        : {}),
      ...(logModeChanged
        ? { gateway_log_storage_mode: effectiveSelectedLogMode }
        : {}),
    };

    axios
      .post(previewUrl, payload)
      .then((res) => {
        if (previewSeqRef.current !== seq) return;
        const result = res?.data?.result ?? res?.data ?? null;
        setPreview(result && typeof result === "object" ? result : null);
        if (daysChanged) {
          setPreviewedDays(effectiveSelectedDays);
        }
      })
      .catch(() => {
        if (previewSeqRef.current !== seq) return;
        setPreview(null);
        setPreviewError(true);
        if (daysChanged) {
          setPreviewedDays(null);
        }
      })
      .finally(() => {
        if (previewSeqRef.current === seq) setPreviewLoading(false);
      });
  }, [
    open,
    row,
    plan,
    allowCustomDays,
    rowSynced,
    hasChanges,
    daysChanged,
    logModeChanged,
    effectiveSelectedDays,
    effectiveSelectedLogMode,
    previewRetryNonce,
  ]);

  // The gateway pages show the mode from the config they keep.
  const readGatewayAgain = () => {
    if (logModeChanged) {
      queryClient.invalidateQueries({ queryKey: [GATEWAY_CONFIG_QUERY_KEY] });
    }
  };
  // This dialog keeps the row it was opened with, so it closes: the table
  // behind it shows what is saved.
  const showWhatIsSaved = async () => {
    readGatewayAgain();
    await readWhatIsSaved();
    onClose();
  };

  const updateMutation = useMutation({
    mutationFn: () => {
      const updateUrl = getBillingV2Endpoint("retentionUpdate");
      return axios.post(updateUrl, {
        ...(daysChanged
          ? {
              data_type: canonicalDataType(row.data_type),
              days: selectedDays,
              ...(isShortening ? { confirm_days: selectedDays } : {}),
            }
          : {}),
        ...(logModeChanged
          ? { gateway_log_storage_mode: selectedLogMode }
          : {}),
      });
    },
    onSuccess: (res) => {
      readAgain();
      readGatewayAgain();
      const saved = res?.data?.result?.changes?.retention;
      // A shorter window starts after the grace period, so it is not "updated".
      const isScheduled = saved?.action
        ? saved.action === "shortening_scheduled"
        : daysChanged && isShortening;
      let message = `${row?.label || "Retention"} updated to ${selectedDays} days`;
      if (logModeChanged && !daysChanged) {
        message = `Gateway log storage updated to ${selectedLogOption?.label || selectedLogMode}`;
      } else if (isScheduled) {
        const startsOn = formatUtcDate(saved?.effective_on) ?? deletionDate;
        message = `${row?.label || "Retention"} will change to ${selectedDays} days on ${startsOn}`;
      }
      enqueueSnackbar(message, { variant: "success" });
      onSaved?.();
      onClose();
    },
    onError: (err) => {
      if (!wasRefused(err)) return showWhatIsSaved();
      const reason =
        err?.response?.data?.result ??
        err?.result ??
        err?.message ??
        "Could not update retention policy";
      enqueueSnackbar(
        typeof reason === "string"
          ? reason
          : "Could not update retention policy",
        { variant: "error" },
      );
      return undefined;
    },
  });

  const cancelShorteningMutation = useMutation({
    mutationFn: () => {
      const updateUrl = getBillingV2Endpoint("retentionUpdate");
      return axios.post(updateUrl, {
        data_type: canonicalDataType(row.data_type),
        days: currentDays,
      });
    },
    onSuccess: () => {
      readAgain();
      enqueueSnackbar("Scheduled shortening cancelled", { variant: "success" });
      onSaved?.();
      onClose();
    },
    onError: (err) => {
      if (!wasRefused(err)) return showWhatIsSaved();
      const reason =
        err?.response?.data?.result ??
        err?.result ??
        err?.message ??
        "Could not cancel scheduled shortening";
      enqueueSnackbar(
        typeof reason === "string"
          ? reason
          : "Could not cancel scheduled shortening",
        { variant: "error" },
      );
      return undefined;
    },
  });

  const busy = updateMutation.isPending || cancelShorteningMutation.isPending;
  const retentionPreview =
    preview?.retention && typeof preview.retention === "object"
      ? preview.retention
      : daysChanged
        ? preview
        : null;
  const logStoragePreview =
    preview?.gateway_log_storage &&
    typeof preview.gateway_log_storage === "object"
      ? preview.gateway_log_storage
      : !daysChanged && logModeChanged
        ? preview
        : null;

  const retentionMonthlyRaw = retentionPreview?.monthly_usd ?? null;
  const logStorageMonthlyRaw = logStoragePreview?.monthly_usd ?? null;
  const combinedMonthlyRaw =
    daysChanged &&
    logModeChanged &&
    retentionMonthlyRaw != null &&
    logStorageMonthlyRaw != null
      ? sumMoneyValues([retentionMonthlyRaw, logStorageMonthlyRaw])
      : null;

  const previewExtraGb = finiteNumber(
    retentionPreview?.extra_gb_month ?? retentionPreview?.extra_gb_mo,
  );
  const retentionRateRaw =
    retentionPreview?.rate_usd_per_gb_month ??
    retentionPreview?.rate_usd_per_gb_mo ??
    row?.extension_usd_per_gb_month ??
    row?.rate_usd_per_gb_mo ??
    null;
  const logStorageRateRaw =
    logStoragePreview?.usd_per_gb ?? selectedLogOption?.usdPerGb ?? null;
  const previewHeadroomRaw =
    retentionPreview?.cap_headroom_usd ?? preview?.cap_headroom_usd ?? null;
  const previewHeadroomSign =
    previewHeadroomRaw != null ? moneySign(previewHeadroomRaw) : null;
  const previewCapRaw =
    retentionPreview?.hard_cap_usd ?? preview?.hard_cap_usd ?? null;
  const previewCountsTowardMinimum =
    retentionPreview?.counts_toward_minimum ?? preview?.counts_toward_minimum;
  const estimatedGb30d = finiteNumber(row?.estimated_gb_30d);
  const deletionDate = formatGraceDeletionDate(
    retentionPreview?.deletes_on ??
      retentionPreview?.deletion_date ??
      preview?.deletes_on ??
      preview?.deletion_date,
  );
  const pendingDeletionDate = pendingChange
    ? formatGraceDeletionDate(pendingChange.effective_on)
    : null;

  return (
    <ClosableDialog
      open={open}
      onClose={() => {
        if (!busy) onClose();
      }}
      TransitionProps={{ onEnter: resetFromRow }}
      maxWidth="sm"
      fullWidth
    >
      <DialogTitle>
        {isGatewayLogs
          ? "Gateway log storage & retention"
          : `${row?.label || "Data"} retention`}
      </DialogTitle>
      <DialogContent data-testid="retention-change-dialog">
        <Stack spacing={2.5} mt={1}>
          {pendingChange && (
            <Alert
              severity="warning"
              data-testid="retention-pending-shortening-notice"
              action={
                canCancelShortening && (
                  <Button
                    size="small"
                    color="inherit"
                    disabled={busy}
                    onClick={() => cancelShorteningMutation.mutate()}
                    data-testid="retention-cancel-shortening-btn"
                  >
                    Cancel scheduled shortening
                  </Button>
                )
              }
            >
              <Typography typography="s2" fontWeight={600}>
                Scheduled shortening to {pendingChange.days} days on{" "}
                {pendingDeletionDate}
              </Typography>
              <Typography typography="s3" color="text.secondary">
                {canCancelShortening
                  ? `Cancel during the grace window to keep ${currentDays} days.`
                  : `Your plan does not offer ${currentDays} days, so this cannot be cancelled here.`}
              </Typography>
            </Alert>
          )}

          {isGatewayLogs && (
            <FormControl component="fieldset" fullWidth>
              <Typography
                component="legend"
                typography="s1"
                fontWeight={600}
                mb={0.5}
              >
                Gateway log storage
              </Typography>
              <Typography
                typography="s3"
                color="text.secondary"
                display="block"
                mb={1.25}
              >
                Choose whether AI Gateway request and response payloads are
                stored.
              </Typography>
              {modeNotSavedHere && (
                <Alert severity="info" sx={{ mb: 1.25 }}>
                  <Typography typography="s3">
                    {modeFromBefore
                      ? "These logs are stored as before."
                      : "The gateway config of your organization stores these logs."}{" "}
                    There is no storage price for them at the moment. Keeping
                    them longer than the included days is billed.
                  </Typography>
                  <Typography typography="s3" mt={0.5}>
                    Choose Off to stop storing them. Alerts and webhooks for
                    gateway requests stop too
                    {modeFromBefore
                      ? "."
                      : ", and the gateway config can no longer turn storage on."}{" "}
                    If you save a storage mode here later, its price applies.
                  </Typography>
                </Alert>
              )}
              <RadioGroup
                aria-label="Gateway log storage mode"
                value={selectedLogMode}
                onChange={(e) => {
                  if (!busy) setSelectedLogMode(e.target.value);
                }}
              >
                <Stack spacing={1}>
                  {logStorageOptions.map((opt) => {
                    const selected = selectedLogMode === opt.key;
                    return (
                      <Box
                        key={opt.key}
                        sx={{
                          borderRadius: 1.25,
                          border: "1px solid",
                          borderColor: selected ? "primary.main" : "divider",
                          bgcolor: selected
                            ? "action.selected"
                            : "background.paper",
                          transition: "border-color 120ms ease",
                        }}
                      >
                        <FormControlLabel
                          data-testid={`gateway-log-option-${opt.key}`}
                          value={opt.key}
                          disabled={busy}
                          sx={{
                            m: 0,
                            px: 1.5,
                            py: 1.25,
                            width: "100%",
                            alignItems: "flex-start",
                            cursor: busy ? "default" : "pointer",
                            "& .MuiFormControlLabel-label": { width: "100%" },
                          }}
                          control={
                            <Radio size="small" sx={{ pt: 0.25, pr: 1 }} />
                          }
                          label={
                            <Box sx={{ width: "100%" }}>
                              <Stack
                                direction="row"
                                alignItems="baseline"
                                justifyContent="space-between"
                                spacing={1}
                              >
                                <Typography typography="s2" fontWeight={600}>
                                  {opt.label}
                                </Typography>
                                <Typography
                                  typography="s2"
                                  fontWeight={600}
                                  sx={TABULAR}
                                >
                                  {opt.key === modeNotSavedHere ||
                                  (opt.key !== "off" &&
                                    opt.usdPerGb != null &&
                                    Number(opt.usdPerGb) === 0)
                                    ? "No storage price at the moment"
                                    : opt.rateLabel}
                                </Typography>
                              </Stack>
                              <Typography
                                typography="s3"
                                color="text.secondary"
                              >
                                {opt.description}
                                {opt.key !== "off" && estimatedGb30d != null
                                  ? ` · ~${estimatedGb30d.toLocaleString("en-US")} GB/mo (last 30d)`
                                  : ""}
                              </Typography>
                            </Box>
                          }
                        />
                      </Box>
                    );
                  })}
                </Stack>
              </RadioGroup>
              {leavesLogModeForGood(currentLogMode, selectedLogMode) && (
                <Typography typography="s3" color="warning.main" mt={1}>
                  {`You cannot choose ${logStorageOptions.find((opt) => opt.key === currentLogMode)?.label} again for now.`}
                </Typography>
              )}
            </FormControl>
          )}

          <Box>
            <Typography typography="s1" fontWeight={600} mb={0.5}>
              Retention window
            </Typography>
            {isDeveloper ? (
              <Typography typography="s2" color="text.secondary">
                {includedDays} days (fixed on Developer). Upgrade to Team for
                30–90 days.
              </Typography>
            ) : (
              <>
                <ToggleButtonGroup
                  exclusive
                  size="small"
                  value={selectedDays}
                  onChange={(_, next) => {
                    if (next !== null && !busy) {
                      setSelectedDays(next);
                      setConfirmText("");
                    }
                  }}
                  aria-label="Retention window"
                  data-testid="retention-window-toggle"
                  sx={{
                    flexWrap: "wrap",
                    "& .MuiToggleButton-root": {
                      ...TABULAR,
                    },
                  }}
                >
                  {windowOptions.map((opt) => (
                    <ToggleButton
                      key={opt.days}
                      value={opt.days}
                      disabled={!opt.enabled || busy}
                      data-testid={`retention-window-${opt.days}`}
                    >
                      <Stack spacing={0} alignItems="center">
                        <span>
                          {opt.label}
                          {opt.days === includedDays ? " (included)" : ""}
                        </span>
                        {!opt.enabled && opt.hint && (
                          <Typography typography="s3" color="text.disabled">
                            {opt.hint}
                          </Typography>
                        )}
                      </Stack>
                    </ToggleButton>
                  ))}
                </ToggleButtonGroup>
                {allowCustomDays && (
                  <Stack spacing={1} mt={1.5}>
                    <TextField
                      size="small"
                      type="number"
                      label="Custom Enterprise retention (days)"
                      value={selectedDays}
                      onChange={(e) => {
                        const parsed = Number.parseInt(e.target.value, 10);
                        if (
                          Number.isFinite(parsed) &&
                          parsed >= 90 &&
                          parsed <= 3650
                        ) {
                          setSelectedDays(parsed);
                          setConfirmText("");
                        }
                      }}
                      disabled={busy}
                      helperText="Enterprise contracts support custom windows from 90 to 3,650 days."
                      inputProps={{
                        min: 90,
                        max: 3650,
                        "data-testid": "retention-custom-days-input",
                      }}
                      fullWidth
                    />
                  </Stack>
                )}
              </>
            )}
          </Box>

          {/* Live monthly cost preview from retentionPreview */}
          {hasChanges && (
            <Box
              data-testid="retention-cost-preview"
              sx={{
                p: 1.75,
                borderRadius: 1.25,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.neutral",
              }}
            >
              {previewLoading ? (
                <ContentSkeleton
                  variant="panel"
                  label="Loading cost preview"
                  sx={{ minHeight: 48 }}
                />
              ) : previewError ? (
                <Stack
                  direction="row"
                  alignItems="center"
                  justifyContent="space-between"
                  spacing={1}
                >
                  <Typography typography="s3" color="text.secondary">
                    Live cost preview is unavailable right now.
                  </Typography>
                  <Button
                    size="small"
                    variant="text"
                    onClick={() => setPreviewRetryNonce((n) => n + 1)}
                    disabled={busy}
                    data-testid="retention-preview-retry-btn"
                  >
                    Retry
                  </Button>
                </Stack>
              ) : preview ? (
                <Stack spacing={0.5}>
                  {daysChanged && (
                    <Typography
                      typography="s2"
                      sx={TABULAR}
                      data-testid="retention-preview-line"
                    >
                      {row?.label} kept {currentDays} → {selectedDays} days
                      {previewExtraGb != null
                        ? ` · ~${previewExtraGb.toLocaleString("en-US")} GB extra stored`
                        : ""}
                      {retentionMonthlyRaw != null ? (
                        <>
                          {" · "}
                          <Box component="span" fontWeight={600}>
                            ≈ {usd(retentionMonthlyRaw)}/mo
                          </Box>
                        </>
                      ) : retentionPreview?.measured === false ? (
                        " · — (Unmeasured)"
                      ) : null}
                      {retentionRateRaw != null &&
                      finiteNumber(retentionRateRaw) != null
                        ? ` at ${usd(retentionRateRaw)}/GB-mo`
                        : ""}
                    </Typography>
                  )}

                  {logModeChanged && (
                    <Typography
                      typography="s2"
                      sx={TABULAR}
                      data-testid="gateway-log-preview-line"
                    >
                      {selectedLogOption?.label || selectedLogMode}
                      {logStorageRateRaw != null &&
                      finiteNumber(logStorageRateRaw) > 0
                        ? ` (${usd(logStorageRateRaw)}/GB)`
                        : selectedLogOption?.rateLabel
                          ? ` (${selectedLogOption.rateLabel})`
                          : ""}
                      {logStorageMonthlyRaw != null ? (
                        <>
                          {" · "}
                          <Box component="span" fontWeight={600}>
                            ≈ {usd(logStorageMonthlyRaw)}/mo
                          </Box>
                        </>
                      ) : logStoragePreview &&
                        logStoragePreview.measured === false &&
                        selectedLogMode !== "off" ? (
                        " · billed per GB logged"
                      ) : null}
                    </Typography>
                  )}

                  {combinedMonthlyRaw != null && (
                    <Typography
                      typography="s2"
                      fontWeight={600}
                      sx={TABULAR}
                      data-testid="retention-combined-preview-line"
                    >
                      Combined estimate: ≈ {usd(combinedMonthlyRaw)}/mo
                    </Typography>
                  )}

                  {previewCountsTowardMinimum !== false && (
                    <Typography typography="s3" color="text.secondary">
                      Counts toward your monthly usage minimum.
                    </Typography>
                  )}

                  {previewHeadroomRaw != null && (
                    <Typography
                      typography="s3"
                      color={
                        previewHeadroomSign < 0
                          ? "error.main"
                          : "text.secondary"
                      }
                      sx={TABULAR}
                      data-testid="retention-cap-headroom"
                    >
                      {previewHeadroomSign < 0
                        ? previewCapRaw != null
                          ? `This exceeds your ${usd(previewCapRaw)} spend cap by ${usd(absoluteMoneyValue(previewHeadroomRaw))}.`
                          : `This exceeds your spend cap by ${usd(absoluteMoneyValue(previewHeadroomRaw))}.`
                        : previewCapRaw != null
                          ? `Your ${usd(previewCapRaw)} spend cap leaves ${usd(previewHeadroomRaw)} headroom.`
                          : `Leaves ${usd(previewHeadroomRaw)} headroom under your spend cap.`}
                    </Typography>
                  )}
                </Stack>
              ) : null}
            </Box>
          )}

          {isExtending && (
            <Typography typography="s2" color="text.secondary">
              Starts today. Billed monthly on the extra GB kept, prorated by
              day.
            </Typography>
          )}

          {isShortening && (
            <Stack spacing={1.5}>
              <Alert severity="warning" data-testid="retention-shorten-warning">
                <Typography typography="s1" fontWeight={600}>
                  7-day grace window
                </Typography>
                <Typography typography="s2" mt={0.25}>
                  {row?.label || "Data"} older than {selectedDays} days will no
                  longer be available after {deletionDate}. You can cancel
                  during the 7-day grace window; after that, you cannot restore
                  it here.
                </Typography>
              </Alert>
              <TextField
                size="small"
                label={
                  selectedDays < currentDays
                    ? "Type CONFIRM to shorten retention"
                    : "Type CONFIRM to set this window"
                }
                value={confirmText}
                onChange={(e) => setConfirmText(e.target.value)}
                disabled={busy}
                placeholder="CONFIRM"
                helperText="After 7 days, data older than the new window is no longer available."
                inputProps={{ "data-testid": "retention-confirm-input" }}
                fullWidth
              />
            </Stack>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button variant="outlined" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <LoadingButton
          variant="contained"
          color={isShortening ? "error" : "primary"}
          onClick={() => updateMutation.mutate()}
          loading={busy}
          disabled={
            !hasChanges ||
            !confirmValid ||
            waitingForDayPreview ||
            (isDeveloper && !isGatewayLogs)
          }
          data-testid="retention-save-btn"
        >
          Save
        </LoadingButton>
      </DialogActions>
    </ClosableDialog>
  );
}

RetentionChangeDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  row: PropTypes.shape({
    data_type: PropTypes.string,
    label: PropTypes.string,
    days: PropTypes.number,
    included_days: PropTypes.number,
    options: PropTypes.arrayOf(PropTypes.number),
    allowed_windows: PropTypes.arrayOf(PropTypes.number),
    extension_usd_per_gb_month: PropTypes.oneOfType([
      PropTypes.number,
      PropTypes.string,
    ]),
    rate_usd_per_gb_mo: PropTypes.oneOfType([
      PropTypes.number,
      PropTypes.string,
    ]),
    gateway_log_storage_mode: PropTypes.string,
    mode_of_gateway_config: PropTypes.string,
    mode_from_before: PropTypes.string,
    can_store_as_before: PropTypes.bool,
    log_storage_mode: PropTypes.string,
    stored_gb: PropTypes.number,
    estimated_gb_30d: PropTypes.number,
    pending_change: PropTypes.object,
    pending_delete_at: PropTypes.string,
    allow_custom_days: PropTypes.bool,
  }),
  plan: PropTypes.string,
  gatewayLogStorageModes: PropTypes.arrayOf(
    PropTypes.oneOfType([PropTypes.string, PropTypes.object]),
  ),
  onClose: PropTypes.func.isRequired,
  onSaved: PropTypes.func,
};
