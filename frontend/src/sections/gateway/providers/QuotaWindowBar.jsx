import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import LinearProgress from "@mui/material/LinearProgress";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import {
  formatAbsoluteReset,
  formatResetCountdown,
  windowTone,
} from "../utils/resetWindow";
import { useLiveText } from "../utils/useLiveText";

/** One rolling usage window: its share used, its reset and a bar. */
export default function QuotaWindowBar({ window: quotaWindow, testId }) {
  const { label, usedPct, resetsAt } = quotaWindow;
  const countdown = useLiveText(
    () => formatResetCountdown(resetsAt),
    Boolean(resetsAt),
  );
  return (
    <Tooltip title={formatAbsoluteReset(resetsAt) || ""}>
      <Box data-testid={testId}>
        <Typography
          variant="s3"
          color="text.secondary"
          sx={{ display: "block", fontVariantNumeric: "tabular-nums" }}
        >
          {`${label}: ${usedPct}%${countdown ? ` · ${countdown}` : ""}`}
        </Typography>
        <LinearProgress
          variant="determinate"
          value={usedPct}
          color={windowTone(quotaWindow)}
          aria-label={`${label} usage`}
          sx={{ mt: 0.25 }}
        />
      </Box>
    </Tooltip>
  );
}

QuotaWindowBar.propTypes = {
  window: PropTypes.shape({
    label: PropTypes.string.isRequired,
    usedPct: PropTypes.number.isRequired,
    resetsAt: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
    status: PropTypes.string,
  }).isRequired,
  testId: PropTypes.string,
};
