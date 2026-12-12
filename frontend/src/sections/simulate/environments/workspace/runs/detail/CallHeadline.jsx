import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";

import { callRowOutcome, isCallNotStarted } from "./trace/traceTable.constants";

/**
 * The drawer header's one-line summary of the open call: its outcome, then
 * which scenario and persona it ran, so stepping between rows shows where you
 * landed.
 */
export default function CallHeadline({ task }) {
  const outcome = callRowOutcome(task);
  const rest = [
    isCallNotStarted(task) && "Not charged",
    task.sourceScenario,
    task.persona,
  ].filter(Boolean);
  const full = [outcome.label, ...rest].join(" · ");
  return (
    <Typography
      noWrap
      title={full}
      sx={{ typography: "s2", minWidth: 0, flexShrink: 1 }}
    >
      <Box
        component="span"
        sx={{ color: outcome.color, fontWeight: "fontWeightMedium" }}
      >
        {outcome.label}
      </Box>
      {rest.length > 0 && (
        <Box component="span" sx={{ color: "text.secondary" }}>
          {` · ${rest.join(" · ")}`}
        </Box>
      )}
    </Typography>
  );
}
CallHeadline.propTypes = {
  task: PropTypes.shape({
    status: PropTypes.string,
    failureCode: PropTypes.string,
    sourceScenario: PropTypes.string,
    persona: PropTypes.string,
  }).isRequired,
};
