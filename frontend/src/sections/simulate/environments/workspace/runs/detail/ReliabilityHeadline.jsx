import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";

import { useRunReliability } from "src/api/simulate-environments/runAnalytics";

const percent = (value) => `${Math.round(value)}%`;

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

// The pass rate's hover: the counts behind it, the conversations', then the
// reliability figures (pass^1, pass^k, the range) and what they leave out.
function PassedHelp({ reliability }) {
  const counts = reliability.scenario_result_counts;
  const k = reliability.k ?? 1;
  const interval = reliability.pass_rate_interval;
  const figures = [
    reliability.pass_hat_1 != null &&
      `pass^1 ${percent(reliability.pass_hat_1)}`,
    k > 1 &&
      reliability.pass_hat_k != null &&
      `pass^${k} ${percent(reliability.pass_hat_k)}`,
    interval &&
      `95% range ${percent(interval.low)} to ${percent(interval.high)}`,
  ].filter(Boolean);
  const left = [
    reliability.inconclusive > 0 &&
      `${plural(reliability.inconclusive, "trial")} inconclusive`,
    reliability.excluded_not_comparable > 0 &&
      `${plural(reliability.excluded_not_comparable, "trial")} not comparable`,
  ].filter(Boolean);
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
      {figures.length > 0 && <span>{figures.join(" · ")}</span>}
      {left.length > 0 && (
        <span>{`Left out of these: ${left.join(" · ")}`}</span>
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
