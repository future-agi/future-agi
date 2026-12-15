import { ClosableDialog } from "src/components/custom-dialog";
import PropTypes from "prop-types";
import { useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Radio,
  RadioGroup,
  TextField,
  Typography,
  useTheme,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import { useController, useWatch } from "react-hook-form";
import Iconify from "src/components/iconify";
import DateTimeRangePicker from "src/sections/projects/DateTimeRangePicker";
import { toValidDate } from "src/utils/format-time";
import { formatUtcWindow } from "./sampling_selection_summary";
import {
  isSimpleSamplingPolicy,
  pickNames,
  resetHistoricalSamplingCounts,
  rowNames,
  samplingWindowInvalid,
} from "./simpleSamplingPolicy";

// ───────────────────────────────────────────────────────────────
// Time window chips
// ───────────────────────────────────────────────────────────────
// The shared picker draws its ten chips in one 28 px row with a 556 px floor.
// The task form column is narrower than that (412 px at a 1024 px window,
// 553 px at 1280), so the row ran past the column: 3M, 6M and 12M were cut
// off at 1024 and 12M lost its right edge at 1280. In this form the row wraps
// its chips onto another line inside the column instead. The two `div` levels
// are the picker's root and its chip row; the date popover portals out of it.
const TIME_WINDOW_CHIPS_WRAP_SX = {
  "& > div > div": {
    flexWrap: "wrap",
    minWidth: 0,
    maxWidth: "100%",
    height: "auto",
  },
};

// The time window chips in words, one unit style ("30 min", "7 days"). The
// picker still reports each choice by its preset title.
const TIME_WINDOW_LABELS = {
  "30 mins": "30 min",
  "1 hr": "1 hour",
  "6 hrs": "6 hours",
  "7D": "7 days",
  "30D": "30 days",
  "3M": "3 months",
  "6M": "6 months",
  "12M": "12 months",
};
const timeWindowLabel = (title) => TIME_WINDOW_LABELS[title] ?? title;

function TaskTimeWindowPicker({ dateFilter, onChange, preset, isEdit }) {
  const initialized = useRef(false);
  return (
    <Box sx={TIME_WINDOW_CHIPS_WRAP_SX}>
      <DateTimeRangePicker
        setParentDateFilter={(dates) => {
          // The picker supplies a default on mount when no valid bounds were
          // passed. Keep that default in the picker without saving it to the form.
          const isInitialValue = !initialized.current;
          initialized.current = true;
          if (isInitialValue && !dateFilter) return;
          if (dates?.length === 2) onChange(dates);
        }}
        dateOption={preset.value}
        setDateOption={preset.onChange}
        dateFilter={dateFilter}
        isEdit={isEdit}
        optionLabel={timeWindowLabel}
      />
    </Box>
  );
}
TaskTimeWindowPicker.propTypes = {
  dateFilter: PropTypes.array,
  onChange: PropTypes.func.isRequired,
  preset: PropTypes.object.isRequired,
  isEdit: PropTypes.bool.isRequired,
};

// Retain the Task editor's existing scheduling cards and date picker. The row
// percentage and processing limit now live only in Data to evaluate.
export default function TaskSchedulingSection({ control, isEdit = false }) {
  const theme = useTheme();
  const { field: runType } = useController({ control, name: "runType" });
  const { field: policyField } = useController({
    control,
    name: "samplingPolicy",
  });
  const [pendingLive, setPendingLive] = useState(false);
  const [pendingHistorical, setPendingHistorical] = useState(null);
  const changeSchedule = (next) => {
    if (next === "historical" && policyField.value?.mode === "live") {
      if (isSimpleSamplingPolicy(policyField.value))
        setPendingHistorical(
          resetHistoricalSamplingCounts(policyField.value, {
            rowType,
            startDate: start.value,
            endDate: end.value,
          }),
        );
      return;
    }
    if (
      next === "continuous" &&
      runType.value === "historical" &&
      policyField.value?.mode === "closed" &&
      isSimpleSamplingPolicy(policyField.value)
    )
      setPendingLive(true);
    else runType.onChange(next);
  };
  const {
    field: start,
    fieldState: { isDirty: startEdited },
  } = useController({ control, name: "startDate" });
  const {
    field: end,
    fieldState: { isDirty: endEdited },
  } = useController({ control, name: "endDate" });
  const {
    field: preset,
    fieldState: { isDirty: presetEdited },
  } = useController({ control, name: "datePreset" });
  const [policy, rowType, savedHistoricalWindow] = useWatch({
    control,
    name: ["samplingPolicy", "rowType", "savedHistoricalWindow"],
  });
  const startDate = toValidDate(start.value);
  const endDate = toValidDate(end.value);
  const hasValidBounds = startDate !== null && endDate !== null;
  const windowEdited = startEdited || endEdited || presetEdited;
  const [labelStart, labelEnd] =
    savedHistoricalWindow && !windowEdited
      ? savedHistoricalWindow.map(toValidDate)
      : [startDate, endDate];
  const showWindow =
    labelStart !== null && labelEnd !== null && labelEnd >= labelStart;
  const rows = rowNames(rowType);
  const modes = [
    {
      value: "historical",
      icon: "solar:history-linear",
      title: "Historical data",
      description: `Evaluate existing matching ${rows} from a past time window`,
    },
    {
      value: "continuous",
      icon: "solar:play-circle-linear",
      title: "New incoming data",
      description:
        policy?.mode === "closed"
          ? "Continue evaluating late rows from the selected groups"
          : `Evaluate matching ${rows} as they arrive`,
    },
  ];
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
      <RadioGroup
        row
        aria-label="Execution schedule"
        value={runType.value}
        onChange={(event) => changeSchedule(event.target.value)}
        sx={{ gap: 1 }}
      >
        {modes.map((mode) => {
          const active = runType.value === mode.value;
          const disabled =
            mode.value === "historical" &&
            policy?.mode === "live" &&
            !isSimpleSamplingPolicy(policy);
          return (
            <Box
              key={mode.value}
              component="label"
              sx={{
                flex: 1,
                p: 1.5,
                borderRadius: "8px",
                border: "1px solid",
                borderColor: active ? "primary.main" : "divider",
                bgcolor: active
                  ? alpha(theme.palette.primary.main, 0.08)
                  : theme.palette.mode === "dark"
                    ? "rgba(255,255,255,0.02)"
                    : "rgba(0,0,0,0.01)",
                cursor: disabled ? "not-allowed" : "pointer",
                display: "flex",
                flexDirection: "column",
                gap: 0.5,
                minWidth: 0,
                "&:hover": {
                  borderColor: active ? "primary.main" : "text.disabled",
                  bgcolor: active
                    ? alpha(theme.palette.primary.main, 0.1)
                    : "action.hover",
                },
              }}
            >
              <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
                <Iconify
                  icon={mode.icon}
                  width={16}
                  sx={{ color: active ? "primary.main" : "text.secondary" }}
                />
                <Typography
                  variant="body2"
                  sx={{
                    fontSize: "12px",
                    fontWeight: 600,
                    color: active ? "primary.main" : "text.primary",
                  }}
                >
                  {mode.title}
                </Typography>
                <Radio
                  value={mode.value}
                  size="small"
                  disabled={disabled}
                  inputProps={{ "aria-label": mode.title }}
                  sx={{ ml: "auto", p: 0 }}
                />
              </Box>
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ fontSize: "11px", lineHeight: 1.4 }}
              >
                {mode.description}
              </Typography>
            </Box>
          );
        })}
      </RadioGroup>
      {policy?.mode === "closed" && runType.value === "continuous" && (
        <Typography variant="caption" color="text.secondary">
          {`Late rows from the picked ${pickNames(policy.sampling_unit)} are still evaluated. Groups that first appear after the task's first run are not added.`}
        </Typography>
      )}
      {policy?.mode === "live" && (
        <Typography variant="caption" color="text.secondary">
          New incoming data uses percentages, not fixed counts.
        </Typography>
      )}
      {runType.value === "historical" &&
        (policy ? (
          <Typography variant="caption" color="text.secondary">
            The fixed UTC window is set in Data to evaluate.
          </Typography>
        ) : (
          <Box>
            <Typography
              variant="caption"
              sx={{
                fontSize: "12px",
                fontWeight: 600,
                display: "block",
                mb: 0.75,
              }}
            >
              Time window{showWindow && " "}
              {showWindow && (
                <Typography
                  component="span"
                  variant="s1"
                  sx={{ fontWeight: 500, ml: 0.5, overflowWrap: "anywhere" }}
                >{`(${formatUtcWindow(labelStart, labelEnd)} UTC)`}</Typography>
              )}
            </Typography>
            <TaskTimeWindowPicker
              onChange={([nextStart, nextEnd]) => {
                start.onChange(nextStart);
                end.onChange(nextEnd);
              }}
              dateFilter={hasValidBounds ? [start.value, end.value] : undefined}
              preset={preset}
              isEdit={isEdit}
            />
          </Box>
        ))}
      <ClosableDialog
        open={pendingLive}
        onClose={() => setPendingLive(false)}
        maxWidth="sm"
        fullWidth
        aria-labelledby="incoming-share-title"
      >
        <DialogTitle id="incoming-share-title">
          Use percentages for new incoming data?
        </DialogTitle>
        <DialogContent>
          <Typography variant="body2">
            Fixed counts do not apply to new incoming data. Use 10% for each
            group, then adjust the shares. Cancel keeps your counts and
            Historical data schedule.
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setPendingLive(false)}>Cancel</Button>
          <Button
            variant="contained"
            onClick={() => {
              const current = policyField.value;
              if (isSimpleSamplingPolicy(current)) {
                const convert = (rule) => {
                  const next = { ...rule };
                  delete next.target_n;
                  return { ...next, rate: 10 };
                };
                policyField.onChange({
                  ...current,
                  mode: "live",
                  window: { start: current.window.start, end: null },
                  default: convert(current.default),
                  strata: current.strata.map(convert),
                });
                runType.onChange("continuous");
              }
              setPendingLive(false);
            }}
          >
            Use percentages
          </Button>
        </DialogActions>
      </ClosableDialog>
      <ClosableDialog
        open={Boolean(pendingHistorical)}
        onClose={() => setPendingHistorical(null)}
        maxWidth="sm"
        fullWidth
        aria-labelledby="historical-count-title"
      >
        <DialogTitle id="historical-count-title">
          Use counts for historical data?
        </DialogTitle>
        <DialogContent>
          <Box
            sx={{ display: "flex", flexDirection: "column", gap: 1.5, pt: 1 }}
          >
            <Typography variant="body2">
              Reset each group and All other{" "}
              {pickNames(pendingHistorical?.sampling_unit)} to 100, or all of
              them if the window has fewer. You can change the counts after
              switching. Choose a past window of up to 31 days. Cancel keeps
              your shares and the New incoming data schedule.
            </Typography>
            {["start", "end"].map((bound) => (
              <TextField
                key={bound}
                fullWidth
                type="datetime-local"
                size="small"
                label={`New UTC window ${bound}`}
                InputLabelProps={{ shrink: true }}
                value={(pendingHistorical?.window[bound] || "").slice(0, 16)}
                onChange={(event) => {
                  const date = new Date(`${event.target.value}Z`);
                  setPendingHistorical((current) => ({
                    ...current,
                    window: {
                      ...current.window,
                      [bound]: Number.isFinite(+date) ? date.toISOString() : "",
                    },
                  }));
                }}
              />
            ))}
            {pendingHistorical && samplingWindowInvalid(pendingHistorical) && (
              <Alert severity="warning">
                Choose a valid past window, longer than zero and no more than 31
                days.
              </Alert>
            )}
          </Box>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setPendingHistorical(null)}>Cancel</Button>
          <Button
            variant="contained"
            disabled={
              !pendingHistorical || samplingWindowInvalid(pendingHistorical)
            }
            onClick={() => {
              policyField.onChange(pendingHistorical);
              runType.onChange("historical");
              setPendingHistorical(null);
            }}
          >
            Use historical counts
          </Button>
        </DialogActions>
      </ClosableDialog>
    </Box>
  );
}
TaskSchedulingSection.propTypes = {
  control: PropTypes.object.isRequired,
  isEdit: PropTypes.bool,
};
