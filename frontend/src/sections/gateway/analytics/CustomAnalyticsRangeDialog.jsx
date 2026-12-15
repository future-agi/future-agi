import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import GatewayDateTimeField from "../components/GatewayDateTimeField";
import {
  isoToLocalInput,
  localInputToIso,
  timeZoneLabel,
} from "../logs/explorerFilters";
import { MAX_ANALYTICS_WINDOW_MS } from "./queryState";

// Matches the picker's own format, the way event times read in the tables.
const DATE_FORMAT_HINT = "Nov 20, 2026 10:00 AM";

// Mounted only while open: Cancel discards the draft, reopening reads the URL.
export default function CustomAnalyticsRangeDialog({
  start,
  end,
  onApply,
  onClose,
}) {
  const [from, setFrom] = useState(() => isoToLocalInput(start));
  const [to, setTo] = useState(() => isoToLocalInput(end));
  const asInstant = (value, original) => {
    if (!value) return "";
    if (value === isoToLocalInput(original)) return original;
    const iso = localInputToIso(value);
    // Reject normalized invalid dates or local times skipped by a DST change.
    return iso && isoToLocalInput(iso) === value ? iso : "";
  };
  const nextStart = asInstant(from, start);
  const nextEnd = asInstant(to, end);
  const span = Date.parse(nextEnd) - Date.parse(nextStart);
  // Each message sits under the field that is wrong.
  const fromError = nextStart ? "" : "Choose a valid From time.";
  const toError = !nextEnd
    ? "Choose a valid To time."
    : !nextStart
      ? ""
      : span <= 0
        ? "To must be after From."
        : span > MAX_ANALYTICS_WINDOW_MS
          ? "Choose an interval of at most 1,999 days."
          : "";
  const error = fromError || toError;

  return (
    <ClosableDialog
      open
      onClose={onClose}
      fullWidth
      maxWidth="sm"
      aria-labelledby="custom-analytics-title"
    >
      <DialogTitle
        id="custom-analytics-title"
        sx={{ fontSize: 16, fontWeight: 600 }}
      >
        Custom interval
      </DialogTitle>
      <DialogContent>
        <Stack spacing={1.5} sx={{ pt: 0.5 }}>
          <Typography typography="s2" color="text.secondary">
            Times are in {timeZoneLabel()}. This creates a fixed snapshot;
            Refresh keeps these bounds.
          </Typography>
          <Typography typography="s2" color="text.secondary">
            Date format: {DATE_FORMAT_HINT}
          </Typography>
          {/* Errors appear only when there is one: no blank line between From and To. */}
          <GatewayDateTimeField
            label="From"
            value={from}
            onChange={(next) => setFrom(next)}
            error={Boolean(fromError)}
            helperText={fromError || undefined}
          />
          <GatewayDateTimeField
            label="To"
            value={to}
            onChange={(next) => setTo(next)}
            error={Boolean(toError)}
            helperText={toError || undefined}
          />
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        <Button
          variant="contained"
          color="primary"
          disabled={Boolean(error)}
          onClick={() => {
            if (!error) onApply({ start: nextStart, end: nextEnd });
          }}
        >
          Apply
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

CustomAnalyticsRangeDialog.propTypes = {
  start: PropTypes.string.isRequired,
  end: PropTypes.string.isRequired,
  onApply: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};
