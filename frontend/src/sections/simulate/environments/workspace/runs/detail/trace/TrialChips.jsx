import PropTypes from "prop-types";
import { Box, ButtonBase, Stack, Tooltip } from "@mui/material";
import { CHECK_LINE_COPY as C, runOutcome } from "./traceTable.constants";

// Styled as the call drawer's trial picker, plus "All", but compact for a
// table row.
const CHIP_SX = (on) => ({
  flexShrink: 0,
  height: 18,
  minWidth: 18,
  px: 0.5,
  gap: 0.375,
  borderRadius: "4px",
  border: "1px solid",
  borderColor: on ? "text.primary" : "divider",
  typography: "s3",
  fontSize: 11,
  lineHeight: 1,
  fontWeight: on ? 600 : 400,
});

// Chips sit inside a clickable row: a pick must not open the call.
const keepInRow = (event) => event.stopPropagation();

export default function TrialChips({ trials, picked = null, onPick }) {
  const chip = (key, on, tip, onClick, children) => (
    <Tooltip key={key} arrow title={tip}>
      <ButtonBase
        aria-pressed={on}
        aria-label={tip}
        onClick={(event) => {
          keepInRow(event);
          onClick();
        }}
        onKeyDown={keepInRow}
        sx={CHIP_SX(on)}
      >
        {children}
      </ButtonBase>
    </Tooltip>
  );
  return (
    <Stack
      direction="row"
      spacing={0.375}
      flexWrap="wrap"
      useFlexGap
      data-testid="trace-trial-chips"
    >
      {chip(
        "all",
        picked == null,
        C.allTrialsTip,
        () => onPick(null),
        C.allTrials,
      )}
      {trials.map((trial) => {
        const outcome = runOutcome(trial.outcome);
        return chip(
          trial.trialIndex,
          picked === trial.trialIndex,
          C.trialTip(trial.trialIndex, outcome.label),
          () => onPick(trial.trialIndex),
          <>
            <Box
              component="span"
              sx={{
                width: 5,
                height: 5,
                borderRadius: "50%",
                bgcolor: outcome.color,
              }}
            />
            {trial.trialIndex}
          </>,
        );
      })}
    </Stack>
  );
}

TrialChips.propTypes = {
  trials: PropTypes.arrayOf(
    PropTypes.shape({
      trialIndex: PropTypes.number.isRequired,
      outcome: PropTypes.string,
    }),
  ).isRequired,
  picked: PropTypes.number,
  onPick: PropTypes.func.isRequired,
};
