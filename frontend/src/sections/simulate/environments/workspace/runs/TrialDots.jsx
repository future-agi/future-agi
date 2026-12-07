import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";
import { keyframes } from "@mui/material/styles";

import { runOutcome } from "./detail/trace/traceTable.constants";
import { MAX_TRIAL_DOTS } from "./runs.constants";

// A trial still going pulses, as a live status dot does.
const LIVE = new Set(["queued", "in_progress"]);
const pulse = keyframes`
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
`;

const trialLine = (trial, currentId) =>
  `Trial ${trial.trialIndex}${trial.callId === currentId ? " (this call)" : ""} · ${runOutcome(trial.outcome).label}`;

/**
 * One dot per trial of a scenario, coloured by the trial's outcome; the hover
 * lists every trial. Nothing for a single trial: a dot would say nothing the
 * result word doesn't.
 */
export default function TrialDots({ trials, currentId = null }) {
  if (!trials || trials.length < 2) return null;
  const shown = trials.slice(0, MAX_TRIAL_DOTS);
  const more = trials.length - shown.length;
  const passed = trials.filter((t) => t.outcome === "passed").length;
  return (
    <Tooltip
      arrow
      title={
        <Stack spacing={0.25}>
          {trials.map((trial) => (
            <span key={trial.trialIndex}>{trialLine(trial, currentId)}</span>
          ))}
        </Stack>
      }
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.375}
        role="img"
        aria-label={`${passed} of ${trials.length} trials passed`}
        tabIndex={0}
        sx={{
          flexShrink: 0,
          borderRadius: 0.5,
          // A dotted underline says the dots open a list on hover.
          pb: 0.375,
          borderBottom: "1px dotted",
          borderColor: "text.disabled",
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "border.focus",
            outlineOffset: 2,
          },
        }}
      >
        {shown.map((trial) => (
          <Box
            key={trial.trialIndex}
            component="span"
            sx={{
              width: 7,
              height: 7,
              borderRadius: "50%",
              bgcolor: `status.${runOutcome(trial.outcome).role}.solid`,
              animation: LIVE.has(trial.outcome)
                ? `${pulse} 1.6s ease-in-out infinite`
                : "none",
              "@media (prefers-reduced-motion: reduce)": { animation: "none" },
            }}
          />
        ))}
        {more > 0 && (
          <Typography
            component="span"
            sx={{ typography: "s3", color: "text.secondary" }}
          >
            +{more}
          </Typography>
        )}
      </Stack>
    </Tooltip>
  );
}
TrialDots.propTypes = {
  trials: PropTypes.arrayOf(
    PropTypes.shape({
      trialIndex: PropTypes.number.isRequired,
      callId: PropTypes.string,
      outcome: PropTypes.string,
    }),
  ),
  currentId: PropTypes.string,
};
