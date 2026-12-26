import PropTypes from "prop-types";
import { Box, LinearProgress, Typography } from "@mui/material";

import StatusBadge from "src/components/status-badge";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";

/*
  A run report while it reads: its title, a pulsing dot with one line in
  secondary text, and a 4px bar. A run report has no stage rail and no Stop,
  so Observe's progress panel is not used.
*/
export default function RunReadingProgress({ title, run, runLabel }) {
  const { total: rawTotal, done: rawDone } = run.progress ?? {};
  const total = Number(rawTotal) || Number(run.sample_size) || 0;
  const read = Number(rawDone) || 0;
  const share = total && read ? Math.min(100, (read / total) * 100) : null;
  const trials = total ? `${formatCount(total)} trials` : "the trials";
  return (
    <Box sx={{ maxWidth: 520, pt: 1 }}>
      <Typography component="h2" sx={{ typography: "m1", fontWeight: 600 }}>
        {title}
      </Typography>
      <Box sx={{ mt: 0.5, mb: 1.5 }}>
        <StatusBadge
          variant="dot"
          status="running"
          label={`Reading ${trials} from ${runLabel} and grouping what it finds…`}
        />
      </Box>
      <LinearProgress
        color="secondary"
        variant={share === null ? "indeterminate" : "determinate"}
        value={share ?? undefined}
        aria-label={`Reading ${trials}`}
        sx={{ height: 4, bgcolor: "background.muted", borderRadius: "4px" }}
      />
    </Box>
  );
}

RunReadingProgress.propTypes = {
  title: PropTypes.node,
  run: PropTypes.object.isRequired,
  runLabel: PropTypes.string.isRequired,
};
