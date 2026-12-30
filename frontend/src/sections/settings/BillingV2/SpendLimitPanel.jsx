/**
 * Spend limit — the org's monthly hard cap and its alert thresholds.
 *
 * Shows only what the server sent: the cap, this cycle's spend against it
 * (when Usage's figure is available) and the alerts. Nothing is filled in
 * from a plan default. "Edit limit" opens a dialog that saves the cap and the
 * alerts together through POST /usage/update-billing-details/ (partial body).
 */

import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  DialogActions,
  DialogContent,
  DialogTitle,
  InputAdornment,
  LinearProgress,
  Skeleton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { ClosableDialog } from "src/components/custom-dialog";
import { useGatewayAdmin } from "src/sections/gateway/hooks/useGatewayAdmin";
import {
  ALERT_THRESHOLD_OPTIONS,
  useUpdateBillingSettings,
} from "src/hooks/use-billing-settings";
import { formatExactMoney } from "src/sections/common/format/money";
import { positiveUsd, useRawBillingSettings } from "./useRawBillingSettings";
import { hasBillingV2DetailsWriteSupport } from "./retentionConstants";
import { AMOUNT_IN_WORDS, typedDollars } from "./spendLimitAmount";

const usd = (value) => formatExactMoney(value, { grouping: true });

const SPEND_LIMIT_EDIT_REASON =
  "Only an organization Owner or Admin can change the spend limit.";

function parseSuggestedHardCap() {
  if (typeof window === "undefined") return null;
  const params = new URLSearchParams(window.location.search || "");
  const raw = params.get("suggested_hard_cap");
  if (!raw) return null;
  const num = Number(raw);
  return Number.isFinite(num) && num > 0 ? num : null;
}

function sortedThresholds(list) {
  return Array.isArray(list)
    ? [...new Set(list.map(Number).filter(Number.isFinite))].sort(
        (a, b) => a - b,
      )
    : [];
}

function sameList(a, b) {
  return a.length === b.length && a.every((v, i) => v === b[i]);
}

function thresholdsText(list) {
  if (list.length === 0) return "No spend alerts";
  return `Alerts at ${list.map((pct) => `${pct}%`).join(", ")}`;
}

