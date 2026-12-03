import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";

import { useRunReliability } from "src/api/simulate-environments/runAnalytics";

const percent = (value) => `${Math.round(value)}%`;

// The pass rate's hover: the counts behind it, then the conversations'.
// pass^1, pass^k and the range live on the Analytics tab.
function PassedHelp({ reliability }) {
  const counts = reliability.scenario_result_counts;
  const k = reliability.k ?? 1;
  const rest = [
    k > 1 && counts.failed && `${counts.failed} failed`,
    counts.flaky && `${counts.flaky} flaky`,
    counts.not_scored && `${counts.not_scored} not scored`,
  ].filter(Boolean);
  return (
    <Stack spacing={0.25}>
      <span>
        {k > 1
          ? `${counts.passed ?? 0} of ${counts.scored ?? 0} passed all ${k} trials`
          : `${counts.passed ?? 0} passed · ${counts.failed ?? 0} failed of ${counts.scored ?? 0} scored`}
      </span>
      {rest.length > 0 && <span>{rest.join(" · ")}</span>}
      {k > 1 && reliability.trials_evaluated > 0 && (
        <span>{`${percent((reliability.trials_passed / reliability.trials_evaluated) * 100)} of conversations passed`}</span>
      )}
    </Stack>
  );
}
PassedHelp.propTypes = { reliability: PropTypes.object.isRequired };

/**
 * The run's one pass number: a scenario passed only if every trial passed,
 * as the runs list and Compare read it.
 */
export default function ReliabilityHeadline({ executionId, enabled }) {
  const { data: reliability } = useRunReliability(executionId, { enabled });
  if (
    !enabled ||
    !reliability?.scenario_result_counts ||
    reliability.scenario_pass_rate == null
  )
    return null;

  return (
    <Tooltip arrow title={<PassedHelp reliability={reliability} />}>
      <Box tabIndex={0} sx={{ flexShrink: 0, minWidth: 0 }}>
        <Typography noWrap sx={{ typography: "s3", color: "text.secondary" }}>
          Passed
        </Typography>
        <Typography
          noWrap
          sx={{
            typography: "s2",
            fontWeight: 500,
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {percent(reliability.scenario_pass_rate)}
        </Typography>
      </Box>
    </Tooltip>
  );
}
ReliabilityHeadline.propTypes = {
  executionId: PropTypes.string,
  enabled: PropTypes.bool,
};
