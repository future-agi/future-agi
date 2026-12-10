import { MenuItem, TextField } from "@mui/material";

import type { ExtendPlan } from "./extendEpoch";
import { MAX_LINEAGE_CREDITS } from "./extendEpoch";
import { formatCredits, formatMinutes } from "./fixRunView";

const COMPACT_SELECT_SX = {
  minWidth: 160,
  "& .MuiInputBase-root": { typography: "s2", height: 30 },
  "& .MuiSelect-select": { typography: "s2", py: 0 },
};

export function ExtendEpochFields({
  plan,
  budget,
  minutes,
  onBudgetChange,
  onMinutesChange,
  fullWidth = false,
}: {
  plan: ExtendPlan;
  budget: number;
  minutes: number;
  onBudgetChange: (next: number) => void;
  onMinutesChange: (next: number) => void;
  fullWidth?: boolean;
}) {
  const fieldSx = fullWidth
    ? { ...COMPACT_SELECT_SX, width: "100%" }
    : COMPACT_SELECT_SX;
  return (
    <>
      {plan.canAddCredits ? (
        <TextField
          select
          size="small"
          value={budget}
          onChange={(e) => onBudgetChange(Number(e.target.value))}
          SelectProps={{
            SelectDisplayProps: { "aria-label": "New total budget" },
          }}
          sx={fieldSx}
        >
          {!plan.requiresCredits && (
            <MenuItem value={0} sx={{ typography: "s2" }}>
              {plan.currentCap > 0
                ? `Keep ${formatCredits(plan.currentCap)}`
                : "Keep current budget"}
            </MenuItem>
          )}
          {plan.choices.map((credits) => (
            <MenuItem key={credits} value={credits} sx={{ typography: "s2" }}>
              {formatCredits(credits)}
            </MenuItem>
          ))}
        </TextField>
      ) : (
        <TextField
          select
          size="small"
          disabled
          value={0}
          SelectProps={{
            SelectDisplayProps: { "aria-label": "New total budget" },
          }}
          sx={fieldSx}
        >
          <MenuItem value={0} sx={{ typography: "s2" }}>
            {`Max (${formatCredits(MAX_LINEAGE_CREDITS)})`}
          </MenuItem>
        </TextField>
      )}
      <TextField
        select
        size="small"
        value={minutes}
        onChange={(e) => onMinutesChange(Number(e.target.value))}
        SelectProps={{
          SelectDisplayProps: { "aria-label": "Extra time" },
        }}
        sx={fieldSx}
      >
        {!plan.requiresMinutes && (
          <MenuItem value={0} sx={{ typography: "s2" }}>
            No extra time
          </MenuItem>
        )}
        {plan.minuteChoices.map((extra) => (
          <MenuItem key={extra} value={extra} sx={{ typography: "s2" }}>
            {`+${formatMinutes(extra)}`}
          </MenuItem>
        ))}
      </TextField>
    </>
  );
}
