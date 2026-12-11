/**
 * Settings › Billing › Data retention & log storage — Change dialog.
 *
 * Calls POST /usage/v2/retention/preview/ for a live monthly cost estimate and
 * POST /usage/v2/retention/update/ on save. Never invents dollar estimates when
 * the server hasn't returned them.
 *
 * - Extending a window shows a calm proration note.
 * - Shortening a window warns of the 7-day grace period before deletion and
 *   requires typing CONFIRM before saving.
 * - For Gateway logs, also lets Owner/Admin pick between Off ($0),
 *   Raw gateway logs ($0.50/GB), and Full Observe traces ($1.00/GB).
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
  Skeleton,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
  alpha,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { enqueueSnackbar } from "notistack";
import { ClosableDialog } from "src/components/custom-dialog";
import axios, { endpoints } from "src/utils/axios";
import { BILLING_SETTINGS_QUERY_KEY } from "src/hooks/use-billing-settings";
import { formatExactMoney } from "src/sections/common/format/money";

const TABULAR = { fontVariantNumeric: "tabular-nums" };

const usd = (value) => formatExactMoney(value, { grouping: true });

export const RETENTION_PREVIEW_ENDPOINT = "/usage/v2/retention/preview/";
export const RETENTION_UPDATE_ENDPOINT = "/usage/v2/retention/update/";

export const GATEWAY_LOG_STORAGE_OPTIONS = Object.freeze([
  Object.freeze({
    key: "off",
    aliases: Object.freeze(["off"]),
    label: "Off",
    rateLabel: "$0",
    description: "Zero-data-retention passthrough. Aggregate counters only.",
  }),
  Object.freeze({
    key: "raw_050",
    aliases: Object.freeze(["raw_050", "raw"]),
    label: "Raw gateway logs",
    rateLabel: "$0.50/GB",
    description:
      "Request and response payloads kept for your selected retention window.",
  }),
  Object.freeze({
    key: "observe_100",
    aliases: Object.freeze(["observe_100", "indexed"]),
    label: "Full Observe traces",
    rateLabel: "$1.00/GB",
    description:
      "Promoted to Observe traces, searchable and ready for evaluations.",
  }),
]);

function canonicalDataType(dataType) {
  return dataType === "sim_recordings" ? "simulation_recordings" : dataType;
}

export function normalizeLogStorageMode(mode) {
  if (!mode) return "off";
  const found = GATEWAY_LOG_STORAGE_OPTIONS.find(
    (opt) => opt.key === mode || opt.aliases.includes(mode),
  );
  return found ? found.key : "off";
}

const PLAN_WINDOW_OPTIONS = Object.freeze({
  developer: Object.freeze([
    Object.freeze({ days: 14, label: "14d", enabled: true }),
  ]),
  team: Object.freeze([
    Object.freeze({ days: 30, label: "30d", enabled: true }),
    Object.freeze({ days: 60, label: "60d", enabled: true }),
    Object.freeze({ days: 90, label: "90d", enabled: true }),
    Object.freeze({ days: 180, label: "180d", enabled: false, hint: "Business" }),
    Object.freeze({ days: 365, label: "365d", enabled: false, hint: "Business" }),
  ]),
  business: Object.freeze([
    Object.freeze({ days: 90, label: "90d", enabled: true }),
    Object.freeze({ days: 180, label: "180d", enabled: true }),
    Object.freeze({ days: 365, label: "365d", enabled: true }),
  ]),
  enterprise: Object.freeze([
    Object.freeze({ days: 90, label: "90d", enabled: true }),
    Object.freeze({ days: 180, label: "180d", enabled: true }),
    Object.freeze({ days: 365, label: "365d", enabled: true }),
    Object.freeze({ days: 730, label: "730d", enabled: true }),
  ]),
});

function finiteNumber(value) {
  if (value == null || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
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
  const base = PLAN_WINDOW_OPTIONS[plan] || PLAN_WINDOW_OPTIONS.team;
  if (!Array.isArray(allowedFromServer) || allowedFromServer.length === 0) {
    return base;
  }
  const allowedSet = new Set(allowedFromServer.map(Number).filter(Number.isFinite));
  const mergedDays = [
    ...new Set([...base.map((w) => w.days), ...allowedSet]),
  ].sort((a, b) => a - b);
  return mergedDays.map((days) => {
    const preset = base.find((w) => w.days === days);
    const enabled = allowedSet.has(days);
    return {
      days,
      label: `${days}d`,
      enabled,
      hint: !enabled ? preset?.hint || "Higher plan" : undefined,
    };
  });
}

export default function RetentionChangeDialog({
  open,
  row,
  plan = "team",
  onClose,
  onSaved,
}) {
  const queryClient = useQueryClient();
  const isGatewayLogs = row?.data_type === "gateway_logs";
  const currentDays =
    finiteNumber(row?.days) ?? finiteNumber(row?.included_days) ?? 30;
  const includedDays = finiteNumber(row?.included_days) ?? currentDays;
  const currentLogMode = normalizeLogStorageMode(
    row?.gateway_log_storage_mode ?? row?.log_storage_mode,
  );

  const [selectedDays, setSelectedDays] = useState(currentDays);
  const [selectedLogMode, setSelectedLogMode] = useState(currentLogMode);
  const [syncedRow, setSyncedRow] = useState(null);
  const [confirmText, setConfirmText] = useState("");
  const [preview, setPreview] = useState(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState(false);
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
  const isShortening = effectiveSelectedDays < currentDays;
  const isExtending = effectiveSelectedDays > currentDays;
  const confirmRequired = isShortening;
  const confirmValid = !confirmRequired || confirmText.trim() === "CONFIRM";
  const selectedLogOption = GATEWAY_LOG_STORAGE_OPTIONS.find(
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
  }, [open, row, currentDays, currentLogMode]);

  useEffect(() => {
    if (!open || !row || !rowSynced || !hasChanges) {
      setPreview(null);
      setPreviewLoading(false);
      setPreviewError(false);
      return;
    }
    if (daysChanged && plan !== "enterprise") {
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
        return;
      }
    }

    const seq = ++previewSeqRef.current;
    setPreviewLoading(true);
    setPreviewError(false);

    const previewUrl =
      endpoints?.settings?.v2?.retentionPreview || RETENTION_PREVIEW_ENDPOINT;
    const payload = {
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
      })
      .catch(() => {
        if (previewSeqRef.current !== seq) return;
        setPreview(null);
        setPreviewError(true);
      })
      .finally(() => {
        if (previewSeqRef.current === seq) setPreviewLoading(false);
      });
  }, [
    open,
    row,
    plan,
    rowSynced,
    hasChanges,
    daysChanged,
    logModeChanged,
    effectiveSelectedDays,
    effectiveSelectedLogMode,
  ]);

  const updateMutation = useMutation({
    mutationFn: () => {
      const updateUrl =
        endpoints?.settings?.v2?.retentionUpdate || RETENTION_UPDATE_ENDPOINT;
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
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["v2-retention"] });
      queryClient.invalidateQueries({ queryKey: BILLING_SETTINGS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
      queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
      const message =
        logModeChanged && !daysChanged
          ? `Gateway log storage updated to ${selectedLogOption?.label || selectedLogMode}`
          : `${row?.label || "Retention"} updated to ${selectedDays} days`;
      enqueueSnackbar(message, { variant: "success" });
      onSaved?.();
      onClose();
    },
    onError: (err) => {
      const reason =
        err?.response?.data?.result ??
        err?.result ??
        err?.message ??
        "Could not update retention policy";
      enqueueSnackbar(
        typeof reason === "string" ? reason : "Could not update retention policy",
        { variant: "error" },
      );
    },
  });

  const busy = updateMutation.isPending;
  const retentionPreview =
    preview?.retention && typeof preview.retention === "object"
      ? preview.retention
      : preview;
  const logStoragePreview =
    preview?.gateway_log_storage &&
    typeof preview.gateway_log_storage === "object"
      ? preview.gateway_log_storage
      : null;

  const retentionMonthlyUsd = finiteNumber(retentionPreview?.monthly_usd);
  const logStorageMonthlyUsd = finiteNumber(logStoragePreview?.monthly_usd);
  const previewMonthlyUsd =
    retentionMonthlyUsd != null && logStorageMonthlyUsd != null
      ? retentionMonthlyUsd + logStorageMonthlyUsd
      : (retentionMonthlyUsd ?? logStorageMonthlyUsd);
  const previewExtraGb = finiteNumber(
    retentionPreview?.extra_gb_month ?? retentionPreview?.extra_gb_mo,
  );
  const previewRate = finiteNumber(
    retentionPreview?.rate_usd_per_gb_month ??
      retentionPreview?.rate_usd_per_gb_mo ??
      logStoragePreview?.usd_per_gb ??
      row?.extension_usd_per_gb_month ??
      row?.rate_usd_per_gb_mo,
  );
  const previewHeadroom = finiteNumber(retentionPreview?.cap_headroom_usd);
  const previewCap = finiteNumber(
    retentionPreview?.hard_cap_usd ?? preview?.hard_cap_usd,
  );
  const previewCountsTowardMinimum =
    retentionPreview?.counts_toward_minimum ?? preview?.counts_toward_minimum;
  const estimatedGb30d = finiteNumber(
    row?.stored_gb ?? row?.estimated_gb_30d,
  );
  const deletionDate = formatGraceDeletionDate(
    retentionPreview?.deletes_on ??
      retentionPreview?.deletion_date ??
      preview?.deletes_on ??
      preview?.deletion_date,
  );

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
          {isGatewayLogs && (
            <Box>
              <Typography variant="subtitle2" fontWeight={600} mb={0.5}>
                Gateway log storage
              </Typography>
              <Typography
                variant="caption"
                color="text.secondary"
                display="block"
                mb={1.25}
              >
                Choose whether AI Gateway request and response payloads are
                stored.
              </Typography>
              <Stack spacing={1} role="group" aria-label="Gateway log storage mode">
                {GATEWAY_LOG_STORAGE_OPTIONS.map((opt) => {
                  const selected = selectedLogMode === opt.key;
                  return (
                    <Box
                      key={opt.key}
                      role="button"
                      tabIndex={busy ? -1 : 0}
                      aria-pressed={selected}
                      data-testid={`gateway-log-option-${opt.key}`}
                      onClick={() => {
                        if (!busy) setSelectedLogMode(opt.key);
                      }}
                      onKeyDown={(e) => {
                        if (busy) return;
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          setSelectedLogMode(opt.key);
                        }
                      }}
                      sx={{
                        p: 1.5,
                        borderRadius: "10px",
                        border: "1px solid",
                        borderColor: selected ? "primary.main" : "divider",
                        bgcolor: (theme) =>
                          selected
                            ? alpha(
                                theme.palette.primary.main,
                                theme.palette.mode === "dark" ? 0.1 : 0.04,
                              )
                            : "background.paper",
                        cursor: busy ? "default" : "pointer",
                        transition: "border-color 120ms ease",
                      }}
                    >
                      <Stack
                        direction="row"
                        alignItems="baseline"
                        justifyContent="space-between"
                        spacing={1}
                      >
                        <Typography variant="body2" fontWeight={600}>
                          {opt.label}
                        </Typography>
                        <Typography
                          variant="body2"
                          fontWeight={600}
                          sx={TABULAR}
                        >
                          {opt.rateLabel}
                        </Typography>
                      </Stack>
                      <Typography variant="caption" color="text.secondary">
                        {opt.description}
                        {opt.key !== "off" && estimatedGb30d != null
                          ? ` · ~${estimatedGb30d.toLocaleString("en-US")} GB/mo (last 30d)`
                          : ""}
                      </Typography>
                    </Box>
                  );
                })}
              </Stack>
            </Box>
          )}

          <Box>
            <Typography variant="subtitle2" fontWeight={600} mb={0.5}>
              Retention window
            </Typography>
            {isDeveloper ? (
              <Typography variant="body2" color="text.secondary">
                14 days (fixed on Developer). Upgrade to Team for 30–90 days.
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
                          <Typography
                            variant="caption"
                            color="text.disabled"
                            sx={{ fontSize: "0.68rem", lineHeight: 1.1 }}
                          >
                            {opt.hint}
                          </Typography>
                        )}
                      </Stack>
                    </ToggleButton>
                  ))}
                </ToggleButtonGroup>
                {(plan === "enterprise" || row?.allow_custom_days) && (
                  <Stack spacing={1} mt={1.5}>
                    <TextField
                      size="small"
                      type="number"
                      label="Custom Enterprise retention (days)"
                      value={selectedDays}
                      onChange={(e) => {
                        const parsed = Number.parseInt(e.target.value, 10);
                        if (Number.isFinite(parsed) && parsed >= 90 && parsed <= 3650) {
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

          {/* Live monthly cost preview from /usage/v2/retention/preview/ */}
          {hasChanges && (
            <Box
              data-testid="retention-cost-preview"
              sx={{
                p: 1.75,
                borderRadius: "10px",
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.neutral",
              }}
            >
              {previewLoading ? (
                <Stack spacing={0.75}>
                  <Skeleton variant="text" width="75%" />
                  <Skeleton variant="text" width="50%" />
                </Stack>
              ) : previewError ? (
                <Typography variant="caption" color="text.secondary">
                  Live cost preview is unavailable right now.
                </Typography>
              ) : preview ? (
                <Stack spacing={0.5}>
                  <Typography variant="body2" sx={TABULAR}>
                    {daysChanged ? (
                      <>
                        {row?.label} kept {currentDays} → {selectedDays} days
                        {previewExtraGb != null
                          ? ` · ~${previewExtraGb.toLocaleString("en-US")} GB extra stored`
                          : ""}
                        {previewMonthlyUsd != null ? (
                          <>
                            {" · "}
                            <Box component="span" fontWeight={600}>
                              ≈ {usd(previewMonthlyUsd)}/mo
                            </Box>
                          </>
                        ) : null}
                        {previewRate != null
                          ? ` at ${usd(previewRate)}/GB-mo`
                          : ""}
                      </>
                    ) : (
                      <>
                        {selectedLogOption?.label || selectedLogMode}
                        {selectedLogOption?.rateLabel
                          ? ` (${selectedLogOption.rateLabel})`
                          : ""}
                        {previewMonthlyUsd != null ? (
                          <>
                            {" · "}
                            <Box component="span" fontWeight={600}>
                              ≈ {usd(previewMonthlyUsd)}/mo
                            </Box>
                          </>
                        ) : logStoragePreview &&
                          logStoragePreview.measured === false &&
                          selectedLogMode !== "off" ? (
                          " · billed per GB logged"
                        ) : null}
                      </>
                    )}
                  </Typography>
                  {previewCountsTowardMinimum !== false && (
                    <Typography variant="caption" color="text.secondary">
                      Counts toward your monthly usage minimum.
                    </Typography>
                  )}
                  {previewHeadroom != null && (
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      sx={TABULAR}
                    >
                      {previewCap != null
                        ? `Your ${usd(previewCap)} spend cap leaves ${usd(previewHeadroom)} headroom.`
                        : `Leaves ${usd(previewHeadroom)} headroom under your spend cap.`}
                    </Typography>
                  )}
                </Stack>
              ) : null}
            </Box>
          )}

          {isExtending && (
            <Typography variant="body2" color="text.secondary">
              Starts today. Billed monthly on the extra GB kept, prorated by
              day.
            </Typography>
          )}

          {isShortening && (
            <Stack spacing={1.5}>
              <Alert severity="warning" data-testid="retention-shorten-warning">
                <Typography variant="subtitle2" fontWeight={600}>
                  7-day grace window before deletion
                </Typography>
                <Typography variant="body2" mt={0.25}>
                  {row?.label || "Data"} older than {selectedDays} days will be
                  deleted on {deletionDate}. You can cancel during the 7-day
                  grace window; after that, deletion cannot be undone.
                </Typography>
              </Alert>
              <TextField
                size="small"
                label="Type CONFIRM to shorten retention"
                value={confirmText}
                onChange={(e) => setConfirmText(e.target.value)}
                disabled={busy}
                placeholder="CONFIRM"
                helperText="Shortening a retention window schedules permanent deletion after 7 days."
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
          disabled={!hasChanges || !confirmValid || (isDeveloper && !isGatewayLogs)}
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
    extension_usd_per_gb_month: PropTypes.number,
    rate_usd_per_gb_mo: PropTypes.number,
    gateway_log_storage_mode: PropTypes.string,
    log_storage_mode: PropTypes.string,
    stored_gb: PropTypes.number,
    estimated_gb_30d: PropTypes.number,
    pending_change: PropTypes.object,
    pending_delete_at: PropTypes.string,
    allow_custom_days: PropTypes.bool,
  }),
  plan: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  onSaved: PropTypes.func,
};
