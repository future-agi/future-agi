import React, { useCallback, useLayoutEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  TextField,
  Stack,
  Alert,
  Link,
  MenuItem,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import { enqueueSnackbar } from "notistack";
import { RouterLink } from "src/routes/components";
import useCardLayout, { CARD_QUERY } from "../components/useCardLayout";
import { useSetBudget } from "../providers/hooks/useGatewayConfig";
import {
  isPendingSaveTimeout,
  PENDING_SAVE_TIMEOUT_MESSAGE,
  usePendingSave,
} from "../hooks/usePendingSave";
import { formatCostUpperBound } from "../utils/formatters";
import { budgetRows, carriedPeriod, entryAction } from "./budgetLevels";
import {
  ALERT_PERCENT_ERROR,
  isAlertPercent,
  percentFromFraction,
} from "./alertThreshold";

const BUDGET_LEVELS = [
  {
    value: "org_limit",
    label: "Organization",
    description: "Overall spending limit for your entire organization",
  },
  {
    value: "hard_limit",
    label: "Hard limit",
    description:
      "Alternative organization limit; the action below determines what happens",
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
    description:
      "Past the limit, allow only the set number of requests a minute on each gateway replica; the rest get a 429 with Retry-After",
  },
];

const DEFAULT_THROTTLE_RPM = "1";
const EMPTY_DRAFT = {
  level: "",
  limit: "",
  alertThreshold: "80",
  // A new org budget blocks, as Org Config's Hard limit switch does by
  // default. A stored budget loads its own action.
  onExceed: "block",
  throttleRpm: DEFAULT_THROTTLE_RPM,
};

// The transport has its own timeout; either timer can settle first.
const didSaveTimeOut = (error) =>
  isPendingSaveTimeout(error) ||
  ["ECONNABORTED", "ETIMEDOUT"].includes(error?.transportCode ?? error?.code) ||
  /^timeout of \d+ms/.test(error?.message || "");
const phoneControlSx = { [`@media ${CARD_QUERY}`]: { minHeight: 44 } };

// The period the gateway applies to the limit (the org's period; set in
// Org config > Budgets), as the limit field's helper text states it.
const PERIOD_TEXT = {
  daily: "per day (resets at 00:00 UTC)",
  weekly: "per week (resets Monday 00:00 UTC)",
  monthly: "per month (resets on the 1st, 00:00 UTC)",
  total: "in total (never resets)",
};

function limitHelperText(period) {
  const text = PERIOD_TEXT[period] || PERIOD_TEXT.monthly;
  return `Maximum spend in USD ${text}; the period is set in Org config > Budgets`;
}

// A throttle rate the gateway takes: a whole number from 1.
function isThrottleRpm(value) {
  return /^\d+$/.test(String(value).trim()) && Number(value) >= 1;
}

const SetBudgetDialog = ({
  open,
  onClose,
  gatewayId,
  budget,
  period = "monthly",
  storedBudgets,
  budgetEditorHref,
  canEdit = true,
}) => {
  const isEditMode = Boolean(budget);
  const phone = useCardLayout();
  const [draft, setDraft] = useState(EMPTY_DRAFT);
  const latestDraft = useRef(draft);
  const [saveNote, setSaveNote] = useState("");
  const { mutateAsync } = useSetBudget();
  const { run, reset, pending, error } = usePendingSave();
  const timedOut = didSaveTimeOut(error);
  const { level, limit, alertThreshold, onExceed, throttleRpm } = draft;

  const replaceDraft = useCallback((next) => {
    latestDraft.current = next;
    setDraft(next);
  }, []);
  const updateField = (field, value) =>
    replaceDraft({ ...latestDraft.current, [field]: value });

  useLayoutEffect(() => {
    reset();
    setSaveNote("");
    if (!open) return;
    replaceDraft(
      budget
        ? {
            level: budget.level || budget.name || "",
            limit: String(budget.limit ?? budget.max ?? budget.hard_cap ?? ""),
            alertThreshold: String(
              budget.alert_threshold ?? budget.alertThreshold ?? "80",
            ),
            onExceed:
              entryAction(budget) ||
              (budget.level === "hard_limit" ? "block" : "warn"),
            throttleRpm: String(
              budget.throttle_rpm ?? budget.throttleRpm ?? DEFAULT_THROTTLE_RPM,
            ),
          }
        : EMPTY_DRAFT,
    );
  }, [budget, open, gatewayId, reset, replaceDraft]);

  const handleClose = () => {
    reset();
    onClose();
  };

  const throttling = onExceed === "throttle";
  const throttleRpmValid = !throttling || isThrottleRpm(throttleRpm);
  const alertThresholdValid = isAlertPercent(alertThreshold);
  const alertPercent = Number(alertThreshold);
  const limitValid =
    String(limit).trim() !== "" &&
    Number.isFinite(Number(limit)) &&
    Number(limit) >= 0;
  const limitError =
    limit === ""
      ? "Enter a limit, or 0 for no limit."
      : "Enter a limit of 0 or more.";
  // Don't mark an untouched create field as an error, but an edit that was
  // cleared needs the same explanation at the field and in the footer.
  const showLimitError = !limitValid && (isEditMode || limit !== "");
  const canSave =
    canEdit &&
    BUDGET_LEVELS.some((item) => item.value === level) &&
    limitValid &&
    throttleRpmValid &&
    alertThresholdValid;
  // Why Save is off, said next to it (nothing when it is only busy or the
  // viewer cannot edit).
  const saveBlockedReason = !canEdit
    ? ""
    : !BUDGET_LEVELS.some((item) => item.value === level)
      ? "Choose a budget level to save."
      : !limitValid
        ? limitError
        : !alertThresholdValid
          ? "Enter an alert threshold above 0 and up to 100."
          : !throttleRpmValid
            ? "Enter requests per minute as a whole number from 1."
            : "";
  // Reuse the table's precedence rules; saving the alternate entry is not
  // an additional cap. The existing set-budget payload stays unchanged.
  const replacedBudget =
    level &&
    budgetRows(storedBudgets).find(
      (row) => row.group === "org" && row.inForce && row.level !== level,
    );
  // Saved here, this budget is the one in force, and no other stored one applies.
  const hasOtherOrgBudget =
    level &&
    budgetRows(storedBudgets).some(
      (row) => row.group === "org" && row.level !== level,
    );
  const savedPeriod = carriedPeriod(storedBudgets, level) || period;
  const allowance = `${formatCostUpperBound(Number(limit))} ${PERIOD_TEXT[savedPeriod] || PERIOD_TEXT.monthly}`;
  const preview =
    Number(limit) === 0
      ? hasOtherOrgBudget
        ? "0 means that your organization has no limit. Team, user, key and tag budgets and admission caps still apply."
        : "0 means no limit for this entry. Other budgets and admission caps still apply."
      : onExceed === "block"
        ? `With budget enforcement on, this budget rejects requests past ${allowance} with a 429 error.`
        : throttling
          ? `With budget enforcement on, past ${allowance}, this budget allows ${throttleRpm} requests a minute per gateway replica; the rest get a 429 with Retry-After.`
          : `With budget enforcement on, this budget allows requests past ${allowance} and logs warnings; other limits still apply.`;

  const handleSave = () => {
    if (!canSave || pending) return;
    setSaveNote("");

    // saved_at is the page's "Last saved". Which of the Organization and Hard
    // limit budgets is enforced, the server marks as it saves.
    const config = {
      limit: Number(limit),
      alert_threshold: Number(alertThreshold),
      on_exceed: onExceed,
      saved_at: new Date().toISOString(),
      ...(throttling ? { throttle_rpm: Number(throttleRpm) } : {}),
    };

    run(draft, () => mutateAsync({ gatewayId, level, config }), {
      onSuccess: (_result, { snapshot }) => {
        if (
          Object.keys(snapshot).some(
            (field) => snapshot[field] !== latestDraft.current[field],
          )
        ) {
          setSaveNote("Saved. Your newer changes are not saved yet.");
          return;
        }
        const label =
          BUDGET_LEVELS.find((b) => b.value === level)?.label || level;
        enqueueSnackbar(`Budget "${label}" saved`, {
          variant: "success",
          // The dialog closes after Save, so keep the receipt off navigation.
          ...(phone && {
            anchorOrigin: { vertical: "bottom", horizontal: "center" },
            TransitionProps: { direction: "up" },
          }),
        });
        handleClose();
      },
      onError: (failure) => {
        // A saved change with failed sync already has its own warning.
        if (!didSaveTimeOut(failure) && !failure?.savedButNotApplied) {
          enqueueSnackbar("Failed to save budget", { variant: "error" });
        }
      },
    });
  };

  const selectedLevel = BUDGET_LEVELS.find((b) => b.value === level);

  return (
    <ClosableDialog
      open={open}
      onClose={handleClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720 } }}
      fullWidth
    >
      <DialogTitle>{isEditMode ? "Edit budget" : "Set budget"}</DialogTitle>
      <DialogContent>
        <Stack spacing={2.5} mt={1}>
          <TextField
            label="Budget level"
            select
            fullWidth
            required
            value={level}
            onChange={(e) => updateField("level", e.target.value)}
            disabled={isEditMode}
            InputLabelProps={{ shrink: true }}
            SelectProps={{
              displayEmpty: true,
              renderValue: (value) =>
                BUDGET_LEVELS.find((b) => b.value === value)?.label || (
                  <Typography component="span" color="text.disabled">
                    Choose a level
                  </Typography>
                ),
            }}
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
            label="Limit ($)"
            type="number"
            fullWidth
            required
            value={limit}
            onChange={(e) => updateField("limit", e.target.value)}
            placeholder="e.g. 1,000"
            error={showLimitError}
            sx={{
              "& .MuiOutlinedInput-root": phoneControlSx,
              "& .MuiOutlinedInput-root.Mui-error .MuiOutlinedInput-notchedOutline":
                {
                  borderColor: "error.main",
                },
            }}
            helperText={
              showLimitError ? (
                limitError
              ) : (
                <>
                  {`${limitHelperText(savedPeriod)}. Use 0 for no limit.`}
                  {budgetEditorHref && (
                    <>
                      {" "}
                      <Link
                        color="text.link"
                        underline="hover"
                        component={RouterLink}
                        href={budgetEditorHref}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        {canEdit ? "Change period" : "View period"}
                      </Link>
                    </>
                  )}
                </>
              )
            }
            inputProps={{ min: 0, step: 0.01 }}
          />

          <TextField
            label="Alert threshold (%)"
            type="number"
            fullWidth
            value={alertThreshold}
            onChange={(e) => updateField("alertThreshold", e.target.value)}
            error={!alertThresholdValid}
            sx={{ "& .MuiOutlinedInput-root": phoneControlSx }}
            helperText={
              !alertThresholdValid
                ? ALERT_PERCENT_ERROR
                : alertPercent < 1
                  ? `Alerts at ${alertPercent}% of the limit, not ${percentFromFraction(alertPercent)}%.`
                  : "80 means 80% of the limit, 0.8 means 0.8%; crossing it triggers budget.warning alerts and webhooks once per period."
            }
            inputProps={{ min: 0, max: 100, step: "any" }}
          />

          <TextField
            label="When limit is exceeded"
            select
            fullWidth
            value={onExceed}
            onChange={(e) => updateField("onExceed", e.target.value)}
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

          {throttling && (
            <TextField
              label="Requests per minute"
              type="number"
              fullWidth
              required
              value={throttleRpm}
              onChange={(e) => updateField("throttleRpm", e.target.value)}
              error={!throttleRpmValid}
              helperText={
                throttleRpmValid
                  ? "Past the limit, each gateway replica allows this many requests a minute for this budget, so N replicas allow up to N times this"
                  : "Enter a whole number from 1"
              }
              inputProps={{ min: 1, step: 1 }}
            />
          )}

          {level && limitValid && throttleRpmValid && (
            <Alert severity="info" aria-label="Budget preview">
              {preview}
            </Alert>
          )}
          {onExceed === "block" && !(limitValid && Number(limit) === 0) && (
            <Typography
              variant="caption"
              color="text.secondary"
              data-testid="unpriced-models-budget-note"
            >
              Models without a price (such as self-hosted models) count
              conservatively under a blocking budget: each call counts as the
              highest prior call, or the full budget limit if no priced call has
              been recorded yet, so a single unpriced call can exhaust the
              budget.{" "}
              {budgetEditorHref ? (
                <>
                  {canEdit
                    ? "Set prices in "
                    : "Custom model prices are set in "}
                  <Link
                    color="text.link"
                    underline="hover"
                    component={RouterLink}
                    href={budgetEditorHref}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    Org config &gt; Budgets &gt; Custom pricing
                  </Link>
                  {canEdit ? " to count them at actual cost." : "."}
                </>
              ) : (
                "Set prices in Org config > Budgets > Custom pricing to count them at actual cost."
              )}
            </Typography>
          )}
          {replacedBudget && (
            <Alert severity="warning">
              {`Saving this budget replaces the ${replacedBudget.label} budget (${formatCostUpperBound(replacedBudget.limit)}, ${ACTIONS.find((item) => item.value === replacedBudget.action)?.label || replacedBudget.action}) as the organization-level limit. These are alternatives, not two cumulative limits. Team, user, key and tag budgets are unchanged.`}
            </Alert>
          )}

          <Typography variant="caption" color="text.secondary">
            A saved budget is enforced only while budgets are on for your
            organization (the Enforce budgets switch on the Budgets page).
          </Typography>
        </Stack>
      </DialogContent>
      {error && (
        <Alert severity="error" aria-label="Save status" sx={{ mx: 3 }}>
          {timedOut
            ? PENDING_SAVE_TIMEOUT_MESSAGE
            : error.message || "Failed to save budget"}
        </Alert>
      )}
      {saveNote && (
        <Alert severity="info" role="status" sx={{ mx: 3 }}>
          {saveNote}
        </Alert>
      )}
      <DialogActions>
        {saveBlockedReason && (
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ mr: "auto", pl: 1 }}
            data-testid="save-disabled-reason"
          >
            {saveBlockedReason}
          </Typography>
        )}
        <Button onClick={handleClose} sx={{ ...phoneControlSx, flexShrink: 0 }}>
          Cancel
        </Button>
        <Button
          variant="contained"
          color="primary"
          onClick={handleSave}
          sx={{ ...phoneControlSx, flexShrink: 0 }}
          disabled={!canSave || pending}
        >
          {pending ? "Saving..." : timedOut ? "Try again" : "Save"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
};

SetBudgetDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  gatewayId: PropTypes.string,
  budget: PropTypes.object,
  period: PropTypes.string,
  storedBudgets: PropTypes.object,
  budgetEditorHref: PropTypes.string,
  canEdit: PropTypes.bool,
};

export default SetBudgetDialog;