function EditSpendLimitDialog({ open, onClose, savedCap, savedThresholds, suggestedCap = null }) {
  const [capInput, setCapInput] = useState("");
  const [thresholds, setThresholds] = useState([]);

  const updateMutation = useUpdateBillingSettings({
    onError: (err) => {
      enqueueSnackbar(
        err?.result || err?.message || "Could not update the spend limit",
        { variant: "error" },
      );
    },
  });

  const resetFromSaved = () => {
    const initialCap = suggestedCap != null ? suggestedCap : savedCap;
    setCapInput(initialCap != null ? String(initialCap) : "");
    setThresholds(savedThresholds);
  };

  const trimmed = capInput.trim();
  const parsedCap = typedDollars(trimmed);
  const capInvalid = parsedCap == null;
  const capChanged = !capInvalid && parsedCap !== savedCap;
  const thresholdsChanged = !sameList(thresholds, savedThresholds);
  const busy = updateMutation.isPending;

  const toggleThreshold = (pct) => {
    setThresholds((prev) =>
      prev.includes(pct)
        ? prev.filter((p) => p !== pct)
        : sortedThresholds([...prev, pct]),
    );
  };

  const handleSave = () => {
    if (!hasBillingV2DetailsWriteSupport() || capInvalid || busy) return;
    const patch = {};
    if (capChanged) patch.hard_cap_usd = parsedCap;
    if (thresholdsChanged) patch.alert_thresholds = thresholds;
    if (Object.keys(patch).length === 0) {
      onClose();
      return;
    }
    updateMutation.mutate(patch, {
      onSuccess: () => {
        enqueueSnackbar(
          capChanged
            ? `Spend limit saved (${usd(parsedCap)} per month)`
            : "Spend alerts saved",
          { variant: "success" },
        );
        onClose();
      },
    });
  };

  return (
    <ClosableDialog
      open={open}
      onClose={() => {
        if (!busy) onClose();
      }}
      TransitionProps={{ onEnter: resetFromSaved }}
      maxWidth="xs"
      fullWidth
    >
      <DialogTitle>Edit spend limit</DialogTitle>
      <DialogContent>
        <Stack spacing={3} mt={1}>
          <TextField
            size="small"
            label="Monthly hard cap (USD)"
            inputMode="decimal"
            value={capInput}
            onChange={(e) => setCapInput(e.target.value)}
            disabled={busy}
            error={trimmed !== "" && capInvalid}
            helperText={
              trimmed !== "" && capInvalid
                ? AMOUNT_IN_WORDS
                : "Usage pauses when this cycle's spend reaches the cap."
            }
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">$</InputAdornment>
              ),
            }}
            inputProps={{
              "data-testid": "hard-cap-input",
              style: { fontVariantNumeric: "tabular-nums" },
            }}
            fullWidth
          />
          <Box>
            <Typography variant="subtitle2" fontWeight={600} mb={0.5}>
              Alert thresholds
            </Typography>
            <Typography
              variant="caption"
              color="text.secondary"
              display="block"
              mb={1.5}
            >
              Email billing contacts as this cycle&apos;s spend crosses each
              share of the cap.
            </Typography>
            <Stack
              direction="row"
              spacing={1}
              flexWrap="wrap"
              useFlexGap
              role="group"
              aria-label="Alert thresholds"
            >
              {ALERT_THRESHOLD_OPTIONS.map((pct) => {
                const active = thresholds.includes(pct);
                return (
                  <Chip
                    key={pct}
                    label={`${pct}%`}
                    clickable
                    disabled={busy}
                    onClick={() => toggleThreshold(pct)}
                    color={active ? "primary" : "default"}
                    variant={active ? "filled" : "outlined"}
                    aria-pressed={active}
                    data-testid={`alert-threshold-${pct}`}
                    icon={
                      <Iconify
                        icon={
                          active
                            ? "solar:check-circle-bold"
                            : "solar:bell-linear"
                        }
                        width={14}
                      />
                    }
                    sx={{ fontVariantNumeric: "tabular-nums", px: 0.5 }}
                  />
                );
              })}
            </Stack>
          </Box>
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button variant="outlined" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <LoadingButton
          variant="contained"
          color="primary"
          onClick={handleSave}
          loading={busy}
          disabled={capInvalid || (!capChanged && !thresholdsChanged)}
          data-testid="save-hard-cap-btn"
        >
          Save
        </LoadingButton>
      </DialogActions>
    </ClosableDialog>
  );
}

EditSpendLimitDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  savedCap: PropTypes.number,
  savedThresholds: PropTypes.arrayOf(PropTypes.number).isRequired,
  suggestedCap: PropTypes.number,
};

/**
 * @param {number|null} spend This cycle's spend from Usage, or null when it
 *   isn't known (then no bar is drawn).
 * @param {string|null} title Column heading; null when the card already says
 *   "Spend limit".
 */
