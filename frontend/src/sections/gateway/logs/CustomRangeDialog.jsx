import React, { useEffect, useState } from "react";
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
  dateFilterParam,
  isoToLocalInput,
  localInputToIso,
  timeZoneLabel,
} from "./explorerFilters";

const INCOMPLETE_DATE_MESSAGE = "Enter a full date and time.";
const NO_TIME_MESSAGE = "Choose a From or To time.";
const REVERSED_MESSAGE = "To must be on or after From.";

// The time range's Custom choice: just From and To, then Apply. The other
// filters stay in the Filters drawer.
export default function CustomRangeDialog({ open, filters, onClose, onApply }) {
  const [range, setRange] = useState({ startedAfter: "", startedBefore: "" });
  const [invalid, setInvalid] = useState({});
  const [submitted, setSubmitted] = useState(false);
  const [fieldsKey, setFieldsKey] = useState(0);

  useEffect(() => {
    if (!open) return;
    setRange({
      startedAfter: isoToLocalInput(filters.startedAfter),
      startedBefore: isoToLocalInput(filters.startedBefore),
    });
    setInvalid({});
    setSubmitted(false);
    setFieldsKey((n) => n + 1);
  }, [open, filters.startedAfter, filters.startedBefore]);

  const handleDate =
    (key) =>
    (value, { invalid: bad } = {}) => {
      setRange((prev) => ({ ...prev, [key]: value }));
      setInvalid((prev) => ({ ...prev, [key]: Boolean(bad) }));
    };

  // An unchanged field keeps the applied instant (seconds and offset).
  const instant = (key) =>
    range[key] && range[key] === isoToLocalInput(filters[key])
      ? dateFilterParam(filters[key]) || ""
      : localInputToIso(range[key]);
  const startedAfter = instant("startedAfter");
  const startedBefore = instant("startedBefore");
  const reversed = Boolean(
    startedAfter &&
      startedBefore &&
      new Date(startedBefore).getTime() < new Date(startedAfter).getTime(),
  );
  const empty = !startedAfter && !startedBefore;

  const fromError = invalid.startedAfter
    ? INCOMPLETE_DATE_MESSAGE
    : submitted && empty && !invalid.startedBefore
      ? NO_TIME_MESSAGE
      : undefined;
  const toError = invalid.startedBefore
    ? INCOMPLETE_DATE_MESSAGE
    : reversed
      ? REVERSED_MESSAGE
      : undefined;

  const handleApply = () => {
    setSubmitted(true);
    if (invalid.startedAfter || invalid.startedBefore || reversed || empty) {
      return;
    }
    onApply({
      ...filters,
      page: undefined,
      startedAfter: startedAfter || undefined,
      startedBefore: startedBefore || undefined,
    });
  };

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      fullWidth
      maxWidth="xs"
      aria-labelledby="logs-custom-range-title"
    >
      <DialogTitle
        id="logs-custom-range-title"
        sx={{
          fontSize: 16,
          fontWeight: 600,
        }}
      >
        Custom range
      </DialogTitle>
      <DialogContent>
        <Stack spacing={1.5} sx={{ pt: 0.5 }}>
          <GatewayDateTimeField
            key={`from-${fieldsKey}`}
            label="From"
            value={range.startedAfter}
            onChange={handleDate("startedAfter")}
            error={Boolean(fromError)}
            helperText={fromError}
          />
          <GatewayDateTimeField
            key={`to-${fieldsKey}`}
            label="To"
            value={range.startedBefore}
            onChange={handleDate("startedBefore")}
            error={Boolean(toError)}
            helperText={toError}
          />
          <Typography variant="caption" color="text.secondary">
            Times are in {timeZoneLabel()}, as the table shows them.
          </Typography>
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        <Button variant="contained" color="primary" onClick={handleApply}>
          Apply
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

CustomRangeDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  filters: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
  onApply: PropTypes.func.isRequired,
};
