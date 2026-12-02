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
  IconButton,
} from "@mui/material";
import { Icon } from "@iconify/react";
import { enqueueSnackbar } from "notistack";
import { useSetBudget } from "../providers/hooks/useGatewayConfig";
import {
  MAX_ALERT_THRESHOLDS,
  gatewayHardLimit,
  orgAlertPercents,
} from "./budgetThresholds";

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

const DEFAULT_ALERT_THRESHOLD = "80";

const ALERT_THRESHOLDS_HELP =
  "Alert thresholds apply to all of the organization's budgets, and saving " +
  "here sets them. When a budget's spend first reaches each percentage of " +
  "its limit in a period, email alerts and webhooks subscribed to Budget " +
  "Warning are sent once for that threshold. Percentages between 0 and 100, " +
  `up to ${MAX_ALERT_THRESHOLDS}.`;

const THRESHOLD_RANGE_ERROR = "Number between 0 and 100";

const BUDGETS_OFF_BLOCKED_TEXT =
  "Budgets are turned off in gateway Settings, and other budgets are set " +
  "there. Saving here would turn budgets on and start enforcing those too, " +
  "so turn budgets on in gateway Settings first.";

// Same rule and wording as the server, which refuses such a save.
const BUDGETS_OFF_WOULD_BLOCK_TEXT =
  "Budgets are turned off in gateway Settings. Saving this budget would turn " +
  "them on, and another stored budget setting (a budget set to Block, or the " +
  "Settings hard limit) would then block requests. Remove or change that " +
  "budget, or turn budgets on in gateway Settings first.";

const BUDGETS_OFF_INFO_TEXT =
  "Budgets are turned off in gateway Settings. Saving this budget turns " +
  "them on, so it is enforced and its alert thresholds send warnings.";

// Budget levels the gateway enforces once budgets are on. Entries with a
// positive limit there are set in gateway Settings, not in this dialog.
const HIERARCHY_BUDGET_KEYS = ["teams", "users", "keys", "tags"];

function hasPositiveLimit(value) {
  const raw = value && typeof value === "object" ? value.limit : value;
  if (typeof raw === "boolean") return false;
  const n = Number(raw);
  return Number.isFinite(n) && n > 0;
}

// Whether turning budgets on would also start enforcing budgets this dialog
// did not save. Mirrors the server's check, which refuses such a save.
function hasBudgetsOutsideDialog(budgetsConfig, level) {
  if (!budgetsConfig || typeof budgetsConfig !== "object") return false;
  const inHierarchy = HIERARCHY_BUDGET_KEYS.some((key) => {
    const entries = budgetsConfig[key];
    return (
      entries &&
      typeof entries === "object" &&
      Object.values(entries).some(hasPositiveLimit)
    );
  });
  if (inHierarchy) return true;
  const orgEntry = ["organization", "org"].some((key) => {
    const entry = budgetsConfig[key];
    return entry && typeof entry === "object" && hasPositiveLimit(entry);
  });
  if (orgEntry) return true;
  // The Settings tab stores org_limit as a number; the dialog stores an
  // object, and saving the Organization level here replaces it.
  return ["org_limit", "orgLimit"].some((key) => {
    if (key === level) return false;
    const value = budgetsConfig[key];
    return typeof value !== "object" && hasPositiveLimit(value);
  });
}

// Each threshold row has a stable id, so removing one does not hand its
// input to the next row.
let nextThresholdRowId = 0;

function thresholdRows(values) {
  return values.map((value) => {
    nextThresholdRowId += 1;
    return { id: nextThresholdRowId, value };
  });
}

// The org-wide warning thresholds (fractions) as the dialog's percentages,
// so an untouched dialog keeps the thresholds already set.
function alertThresholdsFromWarn(warnThreshold, warnThresholds) {
  const percents = orgAlertPercents(warnThreshold, warnThresholds);
  if (!percents.length) return [DEFAULT_ALERT_THRESHOLD];
  return percents.slice(0, MAX_ALERT_THRESHOLDS).map(String);
}

// Thresholds are org-wide, so the org's current ones win over the values a
// budget level stored when it was saved, which a later save may have changed.
function alertThresholdsFromBudget(budget, warnThreshold, warnThresholds) {
  if (orgAlertPercents(warnThreshold, warnThresholds).length) {
    return alertThresholdsFromWarn(warnThreshold, warnThresholds);
  }
  const list = budget.alert_thresholds ?? budget.alertThresholds;
  if (Array.isArray(list) && list.length) {
    return list.slice(0, MAX_ALERT_THRESHOLDS).map(String);
  }
  const single = budget.alert_threshold ?? budget.alertThreshold;
  if (single != null) return [String(single)];
  return [DEFAULT_ALERT_THRESHOLD];
}

function thresholdError(value, index, values) {
  const text = String(value).trim();
  const n = Number(text);
  if (text === "" || !Number.isFinite(n) || n <= 0 || n >= 100) {
    return THRESHOLD_RANGE_ERROR;
  }
  const firstIndex = values.findIndex(
    (other) => String(other).trim() !== "" && Number(other) === n,
  );
  if (firstIndex !== index) return "This threshold is already set";
  return "";
}