export default function SpendLimitPanel({ spend = null, title = null }) {
  const { canEdit: roleCanEdit } = useGatewayAdmin();
  const billingWriteReady = hasBillingV2DetailsWriteSupport();
  const canEdit = roleCanEdit && billingWriteReady;
  const reasonId = useId();
  const headingId = useId();
  const [editOpen, setEditOpen] = useState(false);
  const { data: raw, isLoading, isError } = useRawBillingSettings();
  const suggestedHardCap = parseSuggestedHardCap();
  const applySuggestedMutation = useUpdateBillingSettings({
    onSuccess: () => {
      enqueueSnackbar(
        `Spend limit saved (${usd(suggestedHardCap)} per month)`,
        { variant: "success" },
      );
    },
    onError: (err) => {
      enqueueSnackbar(
        err?.result || err?.message || "Could not update the spend limit",
        { variant: "error" },
      );
    },
  });

  const cap = positiveUsd(raw?.hard_cap_usd);
  const thresholds = sortedThresholds(raw?.alert_thresholds);
  const knownSpend = Number.isFinite(spend) && spend >= 0 ? spend : null;
  const usedPct =
    cap != null && knownSpend != null ? (knownSpend / cap) * 100 : null;
  let barColor = "primary";
  if (usedPct != null && usedPct >= 100) barColor = "error";
  else if (usedPct != null && usedPct >= 80) barColor = "warning";

  let body;
  if (isLoading) {
    body = (
      <Box>
        <Skeleton variant="text" width={180} />
        <Skeleton variant="rounded" height={6} sx={{ my: 1 }} />
        <Skeleton variant="text" width={140} />
      </Box>
    );
  } else if (isError && !raw) {
    body = (
      <Typography variant="body2" color="text.secondary">
        The spend limit couldn&apos;t be loaded.
      </Typography>
    );
  } else if (cap == null) {
    body = (
      <Box data-testid="spend-limit-summary">
        <Typography variant="body2" fontWeight={500}>
          No spend limit set
        </Typography>
        <Typography variant="caption" color="text.secondary" display="block">
          Set a monthly cap to pause usage before spend goes past it.
        </Typography>
      </Box>
    );
  } else {
    body = (
      <Box data-testid="spend-limit-summary">
        {usedPct != null ? (
          <>
            <Typography
              variant="body2"
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              <Box component="span" fontWeight={600}>
                {usd(knownSpend)}
              </Box>{" "}
              of {usd(cap)} used this cycle
            </Typography>
            <LinearProgress
              variant="determinate"
              value={Math.min(100, usedPct)}
              color={barColor}
              aria-label="Spend this cycle against the monthly cap"
              sx={{ height: 6, borderRadius: 999, my: 1 }}
            />
          </>
        ) : (
          <Typography
            variant="body2"
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            <Box component="span" fontWeight={600}>
              {usd(cap)}
            </Box>{" "}
            monthly cap
          </Typography>
        )}
        <Typography variant="caption" color="text.secondary" display="block">
          Usage pauses at the cap · {thresholdsText(thresholds)}
        </Typography>
      </Box>
    );
  }

  return (
    <Box
      component="section"
      aria-labelledby={title ? headingId : undefined}
      aria-label={title ? undefined : "Spend limit"}
      data-testid="spend-limit-panel"
      sx={{ display: "flex", flexDirection: "column", gap: 1.5, minWidth: 0 }}
    >
      {title && (
        <Typography
          id={headingId}
          component="h3"
          variant="subtitle2"
          fontWeight={600}
        >
          {title}
        </Typography>
      )}
      {suggestedHardCap != null && (
        <Alert
          severity="info"
          data-testid="suggested-hard-cap-banner"
          action={
            canEdit ? (
              <LoadingButton
                size="small"
                color="inherit"
                loading={applySuggestedMutation.isPending}
                onClick={() => {
                  if (!billingWriteReady) return;
                  applySuggestedMutation.mutate({
                    hard_cap_usd: suggestedHardCap,
                  });
                }}
              >
                Save spend limit
              </LoadingButton>
            ) : undefined
          }
        >
          Suggested monthly spend limit:{" "}
          <strong>{usd(suggestedHardCap)}</strong>
          {cap != null ? ` (current limit: ${usd(cap)})` : ""}. Save to apply
          this limit before enabling your add-on.
        </Alert>
      )}
      {body}
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        flexWrap="wrap"
        useFlexGap
      >
        <Button
          variant="outlined"
          size="small"
          onClick={() => setEditOpen(true)}
          disabled={!canEdit || isLoading || (isError && !raw)}
          aria-describedby={roleCanEdit ? undefined : reasonId}
          data-testid="edit-spend-limit-btn"
        >
          Edit limit
        </Button>
        {!roleCanEdit && (
          <Typography id={reasonId} variant="caption" color="text.secondary">
            {SPEND_LIMIT_EDIT_REASON}
          </Typography>
        )}
      </Stack>
      <EditSpendLimitDialog
        open={canEdit && editOpen}
        onClose={() => setEditOpen(false)}
        savedCap={cap}
        savedThresholds={thresholds}
        suggestedCap={suggestedHardCap}
      />
    </Box>
  );
}

SpendLimitPanel.propTypes = {
  spend: PropTypes.number,
  title: PropTypes.string,
};
