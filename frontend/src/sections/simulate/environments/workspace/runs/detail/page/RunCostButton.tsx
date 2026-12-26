import { ButtonBase, Tooltip, Typography } from "@mui/material";

import {
  formatCreditLimit,
  formatRunCreditsWithUnit,
  parseCredits,
} from "src/api/simulate-environments/runCost";
import type { RunCostSummaryApi } from "src/generated/api-contracts/api.schemas";

interface RunCostButtonProps {
  cost: NonNullable<RunCostSummaryApi>;
  onOpen: () => void;
}

export default function RunCostButton({
  cost: runCost,
  onOpen,
}: RunCostButtonProps) {
  const runLimitText =
    (parseCredits(runCost.max_credits) ?? 0) > 0
      ? ` · limit ${formatCreditLimit(runCost.max_credits)}`
      : "";

  return (
    <Tooltip
      arrow
      title="Credits used at standard rates, before included plan allowances. Click to view breakdown."
    >
      <ButtonBase
        data-testid="run-header-cost"
        onClick={onOpen}
        sx={{
          px: 0.75,
          py: 0.25,
          borderRadius: 1,
          color: "text.secondary",
          "&:hover": {
            bgcolor: "action.hover",
            color: "text.primary",
          },
        }}
      >
        <Typography
          noWrap
          sx={{
            typography: "s2",
            color: "inherit",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {runCost.credits == null
            ? `Cost unavailable${runLimitText}`
            : `${formatRunCreditsWithUnit(runCost.credits)} · ${runCost.state === "final" ? "final" : "provisional"}${runLimitText}`}
        </Typography>
      </ButtonBase>
    </Tooltip>
  );
}