const SetBudgetDialog = ({
  open,
  onClose,
  gatewayId,
  budget,
  warnThreshold,
  warnThresholds,
  budgetsConfig,
}) => {
  const isEditMode = Boolean(budget);
  const [level, setLevel] = useState("");
  const [limit, setLimit] = useState("");
  const [thresholdInputs, setThresholdInputs] = useState(() =>
    thresholdRows(alertThresholdsFromWarn(warnThreshold, warnThresholds)),
  );
  const [onExceed, setOnExceed] = useState("warn");

  const setBudgetMutation = useSetBudget();

  useEffect(() => {
    if (budget && open) {
      setLevel(budget.level || budget.name || "");
      setLimit(budget.limit || budget.max || budget.hard_cap || "");
      setThresholdInputs(
        thresholdRows(
          alertThresholdsFromBudget(budget, warnThreshold, warnThresholds),
        ),
      );
      setOnExceed(
        budget.on_exceed || budget.onExceed || budget.action || "warn",
      );
    } else if (open && !budget) {
      setLevel("");
      setLimit("");
      setThresholdInputs(
        thresholdRows(alertThresholdsFromWarn(warnThreshold, warnThresholds)),
      );
      setOnExceed("warn");
    }
  }, [budget, open, warnThreshold, warnThresholds]);

  const alertThresholds = thresholdInputs.map((row) => row.value);
  const thresholdErrors = alertThresholds.map(thresholdError);
  const alertThresholdsValid =
    alertThresholds.length >= 1 &&
    alertThresholds.length <= MAX_ALERT_THRESHOLDS &&
    thresholdErrors.every((error) => !error);

  const budgetsEnabled = Boolean(budgetsConfig?.enabled);
  const blockedByOtherBudgets =
    !budgetsEnabled && hasBudgetsOutsideDialog(budgetsConfig, level);
  // Turning budgets on must not start blocking requests when this budget is
  // not set to Block: decided on what the gateway would get, as the server
  // decides it.
  const wouldStartBlocking =
    !budgetsEnabled &&
    !blockedByOtherBudgets &&
    Boolean(level) &&
    onExceed !== "block" &&
    gatewayHardLimit({
      ...(budgetsConfig || {}),
      [level]: { limit: Number(limit), on_exceed: onExceed },
    });
  const saveRefused = blockedByOtherBudgets || wouldStartBlocking;

  const updateThreshold = (id, value) => {
    setThresholdInputs((prev) =>
      prev.map((row) => (row.id === id ? { ...row, value } : row)),
    );
  };

  const addThreshold = () => {
    setThresholdInputs((prev) =>
      prev.length >= MAX_ALERT_THRESHOLDS
        ? prev
        : [...prev, ...thresholdRows([""])],
    );
  };

  const removeThreshold = (id) => {
    setThresholdInputs((prev) =>
      prev.length <= 1 ? prev : prev.filter((row) => row.id !== id),
    );
  };

  const handleSave = () => {
    if (!level || !limit || !alertThresholdsValid || saveRefused) {
      return;
    }

    const percents = alertThresholds.map(Number).sort((a, b) => a - b);
    const config = {
      limit: Number(limit),
      // The lowest threshold, for readers of the single legacy value.
      alert_threshold: percents[0],
      on_exceed: onExceed,
    };
    if (percents.length > 1) {
      config.alert_thresholds = percents;
    }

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

          <Stack spacing={1.5}>
            {thresholdInputs.map((row, index) => (
              <Stack
                key={row.id}
                direction="row"
                spacing={1}
                alignItems="flex-start"
              >
                <TextField
                  label={
                    index === 0
                      ? "Alert Threshold (%)"
                      : `Alert Threshold ${index + 1} (%)`
                  }
                  type="number"
                  fullWidth
                  value={row.value}
                  onChange={(e) => updateThreshold(row.id, e.target.value)}
                  error={Boolean(thresholdErrors[index])}
                  helperText={thresholdErrors[index] || undefined}
                  inputProps={{ min: 0, max: 100, step: "any" }}
                />
                {thresholdInputs.length > 1 && (
                  <IconButton
                    aria-label={`Remove threshold ${index + 1}`}
                    onClick={() => removeThreshold(row.id)}
                    sx={{ mt: 1 }}
                  >
                    <Icon icon="solar:trash-bin-trash-linear" width={18} />
                  </IconButton>
                )}
              </Stack>
            ))}
            <Stack direction="row" alignItems="center" spacing={1}>
              <Button
                size="small"
                variant="text"
                onClick={addThreshold}
                disabled={thresholdInputs.length >= MAX_ALERT_THRESHOLDS}
                startIcon={<Icon icon="solar:add-circle-linear" width={16} />}
              >
                Add threshold
              </Button>
            </Stack>
            <Typography variant="caption" color="text.secondary">
              {ALERT_THRESHOLDS_HELP}
            </Typography>
          </Stack>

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

          {blockedByOtherBudgets && (
            <Alert severity="warning">{BUDGETS_OFF_BLOCKED_TEXT}</Alert>
          )}
          {wouldStartBlocking && (
            <Alert severity="warning">{BUDGETS_OFF_WOULD_BLOCK_TEXT}</Alert>
          )}
          {!budgetsEnabled && !saveRefused && (
            <Alert severity="info">{BUDGETS_OFF_INFO_TEXT}</Alert>
          )}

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
            !alertThresholdsValid ||
            saveRefused ||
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
  warnThresholds: PropTypes.arrayOf(PropTypes.number),
  budgetsConfig: PropTypes.object,
};

export default SetBudgetDialog;
