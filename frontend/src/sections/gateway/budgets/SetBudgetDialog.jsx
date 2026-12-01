import React, { useState, useEffect } from "react";
import PropTypes from "prop-types";
import {
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  TextField,
  Stack,
  Alert,
  MenuItem,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { useSetBudget } from "../providers/hooks/useGatewayConfig";

const BUDGET_LEVELS = [
  {
    value: "org_limit",
    label: "Organization",
    description: "Overall spending limit for your entire organization",
  },
  {
    value: "hard_limit",
    label: "Hard Limit",
    description: "Absolute cap — requests are blocked when exceeded",
  },
];

const ACTIONS = [
  {
    value: "warn",
    label: "Warn",
    description: "Log a warning but allow the request",
  },
  {
    value: "block",
    label: "Block",
    description: "Reject the request with a 429 error",
  },
  {
    value: "throttle",
    label: "Throttle",
    description: "Rate limit requests when budget is exceeded",
  },
];

// The org-wide warn_threshold (a fraction) as the dialog's percentage, so an
// untouched field keeps the threshold the Settings tab set.
function alertThresholdFromWarn(warnThreshold) {
  const percent = Math.round(Number(warnThreshold) * 100);
  return percent >= 1 && percent <= 99 ? String(percent) : "80";
}

const SetBudgetDialog = ({
  open,
  onClose,
  gatewayId,
  budget,
  warnThreshold,
}) => {
  const isEditMode = Boolean(budget);
  const [level, setLevel] = useState("");
  const [limit, setLimit] = useState("");
  const [alertThreshold, setAlertThreshold] = useState(
    alertThresholdFromWarn(warnThreshold),
  );
  const [onExceed, setOnExceed] = useState("warn");

  const setBudgetMutation = useSetBudget();

  useEffect(() => {
    if (budget && open) {
      setLevel(budget.level || budget.name || "");
      setLimit(budget.limit || budget.max || budget.hard_cap || "");
      setAlertThreshold(
        budget.alert_threshold ??
          budget.alertThreshold ??
          alertThresholdFromWarn(warnThreshold),
      );
      setOnExceed(
        budget.on_exceed || budget.onExceed || budget.action || "warn",
      );
    } else if (open && !budget) {
      setLevel("");
      setLimit("");
      setAlertThreshold(alertThresholdFromWarn(warnThreshold));
      setOnExceed("warn");
    }
  }, [budget, open, warnThreshold]);

  const alertThresholdNumber = Number(alertThreshold);
  const alertThresholdValid =
    String(alertThreshold).trim() !== "" &&
    Number.isInteger(alertThresholdNumber) &&
    alertThresholdNumber >= 1 &&
    alertThresholdNumber <= 99;

  const handleSave = () => {
    if (!level || !limit || !alertThresholdValid) return;

    const config = {
      limit: Number(limit),
      alert_threshold: Number(alertThreshold),
      on_exceed: onExceed,
    };

    setBudgetMutation.mutate(
      { gatewayId, level, config },
      {
        onSuccess: () => {
          const label =
            BUDGET_LEVELS.find((b) => b.value === level)?.label || level;
          enqueueSnackbar(`Budget "${label}" saved`, { variant: "success" });
          onClose();
        },
        onError: () => {
          enqueueSnackbar("Failed to save budget", { variant: "error" });
        },
      },
    );
  };

  const selectedLevel = BUDGET_LEVELS.find((b) => b.value === level);

  return (
    <Dialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720 } }}
      fullWidth
    >
      <DialogTitle>{isEditMode ? "Edit Budget" : "Set Budget"}</DialogTitle>
      <DialogContent>
        <Stack spacing={2.5} mt={1}>
          <TextField
            label="Budget Level"
            select
            fullWidth
            required
            value={level}
            onChange={(e) => setLevel(e.target.value)}
            disabled={isEditMode}
            helperText={
              isEditMode
                ? "Budget level cannot be changed"
                : selectedLevel?.description ||
                  "Select what this budget applies to"
            }
          >
            {BUDGET_LEVELS.map((opt) => (
              <MenuItem key={opt.value} value={opt.value}>
                {opt.label}
              </MenuItem>
            ))}
          </TextField>

          <TextField
            label="Monthly Limit ($)"
            type="number"
            fullWidth
            required
            value={limit}
            onChange={(e) => setLimit(e.target.value)}
            placeholder="1000"
            helperText="Maximum spend in USD per billing period"
            inputProps={{ min: 0, step: 100 }}
          />

          <TextField
            label="Alert Threshold (%)"
            type="number"
            fullWidth
            value={alertThreshold}
            onChange={(e) => setAlertThreshold(e.target.value)}
            helperText="One threshold applies to all of the organization's budgets, and saving here sets it. With budgets enabled in gateway settings, when a budget's spend first reaches this percentage of its limit in a period, email alerts and webhooks subscribed to Budget Warning are sent once (whole number, 1-99)"
            error={!alertThresholdValid}
            inputProps={{ min: 1, max: 99, step: 1 }}
          />

          <TextField
            label="When Limit Exceeded"
            select
            fullWidth
            value={onExceed}
            onChange={(e) => setOnExceed(e.target.value)}
          >
            {ACTIONS.map((a) => (
              <MenuItem key={a.value} value={a.value}>
                <Stack>
                  <Typography variant="body2">{a.label}</Typography>
                  <Typography variant="caption" color="text.secondary">
                    {a.description}
                  </Typography>
                </Stack>
              </MenuItem>
            ))}
          </TextField>

          {setBudgetMutation.isError && (
            <Alert severity="error">
              {setBudgetMutation.error?.message || "Failed to save budget"}
            </Alert>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        <Button
          variant="contained"
          onClick={handleSave}
          disabled={
            !level ||
            !limit ||
            !alertThresholdValid ||
            setBudgetMutation.isPending
          }
        >
          {setBudgetMutation.isPending ? "Saving..." : "Save"}
        </Button>
      </DialogActions>
    </Dialog>
  );
};

SetBudgetDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  gatewayId: PropTypes.string,
  budget: PropTypes.object,
  warnThreshold: PropTypes.number,
};

export default SetBudgetDialog;
